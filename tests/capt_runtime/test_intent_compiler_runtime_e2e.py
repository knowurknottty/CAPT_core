"""Runtime-path integration for the OMNI -> META -> FORGE -> SIGMA compiler.

Drives the supported command entry point (RuntimeCommandService
``compile_prompt_proposal`` / ``request_prompt_proposal_approval``) against a
real on-disk EventStore, then closes and reopens the ledger. The transport is
scripted (no model, no network): these tests prove CAPT's routing, trace,
persistence and authority behaviour, not model quality.
"""
from __future__ import annotations

import time
from typing import Any, Dict, List

import pytest

from capt_runtime.prompt_compiler import BoundedPromptCompilerRunner, CompilerProvider, PromptCompiler
from capt_runtime.replay import full_replay
from capt_runtime.services import RuntimeService
from capt_runtime.store import EventStore
from desktop.m1_command_service import RuntimeCommandService
from tests.capt_runtime.pass_scripts import PassScript, engineering_passes, finding, intent_passes, pass_aware
from tests.capt_runtime.sdr_fixture import sdr_for_payload

# In-process EventStores must never reach the operator's macOS Keychain.
pytestmark = pytest.mark.usefixtures("ephemeral_state_key")

DEV = "software-development"
EXECUTION_KINDS = {"human_approval", "driver_run", "tool_execution", "mission", "task"}


def _stage(stage: str, **fields: Any) -> Dict[str, Any]:
    base = {"stage": stage, "outcome": "deliver the requested change", "scope": "the stated request",
            "inputs": [], "outputs": [], "constraints": [], "successCriteria": [], "ambiguities": [],
            "blockingQuestions": [], "assumptions": [], "requestedCapabilities": []}
    base.update(fields)
    return base


def _cmd(op: str, payload: dict, cid: str) -> dict:
    return {"commandId": cid, "operatorId": "operator", "sessionId": "session", "schemaVersion": "1.0.0",
            "correlationId": "corr-" + cid, "idempotencyKey": "idem-" + cid,
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "op": op, "payload": payload}


class _Scripted:
    def __init__(self, script: Dict[str, Any]):
        self.script = script
        self.seen: List[Dict[str, Any]] = []

    def __call__(self, payload):
        self.seen.append(payload)
        item = self.script.get(payload["stage"], _stage(payload["stage"]))
        if callable(item):
            return item(payload)
        return dict(item)


def _relay(store, transport):
    compiler = PromptCompiler(runner=BoundedPromptCompilerRunner(transport),
                              provider=CompilerProvider("local", "fixture", "local"))
    return RuntimeCommandService(store, "operator", "session", runtime_service=RuntimeService(store),
                                 prompt_compiler=compiler)


def _compile(relay, prompt, mode, root, cid):
    receipt = relay.execute(_cmd("compile_prompt_proposal", {
        "originalPrompt": prompt, "targetRoot": str(root), "promptIntelligence": "AUTO", "mode": mode,
        "provider": "local", "model": "fixture", "requestedContextBudget": 32000, "requestedCapabilities": [],
    }, cid))
    assert receipt["status"] == "accepted", receipt
    return receipt["result"]


def _kinds(store):
    return sorted(kind for _, kind, _ in store.all_aggregates())


@pytest.fixture()
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "app.py").write_text("def main():\n    return 0\n")
    return root


def _sigma_sdr(payload):
    out = _stage("SIGMA")
    out["sdr"] = sdr_for_payload(payload, feature="stock tracking with reorder flags")
    return out


def _toggle(relay, result, cid):
    receipt = relay.execute(_cmd("enable_prompt_proposal_software_development", {
        "proposalId": result["proposalId"], "proposalRevision": result["revision"]}, cid))
    assert receipt["status"] == "accepted", receipt
    return receipt["result"]


def _lineage_chains(session):
    """Every step consumed the previous step's output for its stage/phase."""
    last = {}
    for e in session["lineage"]:
        key = e["phase"]
        if e["step"] == "draft":
            last[key] = e["outputDigest"]
            continue
        assert e["inputDigest"] == last[key], e
        if e["step"] in ("repair", "validate"):
            last[key] = e["outputDigest"]


def _add_criterion(text):
    def edit(prev, payload):
        new = dict(prev)
        new["successCriteria"] = [*prev["successCriteria"], text]
        return new, [{"findingId": "F-1", "action": "repaired", "note": "added the missing criterion"}]
    return edit


