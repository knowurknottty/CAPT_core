"""QUAD-FINAL-20261211: governed OMNI/META -> FORGE/SIGMA three-pass protocol (capt.passes/1).

Drives the supported RuntimeCommandService entry points against a real on-disk
EventStore, closing and reopening it to model a restart. The transport is a
``PassScript`` (no model, no network): these tests prove CAPT's protocol,
persistence and authority behaviour. They are NOT evidence of output quality.
"""
from __future__ import annotations

import copy
import time
from typing import Any, Dict

import pytest

from capt_runtime.authority import AuthorityViolation
from capt_runtime.prompt_compiler import BoundedPromptCompilerRunner, CompilerProvider, PromptCompiler
from capt_runtime.prompt_compiler.passes import sdr_handoff_block
from capt_runtime.prompt_proposals import _sdr_binding_check, authoritative_proposal_binding_for_execution
from capt_runtime.replay import full_replay
from capt_runtime.services import RuntimeService
from capt_runtime.store import EventStore
from desktop.m1_command_service import RuntimeCommandService
from tests.capt_runtime.pass_scripts import (
    PassScript, engineering_passes, finding, intent_passes, stage_output,
)
from tests.capt_runtime.sdr_fixture import sdr_for_payload

# In-process EventStores must never reach the operator's macOS Keychain.
pytestmark = pytest.mark.usefixtures("ephemeral_state_key")

DEV = "software-development"
EXECUTION_KINDS = {"driver_run", "tool_execution", "mission", "task"}


def _cmd(op: str, payload: dict, cid: str) -> dict:
    return {"commandId": cid, "operatorId": "operator", "sessionId": "session", "schemaVersion": "1.0.0",
            "correlationId": "corr-" + cid, "idempotencyKey": "idem-" + cid,
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "op": op, "payload": payload}


def _relay(store, script):
    compiler = PromptCompiler(runner=BoundedPromptCompilerRunner(script),
                              provider=CompilerProvider("local", "fixture", "local"))
    return RuntimeCommandService(store, "operator", "session", runtime_service=RuntimeService(store),
                                 prompt_compiler=compiler)


def _ok(receipt):
    assert receipt["status"] == "accepted", receipt
    return receipt["result"]


def _rejected(receipt, code):
    assert receipt["status"] == "rejected", receipt
    assert code in str(receipt.get("detail")), receipt
    return receipt


def _compile(relay, prompt, mode, root, cid):
    return _ok(relay.execute(_cmd("compile_prompt_proposal", {
        "originalPrompt": prompt, "targetRoot": str(root), "promptIntelligence": "AUTO", "mode": mode,
        "provider": "local", "model": "fixture", "requestedContextBudget": 32000, "requestedCapabilities": [],
    }, cid)))


def _ref(p):
    return {"proposalId": p["proposalId"], "proposalRevision": p["revision"]}


def _sigma(payload):
    return stage_output("SIGMA", sdr=sdr_for_payload(payload, feature="saved notes that survive an app restart"))


@pytest.fixture()
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "notes.py").write_text("NOTES = []\n")
    return root


def _add(field, text, fid="F-1"):
    def edit(prev, payload):
        new = copy.deepcopy(prev)
        new[field] = [*prev.get(field, []), text]
        return new, [{"findingId": fid, "action": "repaired", "note": "added " + field}]
    return edit


# -- the acceptance flow ------------------------------------------------------

