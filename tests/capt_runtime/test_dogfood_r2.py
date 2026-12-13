"""QUAD Dogfood R2 (Capt via Dot, 2026-12-12) on candidate tree 9cfd064b.

Three corrections, each with positive and negative cases, through the supported
RuntimeCommandService entry points against a real on-disk EventStore (closed
and reopened to model a restart). The transport is a scripted ``PassScript``:
no model and no network. These tests prove CAPT's protocol, persistence and
authority behaviour, not output quality.

1. Unsupported scope: an SDR requirement that adds cloud sync the operator
   never asked for is not approvable; one the operator ruled out is refused.
2. Operator edits and answers survive restart and resume, with provenance, and
   the compiler never overwrites the operator's edited wording.
3. Expressly delegated reversible defaults are recorded, not asked; anything
   consequential, conflicting or undelegated is still asked.
Plus: the software toggle only after intent pass 3, and a usable Normal path
with zero FORGE/SIGMA calls.

Set CAPT_DOGFOOD_R2_RECEIPT=<path> to write a JSON receipt of every case.
"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path

import pytest

from capt_runtime.prompt_compiler.operator_scope import OperatorScope, delegated_by, operator_delegations
from capt_runtime.prompt_compiler.passes import operator_corpus
from capt_runtime.replay import full_replay
from capt_runtime.store import EventStore
from tests.capt_runtime.pass_scripts import PassScript, finding, intent_passes, stage_output
from tests.capt_runtime.sdr_fixture import sdr_for_payload
from tests.capt_runtime.test_quad_final_passes import _cmd, _compile, _ok, _ref, _rejected, _relay

pytestmark = pytest.mark.usefixtures("ephemeral_state_key")

DEV = "software-development"
ROUGH = "make my app remember stuff after i close it"
RECEIPT: dict = {}


@pytest.fixture(scope="module", autouse=True)
def _write_receipt():
    yield
    out = os.environ.get("CAPT_DOGFOOD_R2_RECEIPT")
    if out:
        Path(out).write_text(json.dumps(RECEIPT, indent=2, sort_keys=True, default=str) + "\n")


@pytest.fixture()
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "notes.py").write_text("NOTES = []\n")
    return root


def _engineering(script):
    return [c for c in script.calls() if c[0] in ("FORGE", "SIGMA")]


# -- 1. unsupported cloud sync --------------------------------------------------

def _sigma_with(extra_requirement):
    def sigma(payload):
        doc = sdr_for_payload(payload, feature="notes that survive a restart")
        if extra_requirement:
            doc["requirements"].append(copy.deepcopy(extra_requirement))
        return stage_output("SIGMA", sdr=doc)
    return sigma


CLOUD = {"id": "FR-2", "kind": "functional", "statement": "Sync every note to the cloud.", "priority": "must",
         "origin": "operator", "sourceSpan": "remember stuff after i close it", "assumptionRefs": [],
         "criteria": ["AC-1"]}


@pytest.mark.parametrize("case,prompt,extra,expected", [
    ("unsupported-cloud-sync", ROUGH, CLOUD, "blocked"),
    ("operator-asked-for-sync", "make my app remember stuff after i close it and sync it to my phone",
     {**CLOUD, "statement": "Sync every note to the operator's phone.",
      "sourceSpan": "sync it to my phone"}, "ready_for_approval"),
    ("operator-ruled-out-sync", ROUGH + ", and never sync it anywhere", {**CLOUD}, "refused"),
    ("no-added-scope", ROUGH, None, "ready_for_approval"),
])
def test_unsupported_scope_is_not_approvable(tmp_path, repo, case, prompt, extra, expected):
    script = PassScript({"OMNI": stage_output("OMNI"), "FORGE": stage_output("FORGE"),
                         "SIGMA": _sigma_with(extra)})
    store = EventStore(str(tmp_path / "l.db"))
    relay = _relay(store, script)
    p = _compile(relay, prompt, DEV, repo, "c")
    p = _ok(relay.execute(_cmd("enable_prompt_proposal_software_development", _ref(p), "t")))
    art = p.get("artifact") or {}
    RECEIPT["scope:" + case] = {"status": p["status"], "artifactStatus": art.get("status"),
                                "blockers": art.get("blockers"), "defects": art.get("defects")}
    assert p["status"] == expected, RECEIPT["scope:" + case]
    if expected == "blocked":
        assert any("B-SDR-SCOPE-UNSUPPORTED" in b and "cloud_sync" in b for b in art["blockers"])
        assert art["document"] is not None  # the partial SDR is kept, not discarded
        _rejected(relay.execute(_cmd("request_prompt_proposal_approval", {**_ref(p), "selection": "upgrade"},
                                     "ap")), "NOT_ELIGIBLE_FOR_UPGRADE")
    if expected == "refused":
        assert any("E-SDR-SCOPE-CONTRADICTS-OPERATOR" in d for d in art["defects"])
    store.close()


def test_scope_rule_unit_polarity_and_limits():
    scope = OperatorScope.from_corpus(ROUGH)
    assert scope.check("Sync every note to the cloud.") == [("cloud_sync", "unsupported")]
    assert scope.check("Notes stay on this computer only; no sync.") == []
    assert scope.check("Users sign in before editing.") == [("user_accounts", "unsupported")]
    assert OperatorScope.from_corpus("keep it local and never upload anything").check(
        "Upload notes nightly.") == [("cloud_sync", "contradicts")]
    # Known limit, kept visible: out-of-vocabulary capabilities are not judged.
    assert scope.check("Export every note as a PDF.") == []


# -- 2. operator edits and answers across restart and resume ------------------------

def test_operator_edit_and_answer_survive_restart_and_resume(tmp_path, repo):
    unknown = "Should saved notes stay only on this computer, or also be on your other devices?"
    script = PassScript(
        {"OMNI": stage_output("OMNI", outcome="Notes survive an app restart."), "FORGE": stage_output("FORGE"),
         "SIGMA": _sigma_with(None)},
        critiques={("META", 1): [finding(kind="unknown", severity="material", target="scope",
                                         detail="storage location", needs_operator=True, question=unknown)]})
    ledger = str(tmp_path / "l.db")
    store = EventStore(ledger)
    relay = _relay(store, script)
    p = _compile(relay, ROUGH, DEV, repo, "c1")
    assert p["status"] == "clarification_required"
    edited = "Make my notes app keep every note after I close it, with a plain list of note titles on start."
    p = _ok(relay.execute(_cmd("revise_prompt_proposal", {"proposalId": p["proposalId"],
                                                          "proposedPrompt": edited}, "e1")))
    assert p["proposedPrompt"] == edited
    stale_ref = {"proposalId": p["proposalId"], "proposalRevision": p["revision"] - 1}
    store.close()

    # Restart: the edit, its provenance and the open question are all still there.
    store = EventStore(ledger)
    relay = _relay(store, script)
    state = store.require_state("prompt_proposal-" + p["proposalId"])
    [edit] = state["compilerSession"]["operatorEdits"]
    assert edit["text"] == edited and edit["actorKind"] == "human" and edit["commandId"] == "e1"
    assert edit["editId"] == "OE-1" and edit["answersBefore"] == 0
    assert state["compilationStatus"] == "clarification_required"
    # An answer against the pre-edit revision cannot land on top of the edit.
    _rejected(relay.execute(_cmd("answer_prompt_proposal_questions", {
        **stale_ref, "answers": [{"questionId": "UQ-1-1", "answer": "x"}]}, "a-stale")), "REVISION_MISMATCH")
    calls_before = list(script.calls())
    p = _ok(relay.execute(_cmd("answer_prompt_proposal_questions", {
        **_ref(state), "answers": [{"questionId": "UQ-1-1", "answer": "Only this computer."}]}, "a1")))
    assert p["status"] == "awaiting_software_toggle"
    # Same pass resumed at its repair; nothing re-run, skipped or double-counted.
    assert script.calls() == intent_passes(repaired=())[:2] + [("OMNI", "repair", 1)] + [
        ("META", "critique", 2), ("META", "critique", 3)]
    assert script.calls()[:len(calls_before)] == calls_before
    session = p["compilerSession"]
    assert session["intent"]["passesCompleted"] == 3
    assert [a["questionId"] for a in session["answers"]] == ["UQ-1-1"]
    # The edit is the prompt; the later answer is appended verbatim, not merged away.
    assert p["proposedPrompt"].startswith(edited)
    assert "UQ-1-1" in p["proposedPrompt"] and "Only this computer." in p["proposedPrompt"]
    # The repair after the restart saw the operator's edit as operator words.
    repair = next(x for x in script.seen if x["stage"] == "OMNI" and x["step"] == "repair")
    assert repair["stageContext"]["operatorEdits"] == [{"editId": "OE-1", "text": edited}]
    assert edited in operator_corpus(ROUGH, session)
    store.close()

    store = EventStore(ledger)
    relay = _relay(store, script)
    p = store.require_state("prompt_proposal-" + p["proposalId"])
    assert full_replay(store).aggregates["prompt_proposal-" + p["proposalId"]] == p
    p = _ok(relay.execute(_cmd("enable_prompt_proposal_software_development", _ref(p), "t1")))
    assert p["status"] == "ready_for_approval"
    # Engineering keeps the operator's wording and adds the SDR handoff after it.
    assert p["proposedPrompt"].startswith(edited)
    assert "=== CAPT SDR HANDOFF (do not edit) ===" in p["proposedPrompt"]
    forge_draft = next(x for x in script.seen if x["stage"] == "FORGE" and x["step"] == "draft")
    assert forge_draft["stageContext"]["operatorEdits"][0]["text"] == edited
    RECEIPT["edits:restart-resume"] = {"status": p["status"], "edits": p["compilerSession"]["operatorEdits"],
                                       "answers": p["compilerSession"]["answers"],
                                       "promptHead": p["proposedPrompt"][:200]}
    store.close()


def test_edit_on_legacy_proposal_without_session_is_unchanged(tmp_path, repo):
    # A proposal without a governed session keeps the original revise path.
    from capt_runtime.prompt_proposals import revise_prompt_proposal  # noqa: F401  (import surface check)
    script = PassScript({"OMNI": stage_output("OMNI"), "FORGE": stage_output("FORGE"), "SIGMA": _sigma_with(None)})
    store = EventStore(str(tmp_path / "l.db"))
    relay = _relay(store, script)
    p = _compile(relay, "Add a dark mode switch to the settings page of my app.", "normal", repo, "c1")
    p = _ok(relay.execute(_cmd("revise_prompt_proposal", {"proposalId": p["proposalId"],
                                                          "proposedPrompt": "Add a dark mode switch."}, "e1")))
    assert p["proposedPrompt"] == "Add a dark mode switch."
    assert p["compilerSession"]["operatorEdits"][0]["text"] == "Add a dark mode switch."
    assert not _engineering(script)
    store.close()


# -- 3. delegated reversible defaults --------------------------------------------

FORMAT_Q = "Which file format should the notes be saved in?"


@pytest.mark.parametrize("case,prompt,question,kind,asked", [
    ("delegated-topic", ROUGH + "; you pick the file format", FORMAT_Q, "unknown", False),
    ("delegated-generic", ROUGH + ", use sensible defaults for the rest", FORMAT_Q, "unknown", False),
    ("not-delegated", ROUGH, FORMAT_Q, "unknown", True),
    ("delegation-refused-by-operator", ROUGH + "; don't just pick defaults, ask me", FORMAT_Q, "unknown", True),
    ("consequential-under-delegation", ROUGH + ", use sensible defaults for the rest",
     "Should old notes be deleted when the format changes?", "unknown", True),
    ("conflict-under-delegation", ROUGH + ", use sensible defaults for the rest",
     "You asked for local-only notes and for phone access; which one?", "conflict", True),
    ("other-topic-than-delegated", ROUGH + "; you pick the file format",
     "What should the app be called?", "unknown", True),
])
def test_delegated_reversible_defaults_are_recorded_not_asked(tmp_path, repo, case, prompt, question, kind, asked):
    script = PassScript(
        {"OMNI": stage_output("OMNI")},
        critiques={("META", 1): [finding(kind=kind, severity="material", target="constraints",
                                         detail="unstated choice", needs_operator=True, question=question)]},
        repairs={("OMNI", 1): lambda prev, payload: (
            {**copy.deepcopy(prev), "constraints": [*prev["constraints"], "Notes are saved as plain text files."]},
            [{"findingId": "F-1", "action": "repaired", "note": "chose a default"}])})
    store = EventStore(str(tmp_path / "l.db"))
    relay = _relay(store, script)
    p = _compile(relay, prompt, "normal", repo, "c")
    session = p["compilerSession"]
    RECEIPT["delegation:" + case] = {"status": p["status"], "questions": session["questions"],
                                     "delegatedDefaults": session.get("delegatedDefaults", [])}
    if asked:
        assert p["status"] == "clarification_required"
        assert [q["question"] for q in session["questions"]] == [question]
        assert not session.get("delegatedDefaults")
    else:
        assert p["status"] == "ready_for_approval", RECEIPT["delegation:" + case]
        assert session["questions"] == []
        [d] = session["delegatedDefaults"]
        assert d["question"] == question and d["delegationSpan"] in prompt  # exact operator words
        assert d["disposition"] == "delegated_reversible_default"
        repair = next(x for x in script.seen if x["stage"] == "OMNI" and x["step"] == "repair")
        assert repair["stageContext"]["delegatedDefaults"][0]["question"] == question
        assert "Choices the operator delegated" in p["proposedPrompt"] and question in p["proposedPrompt"]
        assert session["intent"]["passesCompleted"] == 3
    assert not _engineering(script)
    store.close()


def test_delegation_unit_never_covers_reserved_categories():
    delegations = operator_delegations("use sensible defaults for the rest")
    assert delegated_by({"kind": "unknown", "question": "Which license should the code use?"}, delegations) is None
    assert delegated_by({"kind": "unknown", "question": "Should we pay for a hosted database?"}, delegations) is None
    assert delegated_by({"kind": "unknown", "question": FORMAT_Q}, delegations) is not None
    assert operator_delegations("make it fast") == []


# -- toggle gate and the Normal path ------------------------------------------------

def test_software_toggle_only_after_intent_pass_3_and_normal_path_is_usable(tmp_path, repo):
    q = "Should saved notes stay only on this computer?"
    crit = {("META", 1): [finding(kind="unknown", severity="material", target="scope", detail="where",
                                  needs_operator=True, question=q)]}
    add = {("OMNI", 1): lambda prev, payload: (
        {**copy.deepcopy(prev), "constraints": [*prev["constraints"], "Notes stay on this computer only."]},
        [{"findingId": "F-1", "action": "repaired", "note": "operator answer"}])}
    # Software: refused while pass 1 waits, allowed only after pass 3.
    soft = PassScript({"OMNI": stage_output("OMNI"), "FORGE": stage_output("FORGE"), "SIGMA": _sigma_with(None)},
                      critiques=crit, repairs=add)
    store = EventStore(str(tmp_path / "s.db"))
    relay = _relay(store, soft)
    p = _compile(relay, ROUGH, DEV, repo, "s1")
    _rejected(relay.execute(_cmd("enable_prompt_proposal_software_development", _ref(p), "early")),
              "SOFTWARE_TOGGLE_BEFORE_INTENT_PASS_3")
    assert not _engineering(soft)
    p = _ok(relay.execute(_cmd("answer_prompt_proposal_questions", {
        **_ref(p), "answers": [{"questionId": "UQ-1-1", "answer": "Only this computer."}]}, "s-a")))
    assert p["status"] == "awaiting_software_toggle" and not _engineering(soft)
    p = _ok(relay.execute(_cmd("enable_prompt_proposal_software_development", _ref(p), "s-t")))
    assert p["status"] == "ready_for_approval"
    assert p["compilerSession"]["forge"]["passesCompleted"] == 3
    assert p["compilerSession"]["sigma"]["passesCompleted"] == 3
    store.close()

    # Normal: the same rough request is usable without FORGE/SIGMA, and cannot pivot.
    norm = PassScript({"OMNI": stage_output("OMNI", outcome="Notes typed in the app are kept after it closes."),
                       "FORGE": stage_output("FORGE"), "SIGMA": _sigma_with(None)}, critiques=crit, repairs=add)
    store = EventStore(str(tmp_path / "n.db"))
    relay = _relay(store, norm)
    p = _compile(relay, ROUGH, "normal", repo, "n1")
    p = _ok(relay.execute(_cmd("answer_prompt_proposal_questions", {
        **_ref(p), "answers": [{"questionId": "UQ-1-1", "answer": "Only this computer."}]}, "n-a")))
    assert p["status"] == "ready_for_approval"
    assert p["compilerSession"]["intent"]["passesCompleted"] == 3
    for text in ("Notes typed in the app are kept after it closes.", "Notes stay on this computer only.",
                 "Only this computer."):
        assert text in p["proposedPrompt"], text
    approval = _ok(relay.execute(_cmd("request_prompt_proposal_approval", {**_ref(p), "selection": "upgrade"},
                                      "n-ap")))
    assert approval["requestId"]
    _rejected(relay.execute(_cmd("enable_prompt_proposal_software_development", _ref(p), "n-t")),
              "SOFTWARE_TOGGLE_NOT_SOFTWARE_MODE")
    assert not _engineering(norm)
    RECEIPT["normal:usable-no-engineering"] = {"status": p["status"], "calls": norm.calls(),
                                               "proposedPrompt": p["proposedPrompt"]}
    RECEIPT["software:toggle-after-pass-3"] = {"calls": soft.calls()}
    store.close()
