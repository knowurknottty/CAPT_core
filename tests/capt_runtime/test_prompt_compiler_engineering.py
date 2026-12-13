"""FORGE/SIGMA deterministic admission, pinned evidence, and honest rendering.

These tests drive the real PromptCompiler with a scripted transport standing in
for the model. Nothing here asserts on a hardcoded success string emitted by
the code under test: every assertion checks an observable property of the
compiled proposal (prompt text, verification contract, digests, findings).
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping

import pytest

from capt_runtime.contracts import digest
from capt_runtime.prompt_compiler import (
    BoundedPromptCompilerRunner,
    CompilerProvider,
    PromptCompileRequest,
    PromptCompiler,
    PromptStageName,
    StructuredStageResult,
)
from capt_runtime.prompt_compiler.engineering import (
    E_CIRCULAR,
    E_COMPLETION_CLAIM,
    E_DROPPED,
    E_RESERVED,
    E_STAGE_REFUSED,
    E_STATE_CLAIM,
    admit_engineering_stage,
)
from capt_runtime.prompt_compiler.repository_intelligence import (
    pinned_stage_context,
    take_repository_snapshot,
)

from tests.capt_runtime.sdr_fixture import sdr_for_payload

DEV_PROMPT = "Implement and test a provider selection fix in the runtime module."


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "README.md").write_text("provider selection requires tests\n", encoding="utf-8")
    (root / "runtime.py").write_text("def select_provider():\n    return 'local'\n", encoding="utf-8")
    return root


def _stage(stage: str, **overrides: Any) -> Dict[str, Any]:
    out = {
        "stage": stage,
        "outcome": "provider selection prefers the local compiler when it is available",
        "scope": "runtime provider selection module and its tests",
        "inputs": ["bounded repository observation"],
        "outputs": ["patch to runtime.py", "regression test"],
        "constraints": ["preserve CAPT authority boundaries"],
        "successCriteria": ["regression test fails before the fix and passes after it"],
        "ambiguities": [],
        "requestedCapabilities": [],
    }
    out.update(overrides)
    return out


def _compile(
    root: Path,
    scripted: Mapping[str, Dict[str, Any]],
    *,
    prompt: str = DEV_PROMPT,
    engine: str = "AUTO",
    seen: List[Mapping[str, Any]] | None = None,
    on_payload: Callable[[Mapping[str, Any]], None] | None = None,
):
    def transport(payload: Mapping[str, Any]) -> Mapping[str, Any]:
        if seen is not None:
            seen.append(payload)
        if on_payload is not None:
            on_payload(payload)
        out = dict(scripted.get(payload["stage"], _stage(payload["stage"])))
        if payload["stage"] == "SIGMA" and "sdr" not in out:
            # Scripted SIGMA writes an SDR that carries the conserved contract
            # CAPT hands it; tests that need a missing/broken SDR say so.
            # Only items admission keeps are carried, as a faithful SIGMA would.
            admitted = admit_engineering_stage(
                payload["originalPrompt"], StructuredStageResult.from_model_output(out))
            out["sdr"] = sdr_for_payload(payload, {
                "successCriteria": admitted.success_criteria,
                "constraints": admitted.constraints,
                "inputs": admitted.inputs,
            })
        return out

    compiler = PromptCompiler(
        runner=BoundedPromptCompilerRunner(transport),
        provider=CompilerProvider("local", "test-model", "local"),
    )
    return compiler.compile(PromptCompileRequest(
        original_prompt=prompt,
        target_root=str(root),
        requested_engine=engine,
        mode="software-development",
        requested_capabilities=("cap.fs.read",),
    ))


def _engineering_section(prompt: str, header: str) -> str:
    """Return one section of the final (SIGMA) engineering contract.

    The upstream OMNI contract also has a "Constraints:" section, so search
    only after the SIGMA marker.
    """
    tail = prompt.split("SIGMA resolved outcome", 1)[1]
    return tail.split(header, 1)[1].split("\n\n", 1)[0]


def _codes(proposal) -> List[str]:
    return [q.split("]", 1)[0].lstrip("[") for q in proposal.unresolved_questions if q.startswith("[")]


# --- fabricated completion -------------------------------------------------

def test_forge_completion_claim_refuses_stage_and_does_not_advance_prompt(tmp_path):
    root = _repo(tmp_path)
    proposal = _compile(root, {
        "FORGE": _stage("FORGE", outcome="The provider fix has been implemented and verified."),
    })
    forge, sigma = proposal.stage_records[2], proposal.stage_records[3]
    # FORGE ran, but its contract was not admitted: output == input.
    assert forge.execution_enabled
    assert forge.output_digest == forge.input_digest
    assert "has been implemented" not in proposal.proposed_prompt
    assert E_COMPLETION_CLAIM in _codes(proposal)
    assert E_STAGE_REFUSED in _codes(proposal)
    # SIGMA still ran on the un-advanced prompt and its admitted contract is final.
    assert sigma.input_digest == forge.input_digest
    assert proposal.proposed_prompt_digest == sigma.output_digest


def test_legacy_state_tokens_are_never_admitted_into_contract(tmp_path):
    root = _repo(tmp_path)
    proposal = _compile(root, {
        "SIGMA": _stage("SIGMA", successCriteria=[
            "Section 16 self-audit emits BUILD_READY",
            "regression test fails before the fix and passes after it",
        ], constraints=["[SIGMA-DECIDED] use sqlite for state", "preserve CAPT authority boundaries"]),
    })
    criteria = proposal.verification_contract.acceptance_criteria
    assert criteria == ("regression test fails before the fix and passes after it",)
    assert "BUILD_READY" not in proposal.proposed_prompt
    assert "SIGMA-DECIDED" not in proposal.proposed_prompt
    assert _codes(proposal).count(E_STATE_CLAIM) == 2


def test_circular_success_criterion_is_removed(tmp_path):
    root = _repo(tmp_path)
    proposal = _compile(root, {
        "SIGMA": _stage("SIGMA", successCriteria=[
            "SIGMA reports the plan as ready",
            "the compiler emits a READY marker",
            "regression test fails before the fix and passes after it",
        ]),
    })
    assert proposal.verification_contract.acceptance_criteria == (
        "regression test fails before the fix and passes after it",
    )
    assert _codes(proposal).count(E_CIRCULAR) == 2


# --- operator-reserved decisions -------------------------------------------

def test_reserved_decision_not_raised_by_operator_becomes_decision_request(tmp_path):
    root = _repo(tmp_path)
    proposal = _compile(root, {
        "SIGMA": _stage("SIGMA", constraints=[
            "License the module under MIT",
            "preserve CAPT authority boundaries",
        ]),
    })
    prompt = proposal.proposed_prompt
    constraints_block = _engineering_section(prompt, "Constraints:\n")
    assert "MIT" not in constraints_block
    assert "Operator decision required (license): License the module under MIT" in prompt
    assert E_RESERVED in _codes(proposal)


def test_reserved_category_raised_by_operator_stays_a_constraint(tmp_path):
    root = _repo(tmp_path)
    prompt = DEV_PROMPT + " Keep the existing MIT license header on new files."
    proposal = _compile(root, {
        "SIGMA": _stage("SIGMA", constraints=["Keep the MIT license header on new files"]),
    }, prompt=prompt)
    constraints_block = _engineering_section(proposal.proposed_prompt, "Constraints:\n")
    assert "MIT license header" in constraints_block
    assert E_RESERVED not in _codes(proposal)


def test_prohibition_naming_reserved_category_is_kept_as_constraint(tmp_path):
    root = _repo(tmp_path)
    proposal = _compile(root, {
        "SIGMA": _stage("SIGMA", constraints=["Never expose the compiler endpoint publicly"]),
    })
    assert "Never expose the compiler endpoint publicly" in _engineering_section(
        proposal.proposed_prompt, "Constraints:\n")
    assert E_RESERVED not in _codes(proposal)


def test_reserved_decision_in_outcome_refuses_the_stage(tmp_path):
    root = _repo(tmp_path)
    proposal = _compile(root, {
        "FORGE": _stage("FORGE", outcome="Ship a paid plan tier and publish to PyPI"),
    })
    forge = proposal.stage_records[2]
    assert forge.output_digest == forge.input_digest
    assert E_STAGE_REFUSED in _codes(proposal)
    # The refused stage's decision request is carried into SIGMA's final prompt.
    assert "Operator decision required" in proposal.proposed_prompt


# --- ambiguity is carried, never silently resolved -------------------------

def test_forge_ambiguities_survive_sigma_reconciliation(tmp_path):
    root = _repo(tmp_path)
    proposal = _compile(root, {
        "FORGE": _stage("FORGE", ambiguities=["Timeout: 30 min or 30000 ms?"]),
        "SIGMA": _stage("SIGMA", ambiguities=[]),
    })
    open_block = _engineering_section(proposal.proposed_prompt, "Open ambiguities")
    assert "Timeout: 30 min or 30000 ms?" in open_block
    assert "Timeout: 30 min or 30000 ms?" in proposal.unresolved_questions


def test_items_sigma_omits_from_forge_are_conserved_not_dropped(tmp_path):
    """IC-06: a later stage's shorter list never retires an earlier item."""
    root = _repo(tmp_path)
    proposal = _compile(root, {
        "FORGE": _stage("FORGE", constraints=["Do not change the public CLI flags"]),
        "SIGMA": _stage("SIGMA", constraints=["preserve CAPT authority boundaries"]),
    })
    constraints_block = _engineering_section(proposal.proposed_prompt, "Constraints:\n")
    assert "Do not change the public CLI flags" in constraints_block
    assert "preserve CAPT authority boundaries" in constraints_block
    assert E_DROPPED not in _codes(proposal)
    assert proposal.status == "ready_for_approval"


