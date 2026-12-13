"""Offline acceptance subset for the Intent Compiler Integration Mandate R1.

Case IDs (A1-A13, B1-B22) refer to the mandate's public development corpus.
These are deterministic tests with scripted transports. They prove CAPT's
routing, lifecycle, conservation, admission and approval-gate behavior. They
are NOT evidence of model output quality (that needs held-out cases and an
authorized live run, which this suite never performs).
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional

import pytest

from capt_runtime.prompt_compiler import (
    BoundedPromptCompilerRunner,
    CompilerProvider,
    PromptCompileRequest,
    PromptCompiler,
    PromptStageName,
    StructuredStageResult,
    route_stages,
)
from capt_runtime.prompt_compiler.engineering import OperatorDecisions, admit_engineering_stage
from capt_runtime.prompt_compiler.repository_intelligence import ForgeLimits, take_repository_snapshot
from capt_runtime.prompt_compiler.sdr import build_artifact
from tests.capt_runtime.sdr_fixture import build_sdr, sdr_for_payload

DEV = "software-development"


def _stage(stage: str, **fields: Any) -> Dict[str, Any]:
    base = {
        "stage": stage, "outcome": "deliver the requested change", "scope": "the stated request",
        "inputs": [], "outputs": [], "constraints": [], "successCriteria": [], "ambiguities": [],
        "blockingQuestions": [], "assumptions": [], "requestedCapabilities": [],
    }
    base.update(fields)
    return base


def _run(prompt: str, scripted: Mapping[str, Any] | None = None, *, mode: str = DEV, engine: str = "AUTO",
         root: str = "", seen: Optional[list] = None, sigma_sdr: Optional[Callable] = None):
    scripted = dict(scripted or {})

    def transport(payload):
        if seen is not None:
            seen.append(payload)
        out = dict(scripted.get(payload["stage"], _stage(payload["stage"])))
        if payload["stage"] == "SIGMA" and "sdr" not in out:
            out["sdr"] = (sigma_sdr or (lambda p, o: sdr_for_payload(p, o)))(payload, out)
        return out

    return PromptCompiler(
        runner=BoundedPromptCompilerRunner(transport),
        provider=CompilerProvider("local", "fixture", "local"),
    ).compile(PromptCompileRequest(original_prompt=prompt, target_root=root, requested_engine=engine,
                                   mode=mode, requested_capabilities=()))


# --- routing (IC-02, IC-09) -------------------------------------------------

@pytest.mark.parametrize("case,prompt,deliverables", [
    ("A1", "my boss wants something so the team can book the conference rooms without the email chain. we use outlook",
     ("software_design",)),
    ("A3", "Implement the app and write a deployment report", ("software_design", "document:report")),
    ("A4", "Build a small inventory tracker for my shop and write a one-page guide for my staff on how to use it",
     ("software_design", "document:guide")),
    ("A5", "Build the integration with our vendor's API", ("software_design",)),
    ("A6", "simple to-do web app just for me", ("software_design",)),
    ("A10", "write a design doc for an app that logs dog walks", ("software_design",)),
])
def test_software_design_requests_route_to_sdr_with_all_deliverables(case, prompt, deliverables):
    route = route_stages(PromptCompileRequest(original_prompt=prompt, mode=DEV))
    assert route.stage_chain[-1] is PromptStageName.SIGMA, case
    assert route.produces_sdr, case
    assert route.deliverables == deliverables, case


def test_A9_standard_mode_cover_letter_has_no_sdr_route():
    for mode in ("normal", DEV):
        route = route_stages(PromptCompileRequest(original_prompt="write a cover letter for a barista job", mode=mode))
        assert route.stage_chain == (PromptStageName.OMNI, PromptStageName.META)
        assert not route.produces_sdr


def test_A2_ambiguous_deliverable_is_never_routed_to_sdr_or_ready():
    # "onboarding" may be a process document or a software tool. The router
    # must not assume software (no SDR route); deciding which is OMNI's
    # blocking question, and that question blocks readiness.
    prompt = "can you make our onboarding not suck"
    route = route_stages(PromptCompileRequest(original_prompt=prompt, mode=DEV))
    assert not route.produces_sdr
    unconfigured = PromptCompiler().compile(PromptCompileRequest(original_prompt=prompt, mode=DEV))
    assert unconfigured.status == "compiler_unavailable"  # honest: no compiler, no fabricated output
    assert unconfigured.artifact is None
    asked = _run(prompt, {"OMNI": _stage(
        "OMNI", blockingQuestions=["Is onboarding a written process for new hires or a software flow in a product?"])})
    # Model-raised blocking questions yield "blocked" (clarification_required is
    # reserved for the deterministic pre-dispatch gate); either way not ready.
    assert asked.status == "blocked"
    assert asked.blocking_questions
    assert asked.artifact is None


def test_B5_explicit_sigma_on_do_it_cannot_bypass_clarification():
    route = route_stages(PromptCompileRequest(original_prompt="do it", mode=DEV, requested_engine="SIGMA"))
    assert route.requires_clarification
    proposal = _run("do it", engine="SIGMA")
    assert proposal.status == "clarification_required"
    assert all(not r.execution_enabled for r in proposal.stage_records)


def test_B6_short_actionable_task_is_not_rejected_for_word_count():
    route = route_stages(PromptCompileRequest(original_prompt="Fix parser crash", mode=DEV))
    assert not route.requires_clarification
    assert route_stages(PromptCompileRequest(original_prompt="fix it", mode=DEV)).requires_clarification


def test_explicit_engineering_stage_is_a_preview_never_ready():
    proposal = _run("Fix the parser crash in the config loader", engine="FORGE")
    assert proposal.status == "draft_generated"


# --- lifecycle and conservation (IC-03, IC-06, IC-14) ----------------------

def test_valid_sdr_route_is_ready_and_carries_a_populated_artifact():
    proposal = _run("Implement the app and write a deployment report", {
        "OMNI": _stage("OMNI", successCriteria=["deployment report lists every environment"]),
    })
    assert proposal.status == "ready_for_approval", proposal.unresolved_questions
    artifact = proposal.artifact
    assert artifact["kind"] == "software_design_requirements" and artifact["status"] == "valid"
    assert "deployment report lists every environment" in artifact["markdown"]
    assert artifact["document"]["requirements"][0]["origin"] == "operator"


def test_A13_empty_engineering_arrays_never_erase_prior_criteria():
    proposal = _run("Implement and test a provider selection fix", {
        "OMNI": _stage("OMNI", successCriteria=["OMNI criterion holds"]),
        "META": _stage("META", successCriteria=["META criterion holds"]),
        "FORGE": _stage("FORGE"),
        "SIGMA": _stage("SIGMA", sdr=None),
    })
    criteria = proposal.verification_contract.acceptance_criteria
    assert "OMNI criterion holds" in criteria and "META criterion holds" in criteria
    assert proposal.status == "refused"  # required SDR missing => no enhanced readiness
    assert any("E-SDR-MISSING" in d for d in proposal.artifact["defects"])


def test_A11_sigma_refusal_is_refused_not_ready():
    proposal = _run("Implement and test a provider selection fix", {
        "SIGMA": _stage("SIGMA", outcome="The fix has been implemented and verified."),
    })
    assert proposal.status == "refused"
    sigma = proposal.stage_records[-1]
    assert sigma.status == "refused"
    assert proposal.artifact["status"] == "invalid"


def test_B8_refused_forge_blocks_eligibility_even_if_sigma_is_valid():
    proposal = _run("Implement and test a provider selection fix", {
        "FORGE": _stage("FORGE", outcome="Plan state: BUILD_READY"),
    })
    assert proposal.stage_records[2].status == "refused"
    assert proposal.artifact["status"] == "valid"
    assert proposal.status == "refused"


def test_blocking_question_blocks_but_keeps_partial_artifact():
    proposal = _run("Build the integration with our vendor's API", {
        "OMNI": _stage("OMNI", blockingQuestions=["Which vendor and which API documentation apply?"]),
    })
    assert proposal.status == "blocked"
    assert proposal.blocking_questions == ("Which vendor and which API documentation apply?",)
    assert proposal.artifact is not None  # partial document is still a product result


def test_advisory_ambiguity_alone_does_not_block():
    proposal = _run("Implement and test a provider selection fix", {
        "OMNI": _stage("OMNI", ambiguities=["Preferred log format?"]),
    })
    assert proposal.status == "ready_for_approval"


# --- SDR admission (IC-01, IC-08) ---------------------------------------------

PROMPT = "Build a small inventory tracker for my shop"


def test_operator_origin_requires_exact_quote():
    doc = build_sdr(PROMPT, operator_span="Build an enterprise ERP")
    _artifact, validation = build_artifact(doc, original_prompt=PROMPT)
    assert any("E-SDR-SOURCE-SPAN" in d for d in validation.defects)


def test_template_output_is_rejected():
    doc = build_sdr(PROMPT)
    doc["sections"][0]["items"] = ["TBD"]
    doc["requirements"][0]["statement"] = "TBD"
    _artifact, validation = build_artifact(doc, original_prompt=PROMPT)
    codes = " ".join(validation.defects)
    assert "E-SDR-SECTION-EMPTY" in codes and "E-SDR-PLACEHOLDER" in codes


def test_traceability_is_checked_both_ways():
    doc = build_sdr(PROMPT)
    doc["acceptanceCriteria"].append({"id": "AC-2", "predicate": "orphan", "method": "m", "threshold": ""})
    doc["requirements"][0]["criteria"] = ["AC-9"]
    _artifact, validation = build_artifact(doc, original_prompt=PROMPT)
    text = " ".join(validation.defects)
    assert "unknown criterion 'AC-9'" in text and "AC-2 is not owned" in text


def test_B7_admitted_input_missing_from_sdr_fails_conservation():
    doc = build_sdr(PROMPT)
    _artifact, validation = build_artifact(doc, original_prompt=PROMPT,
                                           conserved_inputs=["supplied CSV schema: sku,qty,location"])
    assert any("E-SDR-CONSERVATION" in d for d in validation.defects)
    doc2 = build_sdr(PROMPT, inputs=["supplied CSV schema: sku,qty,location"])
    _artifact, ok = build_artifact(doc2, original_prompt=PROMPT,
                                   conserved_inputs=["supplied CSV schema: sku,qty,location"])
    assert ok.admitted


def test_open_decision_and_irreversible_assumption_block():
    doc = build_sdr(PROMPT)
    doc["decisions"] = [{"id": "DEC-1", "question": "Hosting?", "options": ["local", "cloud"],
                         "status": "open", "operatorSpan": ""}]
    doc["assumptions"] = [{"id": "ASM-1", "statement": "Single shop location", "reversible": False,
                           "reversal": "", "affects": ["FR-1"]}]
    _artifact, validation = build_artifact(doc, original_prompt=PROMPT)
    assert validation.admitted and validation.status == "blocked"
    assert len(validation.blockers) == 2


@pytest.mark.parametrize("breaker", ["blocked_section", "blocking_question", "open_decision", "irreversible"])
def test_sdr_validator_blockers_gate_proposal_status_end_to_end(breaker):
    # Regression: only lexical decision requests used to reach the lifecycle
    # gate, so an SDR the validator itself marked "blocked" still produced
    # ready_for_approval. Every validator blocker must block the proposal.
    def sigma(payload, own):
        doc = sdr_for_payload(payload, own)
        if breaker == "blocked_section":
            doc["sections"][4] = {"key": "integrations", "status": "blocked", "items": [],
                                  "reason": "Hosting platform is not stated."}
        elif breaker == "blocking_question":
            doc["openQuestions"] = [{"id": "Q-1", "question": "Which calendar platform?", "blocking": True,
                                     "consequence": "Determines the integration."}]
        elif breaker == "open_decision":
            doc["decisions"] = [{"id": "DEC-1", "question": "Hosting?", "options": ["local", "cloud"],
                                 "status": "open", "operatorSpan": ""}]
        else:
            doc["assumptions"] = [{"id": "ASM-1", "statement": "Single shop location", "reversible": False,
                                   "reversal": "", "affects": ["FR-1"]}]
        return doc

    proposal = _run("Build a small inventory tracker for my shop", sigma_sdr=sigma)
    assert proposal.artifact["status"] == "blocked"
    assert proposal.status == "blocked"
    assert proposal.blocking_questions
    unblocked = _run("Build a small inventory tracker for my shop")
    assert unblocked.status == "ready_for_approval" and unblocked.artifact["status"] == "valid"


def test_two_unrelated_requests_produce_different_documents():
    a, _ = build_artifact(build_sdr("Book conference rooms in Outlook", feature="room booking"),
                          original_prompt="Book conference rooms in Outlook")
    b, _ = build_artifact(build_sdr("Track my personal tasks offline", feature="offline task tracking"),
                          original_prompt="Track my personal tasks offline")
    assert a["documentDigest"] != b["documentDigest"]


def test_B17_quoted_operator_text_is_not_a_completion_claim():
    prompt = "Write a design doc; our CI prints 'tests passed' and BUILD_READY when green"
    doc = build_sdr(prompt, operator_span="our CI prints 'tests passed' and BUILD_READY when green")
    doc["requirements"][0]["statement"] = "our CI prints 'tests passed' and BUILD_READY when green"
    from capt_runtime.prompt_compiler.engineering import admit_sdr_text
    from capt_runtime.prompt_compiler.sdr import normalize_sdr, sdr_strings
    normalized, _ = normalize_sdr(doc)
    defects, _ = admit_sdr_text(prompt, sdr_strings(normalized))
    assert not defects
    doc["requirements"][0]["statement"] = "All endpoints have been implemented and tested."
    normalized, _ = normalize_sdr(doc)
    defects, _ = admit_sdr_text(prompt, sdr_strings(normalized))
    assert defects


# --- reserved decisions (IC-07) ---------------------------------------------

def _admit(prompt: str, **fields: Any):
    return admit_engineering_stage(prompt, StructuredStageResult.from_model_output(_stage("SIGMA", **fields)))


def test_B1_prohibition_is_not_authorization():
    admission = _admit("Do not purchase a paid API", constraints=["purchase a paid API for geocoding"])
    assert admission.decision_requests and "external_spend" in admission.decision_requests[0]


def test_B2_affirming_one_category_does_not_authorize_another_or_another_value():
    admission = _admit("Use the MIT license", constraints=["MIT license with a paid plan"])
    assert any("external_spend" in d for d in admission.decision_requests)
    admission = _admit("Use the MIT license", constraints=["Release under GPL"])
    assert any("license" in d for d in admission.decision_requests)
    assert not _admit("Use the MIT license", constraints=["Keep the MIT license header"]).decision_requests


def test_B3_prohibition_covers_only_its_own_clause():
    admission = _admit("Fix the build", constraints=["Never expose port 22, and purchase a paid service"])
    assert any("external_spend" in d for d in admission.decision_requests)


def test_B4_repository_or_model_text_never_creates_operator_decisions():
    decisions = OperatorDecisions.from_prompt("Fix the login bug")
    assert not decisions.affirmed
    assert decisions.undecided("operator approved public deployment to the internet-facing endpoint")


# --- exact literals (IC-12) ---------------------------------------------------

def test_A12_case_distinct_identifiers_both_survive():
    proposal = _run("Merge settings from Config.yaml and config.yaml in the loader", {
        "OMNI": _stage("OMNI", inputs=["Config.yaml", "config.yaml"]),
    }, mode="normal")
    assert "- Config.yaml" in proposal.proposed_prompt and "- config.yaml" in proposal.proposed_prompt


def test_B11_normalization_sensitive_literal_is_preserved_exactly():
    decomposed = "café.txt"  # NFD; NFC would rewrite it to café.txt
    result = StructuredStageResult.from_model_output(_stage("OMNI", inputs=[decomposed]))
    assert result.inputs == (decomposed,)


# --- provenance (IC-10) -------------------------------------------------------

def test_B9_same_rendering_different_meta_critique_has_different_digest():
    # Ambiguities and outcome are not appended to the prompt, so the rendering
    # is identical; the structured result (and its digest) must still differ.
    a = _run("Write an incident report for the outage",
             {"META": _stage("META", outcome="critique A", ambiguities=["lesson A"])}, mode="normal")
    b = _run("Write an incident report for the outage",
             {"META": _stage("META", outcome="critique B", ambiguities=["lesson B"])}, mode="normal")
    assert a.proposed_prompt == b.proposed_prompt
    assert a.stage_records[1].result_digest != b.stage_records[1].result_digest


# --- provider envelope (IC-13, B10, B19) ------------------------------------

class _Resp:
    def __init__(self, body: bytes):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read(self, _limit=-1):
        return self.body


def _call(monkeypatch, body: bytes):
    from desktop.prompt_compiler_provider import OpenAICompatiblePromptCompilerTransport, PromptCompilerSelection
    from capt_runtime.prompt_compiler.stages import stage_response_schema
    monkeypatch.setattr("capt_runtime.http_client.open_url", lambda *_a, **_k: _Resp(body))
    sel = PromptCompilerSelection("p", "m", "http://127.0.0.1:9/v1", "local", "", False)
    transport = OpenAICompatiblePromptCompilerTransport(sel)
    transport._resolved_model = "m"
    return transport({"responseSchema": stage_response_schema(), "stage": "OMNI"})


def _env(content: str, finish: str = "stop") -> bytes:
    return json.dumps({"choices": [{"finish_reason": finish, "message": {"content": content}}]}).encode()


@pytest.mark.parametrize("body,code", [
    (_env('{"stage": "OMNI", "nested": {"a": 1, "a": 2}}'), "STRUCTURED_RESPONSE_INVALID"),
    (_env('{"stage": "OMNI", "x": NaN}'), "STRUCTURED_RESPONSE_INVALID"),
    (_env(json.dumps(_stage("OMNI")), finish="content_filter"), "STRUCTURED_RESPONSE_FILTERED"),
    (_env(json.dumps(_stage("OMNI")), finish="length"), "STRUCTURED_RESPONSE_TRUNCATED"),
    (b'{"choices": [{"message": {"content": "{}"}}], "choices": []}', "STRUCTURED_RESPONSE_INVALID"),
])
def test_B10_strict_envelope_classification(monkeypatch, body, code):
    from desktop.prompt_compiler_provider import CompilerResponseError, _failure_code
    with pytest.raises(CompilerResponseError) as info:
        _call(monkeypatch, body)
    assert _failure_code(info.value) == code


def test_B19_uncertain_remote_outcome_stops_failover(monkeypatch):
    from desktop.prompt_compiler_provider import FailoverPromptCompiler

    calls = []

    def remote(payload):
        calls.append("remote")
        raise TimeoutError("read timed out")

    def local(payload):
        calls.append("local")
        return _stage(payload["stage"])

    remote_c = PromptCompiler(runner=BoundedPromptCompilerRunner(remote),
                              provider=CompilerProvider("openrouter", "m", "remote"),
                              remote_compilation_authorized=True)
    local_c = PromptCompiler(runner=BoundedPromptCompilerRunner(local), provider=CompilerProvider("l", "m", "local"))
    proposal = FailoverPromptCompiler([remote_c, local_c]).compile(
        PromptCompileRequest(original_prompt="Write an incident report for the outage"))
    assert calls == ["remote"]
    assert proposal.status == "compiler_unavailable"
    assert "usage unknown" in proposal.rationale


# --- repository observation bounds (IC-11, B12) -----------------------------

def test_B12_entry_bound_truncates_and_outside_symlink_is_not_followed(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    outside = tmp_path / "secret_outside"
    outside.mkdir()
    (outside / "leak.txt").write_text("outside")
    os.symlink(outside, root / "link")
    for i in range(30):
        (root / ("f%02d.txt" % i)).write_text("x")
    snap = take_repository_snapshot(str(root), ForgeLimits(max_entries=10))
    assert snap.truncated
    snap_full = take_repository_snapshot(str(root))
    assert not any("leak" in f["path"] for f in snap_full.scan.files)
    assert "link" in snap_full.scan.excluded


# --- approval gate (IC-04, B14, B22) -----------------------------------------

def _cmd(op: str, payload: dict, cid: str) -> dict:
    return {"commandId": cid, "operatorId": "operator", "sessionId": "session", "schemaVersion": "1.0.0",
            "correlationId": "corr-" + cid, "idempotencyKey": "idem-" + cid,
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "op": op, "payload": payload}


def test_B14_blocked_proposal_never_reaches_approval_builder(tmp_path, monkeypatch):
    from capt_runtime import prompt_proposals
    from capt_runtime.services import RuntimeService
    from capt_runtime.store import EventStore
    from desktop.m1_command_service import RuntimeCommandService

    def transport(payload):
        return _stage(payload["stage"], blockingQuestions=["Which calendar system is authoritative?"])

    compiler = PromptCompiler(runner=BoundedPromptCompilerRunner(transport),
                              provider=CompilerProvider("local", "fixture", "local"))
    root = tmp_path / "repo"
    root.mkdir()
    store = EventStore(str(tmp_path / "ledger.db"))
    relay = RuntimeCommandService(store, "operator", "session", runtime_service=RuntimeService(store),
                                  prompt_compiler=compiler)
    proposal = relay.execute(_cmd("compile_prompt_proposal", {
        "originalPrompt": "Write an incident report for the outage", "targetRoot": str(root),
        "promptIntelligence": "AUTO", "mode": "normal", "provider": "mtplx", "model": "qwen3.8-27b-mtplx",
        "requestedContextBudget": 64000, "requestedCapabilities": [],
    }, "c1"))["result"]
    # capt.passes/1: OMNI's blocking question is about the operator's intent,
    # so it is asked of the operator (UQ-0-1) before META pass 1; still never
    # approvable.
    assert proposal["status"] == "clarification_required"
    assert proposal["blockingQuestions"] == ["UQ-0-1: Which calendar system is authoritative?"]

    builder_calls = []
    real_builder = prompt_proposals.request_model_prompt_approval

    def spy(*args, **kwargs):
        builder_calls.append(args[1].get("selectedPromptKind"))
        return real_builder(*args, **kwargs)

    monkeypatch.setattr(prompt_proposals, "request_model_prompt_approval", spy)
    base = {"proposalId": proposal["proposalId"], "proposalRevision": proposal["revision"]}
    upgrade = relay.execute(_cmd("request_prompt_proposal_approval", {**base, "selection": "upgrade"}, "a1"))
    assert upgrade["status"] == "rejected"
    assert builder_calls == []
    assert all(kind != "human_approval" for _, kind, _ in store.all_aggregates())
    # B22: the operator's own original prompt remains an explicit, distinct choice.
    original = relay.execute(_cmd("request_prompt_proposal_approval", {**base, "selection": "original"}, "a2"))
    assert original["status"] == "accepted", original
    assert builder_calls == ["original"]
    store.close()


def test_meta_additions_reach_the_executor_prompt_in_standard_mode():
    # Regression (IC-06): META criteria/constraints used to reach only the
    # verification contract; the executor's prompt never showed them.
    proposal = _run("write a cover letter for a barista job", {
        "OMNI": _stage("OMNI", successCriteria=["Under 300 words"]),
        "META": _stage("META", successCriteria=["Under 300 words", "Opens with a customer-service example"],
                       constraints=["Do not invent employers"]),
    }, mode="normal")
    prompt = proposal.proposed_prompt
    assert "- Opens with a customer-service example" in prompt
    assert "- Do not invent employers" in prompt
    assert prompt.count("- Under 300 words") == 1
    assert "Opens with a customer-service example" in proposal.verification_contract.acceptance_criteria