def test_acceptance_flow_raw_request_restart_answers_toggle_sdr_and_bound_handoff(tmp_path, repo):
    unknown = "Should saved notes stay only on this computer, or sync to your other devices?"
    script = PassScript(
        {"OMNI": stage_output("OMNI", outcome="Notes the user types are still there after the app restarts.",
                              criteria=("A note typed before closing the app is shown after reopening it.",)),
         "FORGE": stage_output("FORGE"), "SIGMA": _sigma},
        critiques={
            ("META", 1): [finding(kind="unknown", severity="material", target="scope",
                                  detail="storage location is a consequential unknown",
                                  needs_operator=True, question=unknown)],
            # Pass 2 re-asks the same thing in other words' casing: suppressed, not re-asked.
            ("META", 2): [finding(kind="unknown", severity="material", target="scope", detail="still unclear",
                                  needs_operator=True, question=unknown.upper()),
                          finding(kind="omission", severity="minor", target="successCriteria",
                                  detail="no criterion for an empty note", needs_operator=False)],
            ("FORGE", 1): [finding(kind="weak_spot", severity="minor", target="constraints",
                                   detail="no constraint on data loss during a crash")],
        },
        repairs={
            ("OMNI", 1): _add("constraints", "Notes stay on this computer only; no sync."),
            ("OMNI", 2): _add("successCriteria", "An empty note is not saved.", fid="F-2"),
            ("FORGE", 1): _add("constraints", "A crash loses at most the note being typed."),
        },
    )
    ledger = str(tmp_path / "ledger.db")
    store = EventStore(ledger)
    relay = _relay(store, script)
    p = _compile(relay, "make my app remember stuff after i close it", DEV, repo, "c1")

    # Halted inside pass 1, before the repair, on the user's question.
    assert p["status"] == "clarification_required"
    assert p["blockingQuestions"] == ["UQ-1-1: " + unknown]
    assert script.calls() == [("OMNI", "draft", 0), ("META", "critique", 1)]
    # Early toggle: refused, and nothing is dispatched.
    _rejected(relay.execute(_cmd("enable_prompt_proposal_software_development", _ref(p), "early")),
              "SOFTWARE_TOGGLE_BEFORE_INTENT_PASS_3")
    store.close()

    # Restart: a new store and service read the same ledger.
    store = EventStore(ledger)
    relay = _relay(store, script)
    p = store.require_state("prompt_proposal-" + p["proposalId"])
    assert p["compilationStatus"] == "clarification_required"
    assert p["compilerSession"]["pending"]["pass"] == 1  # the critique is persisted, not re-run
    # Resume without answering is refused; the question is not lost.
    _rejected(relay.execute(_cmd("resume_prompt_proposal_compilation", _ref(p), "r0")),
              "AWAITING_OPERATOR_ANSWERS: UQ-1-1")
    # Ids are case-sensitive.
    _rejected(relay.execute(_cmd("answer_prompt_proposal_questions", {
        **_ref(p), "answers": [{"questionId": "uq-1-1", "answer": "only this computer"}]}, "a-bad")),
        "ANSWER_UNKNOWN_QUESTION")
    assert script.calls() == [("OMNI", "draft", 0), ("META", "critique", 1)]

    p = _ok(relay.execute(_cmd("answer_prompt_proposal_questions", {
        **_ref(p), "answers": [{"questionId": "UQ-1-1", "answer": "Only this computer."}]}, "a1")))
    # Same pass resumed at its repair: no second META critique 1, no skipped pass.
    assert script.calls() == intent_passes(repaired=(1, 2))
    assert p["status"] == "awaiting_software_toggle"
    session = p["compilerSession"]
    assert session["intent"]["passesCompleted"] == 3 and session["phase"] == "intent_complete"
    [answer] = session["answers"]
    assert answer["questionId"] == "UQ-1-1" and answer["actorKind"] == "human"
    assert answer["commandId"] == "a1" and answer["answer"] == "Only this computer."
    assert [q["id"] for q in session["questions"]] == ["UQ-1-1"]
    assert session["suppressedQuestions"][0]["duplicateOf"] == "UQ-1-1"
    # The repeated, already-answered unknown is resolved by the operator, not recorded as dissent.
    assert not [d for d in session["dissent"] if d["pass"] == 2 and d["findingId"] == "F-1"]
    repair2 = next(e for e in session["lineage"] if e["step"] == "repair" and e["passNo"] == 2)
    assert any("resolved by operator answers" in n and "UQ-1-1" in n for n in repair2["validation"]["notes"])
    assert "Only this computer." in p["proposedPrompt"]
    # The answer reached the repair that followed it.
    repair1 = next(x for x in script.seen if x["stage"] == "OMNI" and x["step"] == "repair")
    assert repair1["stageContext"]["operatorAnswers"][0]["answer"] == "Only this computer."
    # Each META critique consumed the previous pass's output.
    critiques = [x for x in script.seen if x["step"] == "critique" and x["stage"] == "META"]
    lineage = session["lineage"]
    assert [e["inputDigest"] for e in lineage if e["stage"] == "META"] == [
        lineage[0]["outputDigest"],
        next(e for e in lineage if e["step"] == "repair" and e["passNo"] == 1)["outputDigest"],
        next(e for e in lineage if e["step"] == "repair" and e["passNo"] == 2)["outputDigest"]]
    assert len(critiques) == 3
    # Not approvable as an enhancement before engineering ran.
    _rejected(relay.execute(_cmd("request_prompt_proposal_approval", {**_ref(p), "selection": "upgrade"}, "ap0")),
              "NOT_ELIGIBLE_FOR_UPGRADE")

    p = _ok(relay.execute(_cmd("enable_prompt_proposal_software_development", _ref(p), "t1")))
    assert script.calls() == intent_passes(repaired=(1, 2)) + engineering_passes(forge_repaired=(1,),
                                                                                  sigma_repaired=())
    assert p["status"] == "ready_for_approval"
    session = p["compilerSession"]
    assert session["software"]["toggle"]["commandId"] == "t1"
    assert session["forge"]["passesCompleted"] == 3 and session["sigma"]["passesCompleted"] == 3
    art = p["artifact"]
    assert art["status"] == "valid" and art["kind"] == "software_design_requirements"
    doc = art["document"]
    # Populated SDR, not a template; conserved intent reaches it.
    assert doc["requirements"][0]["id"] == "FR-1" and doc["acceptanceCriteria"][0]["id"] == "AC-1"
    for item in ("Notes stay on this computer only; no sync.", "An empty note is not saved.",
                 "A note typed before closing the app is shown after reopening it."):
        assert item in art["markdown"], item
        assert item in p["proposedPrompt"], item
    block = sdr_handoff_block(art)
    assert block in p["proposedPrompt"]
    assert "FR-1" in block and "AC-1" in block and art["documentDigest"] in block
    assert any("AC-1" in c for c in p["verificationContract"]["acceptanceCriteria"])

    approval = _ok(relay.execute(_cmd("request_prompt_proposal_approval", {
        **_ref(p), "selection": "upgrade"}, "ap1")))
    binding = store.require_state("human_approval-" + approval["requestId"])["scope"]["approvalBinding"]
    assert binding["sdrDigest"] == art["documentDigest"]
    # The executor receives exactly the approved prompt, handoff included.
    out = authoritative_proposal_binding_for_execution(store, approval["requestId"], p["proposedPrompt"])
    assert out["sdrDigest"] == art["documentDigest"]
    # Substituted executor objective (handoff stripped, or another SDR) fails closed.
    with pytest.raises(AuthorityViolation, match="SELECTED_PROMPT_MISMATCH"):
        authoritative_proposal_binding_for_execution(store, approval["requestId"],
                                                     p["proposedPrompt"].replace(block, ""))
    assert not EXECUTION_KINDS & {k for _, k, _ in store.all_aggregates()}
    store.close()

    reopened = EventStore(ledger)
    state = reopened.require_state("prompt_proposal-" + p["proposalId"])
    assert full_replay(reopened).aggregates["prompt_proposal-" + p["proposalId"]] == state
    assert state["compilerSession"] == session
    reopened.close()