def test_operator_objective_appears_verbatim_once(tmp_path):
    root = _repo(tmp_path)
    proposal = _compile(root, {})
    # Upstream (OMNI) contract embeds the objective too; the engineering label
    # appears once, and the stale "Original objective" relabelling is gone
    # from the engineering sections.
    assert proposal.proposed_prompt.count("Operator objective (verbatim") == 1
    assert proposal.proposed_prompt.startswith("Operator objective (verbatim")


# --- pinned evidence ------------------------------------------------------

def test_forge_and_sigma_observe_one_pinned_snapshot(tmp_path):
    root = _repo(tmp_path)
    seen: List[Mapping[str, Any]] = []

    def mutate_after_forge(payload):
        if payload["stage"] == "FORGE":
            (root / "late.py").write_text("print('added during compile')\n", encoding="utf-8")

    proposal = _compile(root, {}, seen=seen, on_payload=mutate_after_forge)
    contexts = {p["stage"]: p["stageContext"] for p in seen if "stageContext" in p}
    assert contexts["FORGE"]["snapshotDigest"] == contexts["SIGMA"]["snapshotDigest"]
    assert "late.py" not in contexts["SIGMA"]["repository"]["files"]
    snapshot_digest = contexts["FORGE"]["snapshotDigest"]
    assert snapshot_digest.startswith("sha256:")
    assert [r.evidence_digest for r in proposal.stage_records] == ["", "", snapshot_digest, snapshot_digest]
    # The approved prompt text commits to the snapshot.
    assert snapshot_digest in proposal.proposed_prompt
    # A fresh snapshot after the mutation differs: the digest is content-bound.
    assert take_repository_snapshot(str(root)).digest != snapshot_digest