def test_mixed_build_and_guide_runs_all_stages_conserves_and_survives_reopen(tmp_path, repo):
    script = PassScript(
        {"OMNI": _stage("OMNI", successCriteria=["staff guide fits on one printed page"],
                        constraints=["runs on the shop PC without a server"], inputs=["current stock list"]),
         "FORGE": _stage("FORGE"), "SIGMA": _sigma_sdr},
        critiques={("META", 1): [finding(kind="omission", severity="material", target="successCriteria",
                                         detail="no criterion says when stock needs reordering")]},
        repairs={("OMNI", 1): _add_criterion("items below a reorder level are flagged")},
    )
    ledger = str(tmp_path / "ledger.db")
    store = EventStore(ledger)
    relay = _relay(store, script)
    prompt = "Build a small inventory tracker for my shop and write a one-page guide for my staff on how to use it"
    intent = _compile(relay, prompt, DEV, repo, "mixed")

    # Intent phase only: exactly three META critique passes; FORGE/SIGMA wait for the explicit toggle.
    assert script.calls() == intent_passes(repaired=(1,))
    assert intent["status"] == "awaiting_software_toggle"
    assert intent["stageChain"] == ["OMNI", "META"]
    assert intent["artifact"] is None
    result = _toggle(relay, intent, "mixed-toggle")

    assert script.calls() == intent_passes(repaired=(1,)) + engineering_passes((), ())
    assert result["stageChain"] == ["OMNI", "META", "FORGE", "SIGMA"]
    assert [r["stageStatus"] for r in result["stageRecords"]] == ["admitted"] * 4
    session = result["compilerSession"]
    assert session["intent"]["passesCompleted"] == 3
    assert session["forge"]["passesCompleted"] == 3 and session["sigma"]["passesCompleted"] == 3
    _lineage_chains(session)
    assert result["status"] == "ready_for_approval"
    assert result["deliverables"] == ["software_design", "document:guide"]
    # Conservation: what OMNI added and what the META-driven repair added reach SIGMA, the contract,
    # the prompt and the SDR.
    sigma_draft = next(p for p in script.seen if p["stage"] == "SIGMA" and p["step"] == "draft")
    conserved = sigma_draft["stageContext"]["conservedContract"]
    assert conserved["successCriteria"] == ["staff guide fits on one printed page",
                                            "items below a reorder level are flagged"]
    for item in ("staff guide fits on one printed page", "items below a reorder level are flagged",
                 "runs on the shop PC without a server", "current stock list"):
        assert item in result["artifact"]["markdown"], item
        assert item in result["proposedPrompt"], item
    for item in conserved["successCriteria"]:
        assert item in result["verificationContract"]["acceptanceCriteria"]
    assert result["artifact"]["status"] == "valid" and result["artifact"]["document"]["requirements"]
    assert "=== CAPT SDR HANDOFF (do not edit) ===" in result["proposedPrompt"]
    assert result["artifact"]["documentDigest"] in result["proposedPrompt"]
    # Compiling is advisory: no approval or execution state exists yet (B21).
    assert not EXECUTION_KINDS & set(_kinds(store))
    store.close()

    reopened = EventStore(ledger)
    state = reopened.require_state("prompt_proposal-" + result["proposalId"])
    assert state["artifact"] == result["artifact"]
    assert state["compilationStatus"] == "ready_for_approval"
    assert full_replay(reopened).aggregates["prompt_proposal-" + result["proposalId"]] == state
    reopened.close()