def test_executor_sdr_digest_substitution_and_omission_fail_closed(tmp_path, repo):
    script = PassScript({"OMNI": stage_output("OMNI"), "FORGE": stage_output("FORGE"), "SIGMA": _sigma})
    store = EventStore(str(tmp_path / "ledger.db"))
    relay = _relay(store, script)
    p = _compile(relay, "Add a dark mode switch to the settings page of my app.", DEV, repo, "c1")
    p = _ok(relay.execute(_cmd("enable_prompt_proposal_software_development", _ref(p), "t1")))
    assert p["status"] == "ready_for_approval"
    art = p["artifact"]
    good = {"selectedPromptKind": "upgrade", "sdrDigest": art["documentDigest"]}
    _sdr_binding_check(p, good, p["proposedPrompt"])
    with pytest.raises(AuthorityViolation, match="SDR_DIGEST_MISMATCH"):
        _sdr_binding_check(p, {**good, "sdrDigest": "sha256:" + "0" * 64}, p["proposedPrompt"])
    with pytest.raises(AuthorityViolation, match="SDR_DIGEST_MISMATCH"):
        _sdr_binding_check(p, {"selectedPromptKind": "upgrade"}, p["proposedPrompt"])
    with pytest.raises(AuthorityViolation, match="SDR_HANDOFF_OMITTED"):
        _sdr_binding_check(p, good, p["proposedPrompt"].replace(sdr_handoff_block(art), ""))
    # A silently lost criterion inside the handoff is an omission too.
    lossy = p["proposedPrompt"].replace(art["document"]["acceptanceCriteria"][0]["predicate"], "")
    with pytest.raises(AuthorityViolation, match="SDR_HANDOFF_OMITTED"):
        _sdr_binding_check(p, good, lossy)
    tampered = copy.deepcopy(p)
    tampered["artifact"]["document"]["acceptanceCriteria"][0]["predicate"] = "anything passes"
    with pytest.raises(AuthorityViolation, match="SDR_NOT_CANONICAL"):
        _sdr_binding_check(tampered, good, p["proposedPrompt"])
    # An edited prompt that drops the handoff cannot even be approved.
    _rejected(relay.execute(_cmd("request_prompt_proposal_approval", {
        **_ref(p), "selection": "edited", "editedPrompt": "Add a dark mode switch."}, "ap-edit")),
        "EDITED_PROMPT_OMITS_SDR_HANDOFF")
    store.close()


