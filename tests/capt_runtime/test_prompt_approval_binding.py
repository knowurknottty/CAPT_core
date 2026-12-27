from __future__ import annotations

import pytest

from capt_runtime import commands
from capt_runtime.errors import AuthorityViolation
from capt_runtime.prompt_approval import request_model_prompt_approval
from capt_runtime.services import RuntimeService
from capt_runtime.store import EventStore

DIGEST = "sha256:" + "a" * 64


def meta(command_id: str, actor_kind: str, key: str):
    return commands.command(
        command_id=command_id,
        idempotency_key=key,
        operation_fingerprint="sha256:" + "b" * 64,
        correlation_id="corr",
        actor_id="operator",
        actor_kind=actor_kind,
        issued_at="2026-08-16T00:00:00Z",
    )


def request(request_id: str, digest: str = DIGEST):
    return {
        "schemaVersion": "1.0.0",
        "requestId": request_id,
        "missionId": "m-1",
        "taskId": "t-1",
        "requestedCapability": "cap.fs.read",
        "resource": "/tmp",
        "operation": "ModelOperatorInspection",
        "scope": {"kind": "filesystem", "rootPath": "/tmp", "recursive": True},
        "riskClassification": "low",
        "policyReason": "Approve exact model-visible prompt.",
        "requestedBy": {"actorId": "exec-1", "kind": "execution_plane"},
        "expiresAt": "2030-01-01T00:00:00Z",
        "correlationId": "corr",
        "createdAt": "2026-08-16T00:00:00Z",
        "promptAssemblyDigest": digest,
    }


def approve(svc: RuntimeService, request_id: str):
    svc.submit_human_approval_decision(
        {
            "schemaVersion": "1.0.0",
            "requestId": request_id,
            "decision": "approve",
            "operatorId": "operator",
            "decidedAt": "2026-08-16T00:00:01Z",
            "note": None,
            "idempotencyKey": "approve-" + request_id,
            "correlationId": "corr",
            "sessionId": "sess",
        },
        meta("approve-" + request_id, "human", "approve-" + request_id),
    )


def test_durable_approved_prompt_digest_is_required_and_survives_restart(tmp_path):
    db = str(tmp_path / "ledger.db")
    store = EventStore(db)
    svc = RuntimeService(store)
    svc.request_human_approval(request("r-1"), meta("request-1", "execution_plane", "request-1"))
    approve(svc, "r-1")
    assert svc.require_approved_prompt_assembly("r-1", DIGEST, "ModelOperatorInspection")["state"] == "approved"
    store.close()

    store = EventStore(db)
    svc = RuntimeService(store)
    assert svc.require_approved_prompt_assembly("r-1", DIGEST, "ModelOperatorInspection")["promptAssemblyDigest"] == DIGEST
    store.close()


def test_unapproved_and_stale_or_wrong_digest_receipts_fail_closed(tmp_path):
    store = EventStore(str(tmp_path / "ledger.db"))
    svc = RuntimeService(store)
    svc.request_human_approval(request("r-2"), meta("request-2", "execution_plane", "request-2"))
    with pytest.raises(AuthorityViolation, match="NOT_APPROVED"):
        svc.require_approved_prompt_assembly("r-2", DIGEST, "ModelOperatorInspection")
    approve(svc, "r-2")
    with pytest.raises(AuthorityViolation, match="DIGEST_MISMATCH"):
        svc.require_approved_prompt_assembly("r-2", "sha256:" + "c" * 64, "ModelOperatorInspection")
    with pytest.raises(AuthorityViolation, match="OPERATION_MISMATCH"):
        svc.require_approved_prompt_assembly("r-2", DIGEST, "OtherOperation")
    store.close()


def test_runtime_planner_builds_prompt_approval_receipt_for_exact_model_assembly(tmp_path):
    store = EventStore(str(tmp_path / "ledger.db"))
    svc = RuntimeService(store)
    target = tmp_path / "project"
    target.mkdir()
    intent = {
        "requestId": "r-model-1",
        "missionId": "m-model-1",
        "taskId": "t-model-1",
        "driverRunId": "dr-model-1",
        "objective": "Inspect the repository and report concrete findings.",
        "targetRoot": str(target),
        "provider": "ollama",
        "model": "qwen",
        "responseMode": "SPOCK",
        "promptEnhancement": "OFF",
        "reasoningEffort": "xhigh",
    }
    result = request_model_prompt_approval(
        svc,
        intent,
        meta("prompt-request-1", "human", "prompt-request-1"),
    )

    assert result["requestId"] == "r-model-1"
    assert result["missionId"] == "m-model-1"
    assert result["taskId"] == "t-model-1"
    assert result["driverRunId"] == "dr-model-1"
    assert result["promptAssemblyDigest"].startswith("sha256:")

    state = store.require_state("human_approval-r-model-1")
    assert state["state"] == "requested"
    assert state["operation"] == "ModelOperatorInspection"
    assert state["promptAssemblyDigest"] == result["promptAssemblyDigest"]
    assert state["scope"]["approvalBinding"]["reasoningEffort"] == "xhigh"
    assert result["reasoningEffort"] == "xhigh"

    approve(svc, "r-model-1")
    approved = svc.require_approved_prompt_assembly(
        "r-model-1",
        result["promptAssemblyDigest"],
        "ModelOperatorInspection",
    )
    assert approved["state"] == "approved"
    store.close()




