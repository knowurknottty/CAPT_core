"""Follow-up cases ported from PR #270 rev 2 onto the integrated compiler.

Scripted transport and SDR fixture stand in for the model: deterministic
offline tests of admission and approval boundaries, not model quality.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Mapping

import pytest

from capt_runtime.errors import AuthorityViolation
from capt_runtime.prompt_compiler import (
    BoundedPromptCompilerRunner,
    CompilerProvider,
    PromptCompileRequest,
    PromptCompiler,
)
from capt_runtime.prompt_compiler.engineering import (
    E_RESERVED,
    E_RESERVED_CONFLICT,
    E_STATE_CLAIM,
)
from tests.capt_runtime.sdr_fixture import sdr_for_payload

DEV = "Implement and test a provider selection fix in the runtime module."


def _out(stage: str, **overrides: Any) -> Dict[str, Any]:
    base = {
        "stage": stage, "outcome": "provider selection prefers the local compiler",
        "scope": "runtime provider selection", "inputs": [], "outputs": ["patch"],
        "constraints": [], "successCriteria": [], "ambiguities": [], "requestedCapabilities": [],
    }
    base.update(overrides)
    return base


def _compile(tmp_path: Path, scripted: Mapping[str, Dict[str, Any]], *, prompt: str = DEV):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "runtime.py").write_text("def select():\n    return 'local'\n", encoding="utf-8")

    def transport(payload: Mapping[str, Any]) -> Mapping[str, Any]:
        out = dict(scripted.get(payload["stage"], _out(payload["stage"])))
        if payload["stage"] == "SIGMA" and "sdr" not in out:
            out["sdr"] = sdr_for_payload(payload, out)
        return out

    return PromptCompiler(
        runner=BoundedPromptCompilerRunner(transport),
        provider=CompilerProvider("local", "test-model", "local"),
    ).compile(PromptCompileRequest(
        original_prompt=prompt, target_root=str(root), requested_engine="AUTO",
        mode="software-development", requested_capabilities=("cap.fs.read",),
    ))


def _codes(proposal) -> List[str]:
    return [q.split("]", 1)[0].lstrip("[") for q in proposal.unresolved_questions if q.startswith("[")]


HEALTH = "Implement a fix so the health check script prints BUILD_READY when the service starts."


def test_b17_operator_written_state_token_is_a_literal_in_stage_items(tmp_path):
    proposal = _compile(tmp_path, {"SIGMA": _out("SIGMA", outputs=["health check prints BUILD_READY on startup"])},
                        prompt=HEALTH)
    assert "health check prints BUILD_READY on startup" in proposal.proposed_prompt
    assert E_STATE_CLAIM not in _codes(proposal)
    assert proposal.status == "ready_for_approval"


def test_b17_state_token_the_operator_did_not_write_is_still_a_claim(tmp_path):
    proposal = _compile(tmp_path, {"SIGMA": _out("SIGMA", outputs=["service reaches DEPLOY_READY"])},
                        prompt=HEALTH)
    assert "service reaches DEPLOY_READY" not in proposal.proposed_prompt
    assert E_STATE_CLAIM in _codes(proposal)


def test_b1_operator_prohibition_is_reported_as_conflict(tmp_path):
    proposal = _compile(tmp_path, {"SIGMA": _out("SIGMA", constraints=["Purchase a paid API for geocoding"])},
                        prompt=DEV + " Do not purchase a paid API.")
    assert E_RESERVED_CONFLICT in _codes(proposal)
    assert proposal.status != "ready_for_approval"


def test_unraised_reserved_category_is_not_a_conflict(tmp_path):
    proposal = _compile(tmp_path, {"SIGMA": _out("SIGMA", constraints=["Purchase a paid API for geocoding"])})
    assert E_RESERVED in _codes(proposal)
    assert E_RESERVED_CONFLICT not in _codes(proposal)


def test_b3_prohibition_clause_stays_a_constraint_when_item_is_routed_to_operator(tmp_path):
    proposal = _compile(tmp_path, {"SIGMA": _out("SIGMA", constraints=[
        "Never expose port 22, and purchase a paid service",
    ])})
    lines = proposal.proposed_prompt.splitlines()
    assert "- Never expose port 22" in lines
    assert not any(line.startswith("- ") and "purchase a paid service" in line
                   and not line.startswith("- Operator decision required") for line in lines)
    assert proposal.status != "ready_for_approval"


@pytest.mark.parametrize("status", ["blocked", "refused", "clarification_required", "draft_generated"])
def test_execution_time_check_refuses_ineligible_upgrade_binding(status):
    from capt_runtime.contracts import digest
    from capt_runtime.prompt_proposals import authoritative_proposal_binding_for_execution

    proposal = {"state": "active", "revision": 0, "originalPromptDigest": digest("o"),
                "compilationStatus": status, "proposedPrompt": "p"}
    binding = {"proposalId": "pp-abcdefgh", "proposalRevision": 0,
               "proposalSnapshotDigest": digest(proposal), "originalHumanPromptDigest": digest("o"),
               "selectedPromptKind": "upgrade", "selectedPromptDigest": digest("p")}

    class Store:
        def require_state(self, key):
            return {"scope": {"approvalBinding": binding}} if key.startswith("human_approval-") else proposal

    with pytest.raises(AuthorityViolation, match="NOT_ELIGIBLE_FOR_UPGRADE_AT_EXECUTION"):
        authoritative_proposal_binding_for_execution(Store(), "req-1", "p")


def test_execution_time_check_allows_original_selection_on_ineligible_proposal(tmp_path):
    from capt_runtime.contracts import digest
    from capt_runtime.prompt_proposals import authoritative_proposal_binding_for_execution, bind_target_identity

    identity = bind_target_identity(str(tmp_path))  # every proposal binds its target (council P0-1)
    proposal = {"state": "active", "revision": 0, "originalPromptDigest": digest("o"),
                "compilationStatus": "blocked", "proposedPrompt": "p", "targetIdentity": identity,
                "targetRoot": str(tmp_path)}
    binding = {"proposalId": "pp-abcdefgh", "proposalRevision": 0,
               "proposalSnapshotDigest": digest(proposal), "originalHumanPromptDigest": digest("o"),
               "selectedPromptKind": "original", "selectedPromptDigest": digest("o"),
               "targetIdentityDigest": digest(identity)}

    class Store:
        def require_state(self, key):
            return {"scope": {"approvalBinding": binding}} if key.startswith("human_approval-") else proposal

    assert authoritative_proposal_binding_for_execution(Store(), "req-1", "o")["selectedPromptKind"] == "original"