# -- fixtures named by the assignment ----------------------------------------

def test_conflicting_constraints_are_asked_not_resolved_by_the_compiler(tmp_path, repo):
    q = "You asked for no internet and for syncing to your phone. Which one should win?"
    script = PassScript(
        {"OMNI": stage_output("OMNI", constraints=("Works with no internet connection.",
                                                   "Syncs to my phone."))},
        critiques={("META", 1): [finding(kind="conflict", severity="material", target="constraints",
                                         detail="offline-only conflicts with phone sync",
                                         needs_operator=True, question=q)]},
        repairs={("OMNI", 1): lambda prev, pl: (
            {**prev, "constraints": ["Works with no internet connection.",
                                     "Syncs to my phone when a connection is available."]},
            [{"findingId": "F-1", "action": "repaired", "note": "applied the operator's answer"}])},
    )
    store = EventStore(str(tmp_path / "ledger.db"))
    relay = _relay(store, script)
    p = _compile(relay, "app should work offline and also sync to my phone", "normal", repo, "c1")
    assert p["status"] == "clarification_required" and p["blockingQuestions"] == ["UQ-1-1: " + q]
    p = _ok(relay.execute(_cmd("answer_prompt_proposal_questions", {
        **_ref(p), "answers": [{"questionId": "UQ-1-1", "answer": "Offline first; sync when online."}]}, "a1")))
    assert p["status"] == "ready_for_approval"  # normal mode: no engineering requested
    # Conservation keeps the operator's original constraint wording too (nothing silently dropped).
    assert "Syncs to my phone." in p["proposedPrompt"]
    assert p["compilerSession"]["software"]["requested"] is False
    store.close()


def test_precise_request_needs_minimal_repair_and_no_fake_repairs(tmp_path, repo):
    script = PassScript(
        {"OMNI": stage_output("OMNI", outcome="Rename the CLI flag --verbose to --debug.",
                              criteria=("`tool --debug` prints debug logs.",))},
        critiques={("META", 1): [finding(kind="omission", severity="minor", target="successCriteria",
                                         detail="old flag behaviour unspecified")]},
        repairs={("OMNI", 1): _add("successCriteria", "`tool --verbose` exits with an error naming --debug.")},
    )
    store = EventStore(str(tmp_path / "ledger.db"))
    p = _compile(_relay(store, script), "Rename the CLI flag --verbose to --debug and update its test.",
                 "normal", repo, "c1")
    assert script.calls() == intent_passes(repaired=(1,))
    validates = [e for e in p["compilerSession"]["lineage"] if e["step"] == "validate"]
    assert [e["passNo"] for e in validates] == [2, 3]
    assert all(e["inputDigest"] == e["outputDigest"] for e in validates)
    assert p["status"] == "ready_for_approval"
    store.close()