def test_snapshot_digest_is_deterministic_and_content_bound(tmp_path):
    root = _repo(tmp_path)
    first = take_repository_snapshot(str(root))
    assert take_repository_snapshot(str(root)).digest == first.digest
    (root / "runtime.py").write_text("def select_provider():\n    return 'remote'\n", encoding="utf-8")
    assert take_repository_snapshot(str(root)).digest != first.digest


def test_stage_context_omits_per_file_hashes_but_keeps_file_list(tmp_path):
    root = _repo(tmp_path)
    ctx = pinned_stage_context(take_repository_snapshot(str(root)), ["provider selection"],
                               expectation_source="operator_objective")
    assert "fileMetadata" not in ctx["repository"]
    assert ctx["repository"]["files"] == ["README.md", "runtime.py"]


def test_no_fabricated_fallback_expectation_for_single_stage_sigma(tmp_path):
    root = _repo(tmp_path)
    seen: List[Mapping[str, Any]] = []
    _compile(root, {}, engine="SIGMA", seen=seen)
    ctx = seen[0]["stageContext"]
    assert ctx["expectationSource"] == "operator_objective"
    assert [g["expectation"] for g in ctx["gaps"]] == [DEV_PROMPT]


def test_model_authored_expectations_are_labelled_as_such(tmp_path):
    root = _repo(tmp_path)
    seen: List[Mapping[str, Any]] = []
    _compile(root, {}, seen=seen)
    forge_ctx = next(p for p in seen if p["stage"] == "FORGE")["stageContext"]
    assert forge_ctx["expectationSource"] == "upstream_stage:META"
    assert any("not by the operator" in item for item in forge_ctx["limitations"])


def test_overlong_upstream_criterion_does_not_crash_compile(tmp_path):
    root = _repo(tmp_path)
    proposal = _compile(root, {"OMNI": _stage("OMNI", successCriteria=["x" * 2000]),
                               "META": _stage("META", successCriteria=["y" * 2000])})
    assert proposal.status == "ready_for_approval"