def test_invalid_template_sdr_is_refused_traced_and_never_approvable(tmp_path, repo):
    def template_sdr(payload):
        out = _stage("SIGMA")
        doc = sdr_for_payload({"originalPrompt": payload["originalPrompt"], "stageContext": {}})
        doc["requirements"][0]["statement"] = "TBD"
        out["sdr"] = doc
        return out

    # SIGMA drafts a template, its critique finds it, and its "repair" changes nothing real:
    # the SDR stays invalid, so the session is refused (no fabricated readiness).
    script = PassScript(
        {"OMNI": _stage("OMNI", successCriteria=["deployment report lists every environment"]),
         "FORGE": _stage("FORGE"), "SIGMA": template_sdr},
        critiques={("SIGMA", 1): [finding(kind="weak_spot", severity="material", target="FR-1",
                                          detail="requirement statement is a placeholder")]},
    )
    ledger = str(tmp_path / "ledger.db")
    store = EventStore(ledger)
    relay = _relay(store, script)
    intent = _compile(relay, "Implement the app and write a deployment report", DEV, repo, "invalid")
    result = _toggle(relay, intent, "invalid-toggle")

    assert result["status"] == "refused"
    assert result["artifact"]["status"] == "invalid"
    defects = " ".join(result["artifact"]["defects"])
    assert "E-SDR-PLACEHOLDER" in defects and "E-SDR-CONSERVATION" in defects
    assert any("E-PASS-SDR-INVALID" in d for d in result["compilerSession"]["defects"])
    # The trace must not say SIGMA was admitted when its SDR was refused.
    statuses = {r["stage"]: r["stageStatus"] for r in result["stageRecords"]}
    assert statuses == {"OMNI": "admitted", "META": "admitted", "FORGE": "admitted", "SIGMA": "refused"}

    rejected = relay.execute(_cmd("request_prompt_proposal_approval", {
        "proposalId": result["proposalId"], "proposalRevision": result["revision"], "selection": "upgrade",
    }, "invalid-approve"))
    assert rejected["status"] == "rejected"
    assert not EXECUTION_KINDS & set(_kinds(store))
    store.close()

    reopened = EventStore(ledger)
    state = reopened.require_state("prompt_proposal-" + result["proposalId"])
    assert state["compilationStatus"] == "refused"
    assert state["stageRecords"][-1]["stageStatus"] == "refused"
    reopened.close()


@pytest.mark.parametrize("prompt,script,status,dispatched", [
    ("fix it", {}, "clarification_required", []),
    ("can you make our onboarding not suck",
     {"OMNI": _stage("OMNI", blockingQuestions=["Is onboarding a written process or a software flow?"])},
     "clarification_required", [("OMNI", "draft", 0)]),
])
def test_unclear_requests_block_honestly_without_approval_or_dispatch(tmp_path, repo, prompt, script, status,
                                                                      dispatched):
    transport = PassScript({"OMNI": script.get("OMNI", _stage("OMNI"))})
    store = EventStore(str(tmp_path / "ledger.db"))
    relay = _relay(store, transport)
    result = _compile(relay, prompt, DEV, repo, "unclear")
    assert result["status"] == status
    assert transport.calls() == dispatched
    assert result["artifact"] is None
    assert result["blockingQuestions"] and result["blockingQuestions"][0].startswith(
        "UQ-0-1: ")
    again = relay.execute(_cmd("compile_prompt_proposal", {
        "originalPrompt": prompt, "targetRoot": str(repo), "promptIntelligence": "AUTO", "mode": DEV,
        "provider": "local", "model": "fixture", "requestedContextBudget": 32000, "requestedCapabilities": [],
    }, "unclear"))
    assert again["status"] == "idempotent"
    assert transport.calls() == dispatched  # a resend never re-dispatches
    rejected = relay.execute(_cmd("request_prompt_proposal_approval", {
        "proposalId": result["proposalId"], "proposalRevision": result["revision"], "selection": "upgrade",
    }, "unclear-approve"))
    assert rejected["status"] == "rejected"
    assert "NOT_ELIGIBLE_FOR_UPGRADE" in str(rejected.get("detail") or rejected.get("error"))
    early = relay.execute(_cmd("enable_prompt_proposal_software_development", {
        "proposalId": result["proposalId"], "proposalRevision": result["revision"]}, "unclear-toggle"))
    assert early["status"] == "rejected"
    assert "SOFTWARE_TOGGLE_BEFORE_INTENT_PASS_3" in str(early.get("detail"))
    assert transport.calls() == dispatched
    assert not EXECUTION_KINDS & set(_kinds(store))
    store.close()


def test_standard_mode_mixed_request_keeps_the_build_deliverable(tmp_path, repo):
    store = EventStore(str(tmp_path / "ledger.db"))
    result = _compile(_relay(store, pass_aware(_Scripted({}))),
                      "Build a small inventory tracker for my shop and write a one-page guide for my staff "
                      "on how to use it", "normal", repo, "std-mixed")
    assert result["stageChain"] == ["OMNI", "META"]
    assert result["artifact"] is None
    assert result["deliverables"] == ["standard", "document:guide"]
    store.close()