def test_fake_repair_is_refused_not_counted(tmp_path, repo):
    script = PassScript(
        {"OMNI": stage_output("OMNI")},
        critiques={("META", 1): [finding(kind="weak_spot", severity="minor", detail="vague outcome")]},
        repairs={("OMNI", 1): lambda prev, pl: (prev, [{"findingId": "F-1", "action": "repaired",
                                                         "note": "claimed, but nothing changed"}])},
    )
    store = EventStore(str(tmp_path / "ledger.db"))
    p = _compile(_relay(store, script), "Make the export button faster.", "normal", repo, "c1")
    assert p["status"] == "refused"
    assert any("E-PASS-FAKE-REPAIR" in d for d in p["compilerSession"]["defects"])
    assert p["compilerSession"]["intent"]["passesCompleted"] == 0
    store.close()


def test_silently_dropped_criterion_is_restored_and_recorded(tmp_path, repo):
    keep = "Exports finish in under 2 seconds for 10,000 rows."

    def drop(prev, pl):
        new = {**prev, "successCriteria": [], "outcome": prev["outcome"] + " (clarified)"}
        return new, [{"findingId": "F-1", "action": "repaired", "note": "rewrote outcome"}]

    script = PassScript({"OMNI": stage_output("OMNI", criteria=(keep,))},
                        critiques={("META", 1): [finding(detail="outcome unclear")]},
                        repairs={("OMNI", 1): drop})
    store = EventStore(str(tmp_path / "ledger.db"))
    p = _compile(_relay(store, script), "Make the export faster.", "normal", repo, "c1")
    repair = next(e for e in p["compilerSession"]["lineage"] if e["step"] == "repair")
    assert repair["validation"]["restored"] == {"criteria": [keep]}
    assert keep in p["verificationContract"]["acceptanceCriteria"]
    assert keep in p["compilerSession"]["intent"]["artifact"]["successCriteria"]
    store.close()


def test_sigma_case_renamed_id_is_a_defect(tmp_path, repo):
    def rename(prev, pl):
        new = copy.deepcopy(prev)
        new["sdr"]["requirements"][0]["id"] = "fr-1"
        return new, [{"findingId": "F-1", "action": "repaired", "note": "renamed"}]

    script = PassScript({"OMNI": stage_output("OMNI"), "FORGE": stage_output("FORGE"), "SIGMA": _sigma},
                        critiques={("SIGMA", 1): [finding(detail="id style")]},
                        repairs={("SIGMA", 1): rename})
    store = EventStore(str(tmp_path / "ledger.db"))
    relay = _relay(store, script)
    p = _compile(relay, "Add a dark mode switch to the settings page.", DEV, repo, "c1")
    p = _ok(relay.execute(_cmd("enable_prompt_proposal_software_development", _ref(p), "t1")))
    assert p["status"] == "refused"
    assert any("E-PASS-ID-DROPPED" in d and "case-sensitive" in d for d in p["compilerSession"]["defects"])
    store.close()


def test_engineering_consequential_unknown_becomes_blocker_not_question(tmp_path, repo):
    script = PassScript(
        {"OMNI": stage_output("OMNI"), "FORGE": stage_output("FORGE"), "SIGMA": _sigma},
        critiques={("FORGE", 2): [finding(kind="unknown", severity="material", target="data",
                                          detail="retention period is a business decision",
                                          needs_operator=True, question="How long must notes be kept?")]},
    )
    store = EventStore(str(tmp_path / "ledger.db"))
    relay = _relay(store, script)
    p = _compile(relay, "Save notes between app restarts.", DEV, repo, "c1")
    p = _ok(relay.execute(_cmd("enable_prompt_proposal_software_development", _ref(p), "t1")))
    assert p["status"] == "blocked"
    assert not p["compilerSession"]["questions"]  # no routine user involvement mid-engineering
    assert any("How long must notes be kept?" in b for b in p["blockingQuestions"])
    # The declined material finding is preserved as dissent in the SDR artifact.
    assert any("FORGE pass 2" in d for d in p["artifact"]["dissent"])
    _rejected(relay.execute(_cmd("request_prompt_proposal_approval", {**_ref(p), "selection": "upgrade"}, "ap")),
              "NOT_ELIGIBLE_FOR_UPGRADE")
    store.close()