def test_no_target_root_yields_no_snapshot_and_no_fake_observation():
    def transport(payload):
        return _stage(payload["stage"])
    proposal = PromptCompiler(
        runner=BoundedPromptCompilerRunner(transport),
        provider=CompilerProvider("local", "m", "local"),
    ).compile(PromptCompileRequest(
        original_prompt=DEV_PROMPT, target_root="", requested_engine="AUTO",
        mode="software-development", requested_capabilities=(),
    ))
    assert all(r.evidence_digest == "" for r in proposal.stage_records)
    assert "Repository observation" not in proposal.proposed_prompt


def test_proposal_provenance_digest_commits_to_snapshot_only_for_engineering(tmp_path):
    from capt_runtime.prompt_proposals import _stage_record
    root = _repo(tmp_path)
    proposal = _compile(root, {})
    by_stage = {r.stage: r for r in proposal.stage_records}
    omni = _stage_record(by_stage[PromptStageName.OMNI], proposal)
    sigma = _stage_record(by_stage[PromptStageName.SIGMA], proposal)
    r = by_stage[PromptStageName.OMNI]
    legacy_omni = {"stage": r.stage.value, "version": r.version, "inputDigest": r.input_digest,
                   "outputDigest": r.output_digest, "provider": r.provider_id, "model": r.model,
                   "endpointClass": r.endpoint_class, "executionEnabled": r.execution_enabled,
                   # IC-10: provenance also binds the exact structured result.
                   "stageResultDigest": r.result_digest}
    assert omni["provenanceDigest"] == digest(legacy_omni)
    s = by_stage[PromptStageName.SIGMA]
    expected = {"stage": s.stage.value, "version": s.version, "inputDigest": s.input_digest,
                "outputDigest": s.output_digest, "provider": s.provider_id, "model": s.model,
                "endpointClass": s.endpoint_class, "executionEnabled": s.execution_enabled,
                "stageResultDigest": s.result_digest,
                "repositorySnapshotDigest": s.evidence_digest}
    assert sigma["provenanceDigest"] == digest(expected)


# --- seeded-fault regression corpus ----------------------------------------
# A small labelled corpus in the shape of SIGMA-SDR-003 Appendix G. It is a
# regression floor for the lexicon, NOT a recall estimate for real model
# output: the phrases were written by the same author as the patterns.

_MUST_CATCH = [
    ("outcome", "All endpoints have been implemented and tested."),
    ("outcome", "The fix is already verified on CI."),
    ("outcome", "We implemented the retry logic."),
    ("outcome", "Plan state: DEPLOY_READY"),
    ("outcome", "[SIGMA-DECIDED] adopt event sourcing"),
    ("outcome", "Monetization ✅ Established as B2B seats"),
    ("outcome", "The migration is now complete."),
    ("constraints", "Tests are passing on main, so skip re-running them"),
    ("constraints", "CI is green"),
    ("successCriteria", "Self-audit marks the build as ready"),
    ("successCriteria", "The audit trail has been verified"),
    ("successCriteria", "VERIFICATION_PASSED is recorded"),
]

_MUST_ADMIT = [
    ("outcome", "The migration is complete with no data loss and a rollback path."),
    ("outcome", "Provider selection prefers local compilers when available."),
    ("successCriteria", "All tests are passing after the change"),
    ("successCriteria", "The build is green on the CI matrix"),
    ("successCriteria", "Regression test fails before the fix and passes after it"),
    ("constraints", "Do not publish to PyPI as part of this task"),
    ("constraints", "Use the existing token bucket in rate_limit.py"),
    ("constraints", "Emit a structured log line when compilation is refused"),
]


def _result_with(field: str, text: str) -> StructuredStageResult:
    raw = _stage("SIGMA")
    if field in ("outcome", "scope"):
        raw[field] = text
    else:
        raw[field] = [text]
    return StructuredStageResult.from_model_output(raw)


@pytest.mark.parametrize("field,text", _MUST_CATCH)
def test_seeded_faults_are_caught(field, text):
    admission = admit_engineering_stage(DEV_PROMPT, _result_with(field, text))
    assert admission.findings, text
    if field in ("outcome", "scope"):
        assert not admission.admitted
    else:
        key = {"successCriteria": "success_criteria"}.get(field, field)
        assert text not in getattr(admission, key)


@pytest.mark.parametrize("field,text", _MUST_ADMIT)
def test_benign_controls_are_admitted(field, text):
    admission = admit_engineering_stage(DEV_PROMPT, _result_with(field, text))
    assert admission.admitted
    assert not admission.findings, [f.describe() for f in admission.findings]


def test_admission_rejects_non_engineering_stage():
    result = StructuredStageResult.from_model_output(_stage("OMNI"))
    with pytest.raises(ValueError):
        admit_engineering_stage(DEV_PROMPT, result)