def test_4096_token_smoke_budget_is_approvable_and_pinned(tmp_path):
    store = EventStore(str(tmp_path / "smoke.db"))
    try:
        target = tmp_path / "project"
        target.mkdir()
        receipt = request_model_prompt_approval(
            RuntimeService(store),
            {
                "requestId": "approval-smoke",
                "missionId": "m-smoke",
                "taskId": "t-smoke",
                "driverRunId": "dr-smoke",
                "objective": "Return CAPT_SMOKE_OK.",
                "targetRoot": str(target),
                "provider": "openrouter",
                "model": "xiaomi/mimo-v2.6-flash",
                "requestedContextBudget": 4_096,
            },
            meta("smoke", "human", "smoke"),
        )
        approved = store.require_state("human_approval-approval-smoke")
        assert approved["state"] == "requested"
        assert approved["scope"]["approvalBinding"]["requestedContextBudget"] == 4_096
        assert approved["promptAssemblyDigest"] == receipt["promptAssemblyDigest"]
    finally:
        store.close()


@pytest.mark.parametrize("bad_budget", (0, -1, False, True, 4096.0, "4096", None))
def test_invalid_context_selector_fails_before_creating_approval(tmp_path, bad_budget):
    store = EventStore(str(tmp_path / "invalid.db"))
    try:
        target = tmp_path / "project"
        target.mkdir()
        with pytest.raises(AuthorityViolation, match="REQUESTED_CONTEXT_BUDGET_INVALID"):
            request_model_prompt_approval(
                RuntimeService(store),
                {
                    "requestId": "approval-invalid",
                    "objective": "Return CAPT_SMOKE_OK.",
                    "targetRoot": str(target),
                    "provider": "openrouter",
                    "model": "deepseek/deepseek-v4.1-flash",
                    "requestedContextBudget": bad_budget,
                },
                meta("invalid-budget", "human", "invalid-budget"),
            )
        assert store.load_state("human_approval-approval-invalid") is None
    finally:
        store.close()

def test_cohort_vessel_count_is_bound_into_exact_prompt_approval(tmp_path):
    target = tmp_path / "project"
    target.mkdir()

    def plan(db_name: str, request_id: str, vessels: int):
        store = EventStore(str(tmp_path / db_name))
        svc = RuntimeService(store)
        result = request_model_prompt_approval(
            svc,
            {
                "requestId": request_id,
                "missionId": "m-" + request_id,
                "taskId": "t-" + request_id,
                "driverRunId": "dr-" + request_id,
                "objective": "Analyze the same evidence.",
                "targetRoot": str(target),
                "provider": "openrouter",
                "model": "example/model",
                "cohortSpec": {
                    "cohortId": "c01",
                    "vesselsPerCohort": vessels,
                    "configurationId": "xhigh",
                },
            },
            meta("cmd-" + request_id, "human", "key-" + request_id),
        )
        state = store.require_state("human_approval-" + request_id)
        binding = state["scope"]["approvalBinding"]
        store.close()
        return result, binding

    twenty_two, binding_22 = plan("22.db", "r22", 22)
    one_eleven, binding_111 = plan("111.db", "r111", 111)

    assert twenty_two["promptAssemblyDigest"] != one_eleven["promptAssemblyDigest"]
    assert binding_22["cohortSpec"]["vesselsPerCohort"] == 22
    assert binding_111["cohortSpec"]["vesselsPerCohort"] == 111
    assert twenty_two["cohortSpec"]["vesselsPerCohort"] == 22
    assert one_eleven["cohortSpec"]["vesselsPerCohort"] == 111

@pytest.mark.parametrize("allowed_budget", (1, 8_192, 48_000, 262_144, 1_048_576))
def test_nonpreset_context_capacity_binds_without_forcing_large_memory_pack(tmp_path, allowed_budget):
    store = EventStore(str(tmp_path / ("context-%d.db" % allowed_budget)))
    try:
        target = tmp_path / "project"
        target.mkdir(exist_ok=True)
        receipt = request_model_prompt_approval(
            RuntimeService(store),
            {
                "requestId": "approval-context-" + str(allowed_budget),
                "objective": "Inspect a small subset of evidence.",
                "targetRoot": str(target),
                "provider": "openrouter",
                "model": "deepseek/deepseek-v4.1-flash-1017",
                "requestedContextBudget": allowed_budget,
            },
            meta("nonpreset-%d" % allowed_budget, "human", "context"),
        )
        state = store.require_state("human_approval-approval-context-" + str(allowed_budget))
        assert state["scope"]["approvalBinding"]["requestedContextBudget"] == allowed_budget
        assert state["state"] == "requested"
        assert receipt["promptAssemblyDigest"]
    finally:
        store.close()


def test_model_approval_window_is_sixty_minutes_from_issuance():
    """Operator chose 60 minutes on 2026-12-27; the old 15 was unmeasured."""
    from capt_runtime.prompt_approval import MODEL_APPROVAL_WINDOW_MINUTES, _expiry_from

    assert MODEL_APPROVAL_WINDOW_MINUTES == 60
    assert _expiry_from("2026-12-27T16:00:00Z") == "2026-12-27T17:00:00Z"
    assert _expiry_from("2026-12-27T23:30:00+00:00") == "2026-12-28T00:30:00Z"