def test_unrepaired_material_finding_on_pass_3_refuses_ready(tmp_path, repo):
    script = PassScript({"OMNI": stage_output("OMNI")},
                        critiques={("META", 3): [finding(kind="weak_spot", severity="material",
                                                         detail="no measurable outcome")]})
    store = EventStore(str(tmp_path / "ledger.db"))
    p = _compile(_relay(store, script), "Make onboarding better for new staff.", "normal", repo, "c1")
    assert p["status"] == "blocked"
    assert any("intent pass 3" in b for b in p["blockingQuestions"])
    store.close()


def test_public_code_architecture_documentation_runs_intent_only(tmp_path, repo):
    script = PassScript({"OMNI": stage_output(
        "OMNI", outcome="A one-page architecture overview of the public repository's modules.",
        outputs=("docs/ARCHITECTURE.md",), criteria=("Every top-level package is described in one sentence.",))})
    store = EventStore(str(tmp_path / "ledger.db"))
    p = _compile(_relay(store, script), "write an architecture overview doc for this open source repo",
                 "normal", repo, "c1")
    assert script.calls() == intent_passes(repaired=())
    assert p["status"] == "ready_for_approval" and p["artifact"] is None
    assert p["stageChain"] == ["OMNI", "META"]
    store.close()


def test_interrupted_dispatch_is_not_redispatched_without_acknowledgement(tmp_path, repo):
    q = "Which page?"
    script = PassScript({"OMNI": stage_output("OMNI")},
                        critiques={("META", 1): [finding(kind="unknown", severity="material",
                                                         needs_operator=True, question=q)]})
    ledger = str(tmp_path / "ledger.db")
    store = EventStore(ledger)
    relay = _relay(store, script)
    p = _compile(relay, "fix the page layout", "normal", repo, "c1")
    boom = {"armed": True}
    original = script.__call__

    class Crash(Exception):
        pass

    def crashing(payload):
        if boom["armed"] and payload.get("step") == "repair":
            raise Crash("process died mid-dispatch")
        return original(payload)

    relay2 = _relay(store, crashing)
    with pytest.raises(Exception):
        r = relay2.execute(_cmd("answer_prompt_proposal_questions", {
            **_ref(p), "answers": [{"questionId": "UQ-1-1", "answer": "The settings page."}]}, "a1"))
        if r["status"] == "rejected":
            raise Crash(r)
    store.close()
    store = EventStore(ledger)
    relay = _relay(store, script)
    state = store.require_state("prompt_proposal-" + p["proposalId"])
    # The answer was persisted before the dispatch.
    assert state["compilerSession"]["answers"][0]["answer"] == "The settings page."
    calls = len(script.seen)
    r = relay.execute(_cmd("resume_prompt_proposal_compilation", _ref(state), "r1"))
    assert r["status"] == "in_progress" and r["result"]["safeToAutoRetry"] is False
    assert len(script.seen) == calls
    r = _ok(relay.execute(_cmd("resume_prompt_proposal_compilation",
                               {**_ref(state), "acknowledgeIndeterminate": True}, "r2")))
    assert r["status"] == "ready_for_approval"
    store.close()


def test_revised_prompt_that_drops_the_sdr_cannot_be_approved_as_upgrade(tmp_path, repo):
    script = PassScript({"OMNI": stage_output("OMNI"), "FORGE": stage_output("FORGE"), "SIGMA": _sigma})
    store = EventStore(str(tmp_path / "ledger.db"))
    relay = _relay(store, script)
    p = _compile(relay, "Add a dark mode switch to the settings page of my app.", DEV, repo, "c1")
    p = _ok(relay.execute(_cmd("enable_prompt_proposal_software_development", _ref(p), "t1")))
    revised = _ok(relay.execute(_cmd("revise_prompt_proposal", {
        "proposalId": p["proposalId"], "proposedPrompt": "Add a dark mode switch."}, "rv1")))
    _rejected(relay.execute(_cmd("request_prompt_proposal_approval", {
        **_ref(revised), "selection": "upgrade"}, "ap1")), "UPGRADE_PROMPT_OMITS_SDR_HANDOFF")
    store.close()


def test_toggle_twice_reports_already_enabled(tmp_path, repo):
    script = PassScript({"OMNI": stage_output("OMNI"), "FORGE": stage_output("FORGE"), "SIGMA": _sigma})
    store = EventStore(str(tmp_path / "ledger.db"))
    relay = _relay(store, script)
    p = _compile(relay, "Add a dark mode switch to the settings page of my app.", DEV, repo, "c1")
    p = _ok(relay.execute(_cmd("enable_prompt_proposal_software_development", _ref(p), "t1")))
    _rejected(relay.execute(_cmd("enable_prompt_proposal_software_development", _ref(p), "t2")),
              "SOFTWARE_ALREADY_ENABLED")
    store.close()


def test_router_question_is_answered_then_intent_runs_all_three_passes(tmp_path, repo):
    script = PassScript({"OMNI": stage_output("OMNI")})
    store = EventStore(str(tmp_path / "ledger.db"))
    relay = _relay(store, script)
    p = _compile(relay, "fix it", "normal", repo, "c1")
    assert p["status"] == "clarification_required" and script.calls() == []
    p = _ok(relay.execute(_cmd("answer_prompt_proposal_questions", {**_ref(p), "answers": [
        {"questionId": "UQ-0-1", "answer": "The login button on the home page does nothing when clicked."}]}, "a1")))
    assert script.calls() == intent_passes(repaired=())
    assert script.seen[0]["stageContext"]["operatorAnswers"][0]["questionId"] == "UQ-0-1"
    assert p["status"] == "ready_for_approval"
    store.close()


def test_execution_binding_denial_codes_are_not_redacted():
    from capt_runtime.diagnostic_receipts import safe_model_authority_reason
    assert safe_model_authority_reason(AuthorityViolation("PROMPT_PROPOSAL_SDR_HANDOFF_OMITTED_AT_EXECUTION")) \
        == "PROMPT_PROPOSAL_SDR_HANDOFF_OMITTED_AT_EXECUTION"
    assert safe_model_authority_reason(AuthorityViolation("PROMPT_PROPOSAL_X_AT_EXECUTION: /secret/path")) \
        == "MODEL_AUTHORITY_FAILURE_DETAILS_REDACTED"


def test_crash_during_engineering_is_resumable_only_with_acknowledgement(tmp_path, repo):
    script = PassScript({"OMNI": stage_output("OMNI"), "FORGE": stage_output("FORGE"), "SIGMA": _sigma})
    ledger = str(tmp_path / "ledger.db")
    store = EventStore(ledger)
    relay = _relay(store, script)
    p = _compile(relay, "Add a dark mode switch to the settings page of my app.", DEV, repo, "c1")

    def crashing(payload):
        if payload["stage"] == "SIGMA":
            raise RuntimeError("process died mid-dispatch")
        return script(payload)

    r = _relay(store, crashing).execute(_cmd("enable_prompt_proposal_software_development", _ref(p), "t1"))
    assert r["status"] == "rejected"
    store.close()
    store = EventStore(ledger)
    relay = _relay(store, script)
    state = store.require_state("prompt_proposal-" + p["proposalId"])
    assert state["compilerSession"]["phase"] == "engineering"
    assert state["compilerSession"]["software"]["toggle"]["commandId"] == "t1"  # the toggle survived
    assert state["compilationStatus"] == "draft_generated"  # never ready while incomplete
    _rejected(relay.execute(_cmd("request_prompt_proposal_approval", {**_ref(state), "selection": "upgrade"},
                                 "ap0")), "NOT_ELIGIBLE_FOR_UPGRADE")
    r = relay.execute(_cmd("resume_prompt_proposal_compilation", _ref(state), "r1"))
    assert r["status"] == "in_progress"
    r = _ok(relay.execute(_cmd("resume_prompt_proposal_compilation",
                               {**_ref(state), "acknowledgeIndeterminate": True}, "r2")))
    assert r["status"] == "ready_for_approval"
    assert r["compilerSession"]["sigma"]["passesCompleted"] == 3
    store.close()


# -- Captain decision 2026-12-11: only software-development proposals engineer --

def test_normal_proposal_cannot_pivot_to_engineering_and_makes_zero_engineering_calls(tmp_path, repo):
    script = PassScript({"OMNI": stage_output("OMNI"), "FORGE": stage_output("FORGE"), "SIGMA": _sigma})
    store = EventStore(str(tmp_path / "ledger.db"))
    relay = _relay(store, script)
    p = _compile(relay, "Add a dark mode switch to the settings page of my app.", "normal", repo, "c1")
    assert p["status"] == "ready_for_approval" and p["compilerSession"]["phase"] == "intent_complete"
    before_calls = script.calls()
    before_state = store.require_state("prompt_proposal-" + p["proposalId"])
    events_before = len(store.read_stream("prompt_proposal-" + p["proposalId"]))
    _rejected(relay.execute(_cmd("enable_prompt_proposal_software_development", _ref(p), "t1")),
              "SOFTWARE_TOGGLE_NOT_SOFTWARE_MODE")
    # Zero engineering calls, nothing recorded, the frozen proposal is untouched.
    assert script.calls() == before_calls
    assert not [c for c in script.calls() if c[0] in ("FORGE", "SIGMA")]
    assert store.require_state("prompt_proposal-" + p["proposalId"]) == before_state
    assert len(store.read_stream("prompt_proposal-" + p["proposalId"])) == events_before
    # The normal proposal's own approval path is unchanged.
    assert before_state["compilationStatus"] == "ready_for_approval"
    store.close()


def test_normal_proposal_with_open_question_is_refused_for_mode_not_pass_count(tmp_path, repo):
    script = PassScript({"OMNI": stage_output("OMNI")})
    store = EventStore(str(tmp_path / "ledger.db"))
    relay = _relay(store, script)
    p = _compile(relay, "fix it", "normal", repo, "c1")
    assert p["status"] == "clarification_required"
    _rejected(relay.execute(_cmd("enable_prompt_proposal_software_development", _ref(p), "t1")),
              "SOFTWARE_TOGGLE_NOT_SOFTWARE_MODE")
    assert script.calls() == []
    store.close()


def test_software_proposal_early_refusal_then_deliberate_success_after_pass_3(tmp_path, repo):
    unknown = "Should saved notes stay only on this computer?"
    script = PassScript(
        {"OMNI": stage_output("OMNI"), "FORGE": stage_output("FORGE"), "SIGMA": _sigma},
        critiques={("META", 1): [finding(kind="unknown", severity="material", target="scope", detail="where",
                                         needs_operator=True, question=unknown)]})
    store = EventStore(str(tmp_path / "ledger.db"))
    relay = _relay(store, script)
    p = _compile(relay, "make my app remember stuff after i close it", DEV, repo, "c1")
    _rejected(relay.execute(_cmd("enable_prompt_proposal_software_development", _ref(p), "early")),
              "SOFTWARE_TOGGLE_BEFORE_INTENT_PASS_3")
    assert not [c for c in script.calls() if c[0] in ("FORGE", "SIGMA")]
    p = _ok(relay.execute(_cmd("answer_prompt_proposal_questions", {
        **_ref(p), "answers": [{"questionId": "UQ-1-1", "answer": "Only this computer."}]}, "a1")))
    assert p["status"] == "awaiting_software_toggle"
    assert not [c for c in script.calls() if c[0] in ("FORGE", "SIGMA")]  # never silently engineered
    p = _ok(relay.execute(_cmd("enable_prompt_proposal_software_development", _ref(p), "t1")))
    assert p["status"] == "ready_for_approval"
    assert p["compilerSession"]["software"]["toggle"]["actorKind"] == "human"
    assert [c[0] for c in script.calls()].count("FORGE") >= 3 and p["compilerSession"]["sigma"]["passesCompleted"] == 3
    store.close()


def test_enable_software_unit_refuses_unrequested_session():
    from capt_runtime.prompt_compiler.passes import enable_software, new_session
    session = new_session(software_requested=False)
    session["phase"] = "intent_complete"
    session["intent"]["passesCompleted"] = 3
    with pytest.raises(AuthorityViolation, match="SOFTWARE_TOGGLE_NOT_SOFTWARE_MODE"):
        enable_software(session, actor_id="op", command_id="c", at="2026-12-11T00:00:00Z")
