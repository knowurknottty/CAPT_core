"""Durable PromptProposal planning and exact HumanApproval selection."""
from __future__ import annotations

from typing import Any, Dict

from . import commands
from .aggregates.prompt_proposal import PromptProposalAggregate
from .contracts import digest, require
from .errors import AuthorityViolation
from .prompt_approval import request_model_prompt_approval
from .prompt_compiler import PromptCompileRequest, PromptCompiler
from .store import AppendRequest


def _suffix(key: str) -> str:
    value = commands.fingerprint("prompt_proposal_attempt", {"idempotencyKey": key})
    return value.split(":", 1)[1][:24]


def _require_human(metadata: Dict[str, Any]) -> None:
    require("CommandMetadata", metadata)
    if metadata.get("actor", {}).get("kind") != "human":
        raise AuthorityViolation("PROMPT_PROPOSAL_MUST_BE_HUMAN_AUTHORED")


_STAGE_RATIONALE_MAX = 8192
_LIST_MAX_ITEMS = 128
_ITEM_MAX_CHARS = 2048
_TRUNCATION_MARK = " [truncated]"


def _bounded_list(items: Any) -> list:
    """Fit a list into the contract bounds without silently losing that it was cut.

    Overlong items are shortened with an explicit marker; an overflowing list
    keeps its first 127 items and states how many were omitted. Nothing is
    dropped without a visible note.
    """
    out = []
    for item in items:
        text = str(item)
        if len(text) > _ITEM_MAX_CHARS:
            text = text[: _ITEM_MAX_CHARS - len(_TRUNCATION_MARK)] + _TRUNCATION_MARK
        out.append(text)
    if len(out) > _LIST_MAX_ITEMS:
        omitted = len(out) - (_LIST_MAX_ITEMS - 1)
        out = out[: _LIST_MAX_ITEMS - 1] + ["%d further items omitted to fit the proposal contract" % omitted]
    return out


def _stage_record(record: Any, proposal: Any) -> Dict[str, Any]:
    """Project one compiler stage record into the durable contract shape.

    Every per-stage field carries what *that* stage produced. Earlier code
    copied proposal-wide questions and the final acceptance criteria into
    every record, credited disabled stages with them, and wrote constant
    empty assumptions/constraints, so the ledger could not show which stage
    introduced which criterion. ``confidence`` is not a calibrated model
    probability; the contract requires a number, so it encodes execution
    (1.0 executed, 0.0 not executed) and ``limitations`` says so.
    """
    provenance = {"stage": record.stage.value, "version": record.version,
                  "inputDigest": record.input_digest, "outputDigest": record.output_digest,
                  "provider": record.provider_id, "model": record.model,
                  "endpointClass": record.endpoint_class,
                  "executionEnabled": record.execution_enabled}
    executed = bool(record.execution_enabled)
    summary = str(getattr(record, "summary", "") or "")
    rationale = proposal.rationale or "Bounded prompt-intelligence stage."
    if executed and summary:
        rationale = (rationale + " Stage outcome: " + summary)[:_STAGE_RATIONALE_MAX]
    limitations = ["Advisory compilation only; no execution or verification authority.",
                   "confidence encodes stage execution (1.0 executed, 0.0 not executed); "
                   "it is not a calibrated model confidence."]
    if not executed:
        limitations.append("Stage did not execute; it contributed no assumptions, questions, or criteria.")
    if getattr(record, "result_digest", ""):
        # IC-10: commit to the exact structured stage result, independent of
        # the rendered prompt (same rendering, different critique => new digest).
        provenance["stageResultDigest"] = record.result_digest
    if getattr(record, "evidence_digest", ""):
        # FORGE/SIGMA: commit the provenance digest to the pinned repository
        # snapshot. Added only when present so OMNI/META digests are unchanged.
        provenance["repositorySnapshotDigest"] = record.evidence_digest
    return {
        "stage": record.stage.value, "version": record.version,
        "proposedPromptDigest": record.output_digest,
        "rationale": rationale,
        "assumptions": _bounded_list(getattr(record, "assumptions", ()) or ()),
        "unresolvedQuestions": _bounded_list(getattr(record, "ambiguities", ()) or ()),
        "constraintsAdded": _bounded_list(getattr(record, "constraints_added", ()) or ()),
        "acceptanceCriteriaAdded": _bounded_list(getattr(record, "acceptance_criteria_added", ()) or ()),
        "confidence": 1.0 if executed else 0.0,
        "limitations": limitations,
        "provenanceDigest": digest(provenance),
        "provider": record.provider_id or None, "model": record.model or None,
        "endpointClass": record.endpoint_class or None,
        "executionEnabled": executed,
        "inputDigest": record.input_digest,
        "stageStatus": str(getattr(record, "status", "") or ("admitted" if executed else "not_run")),
        "blockingQuestions": _bounded_list(getattr(record, "blocking_questions", ()) or ()),
        **({"stageResultDigest": record.result_digest} if getattr(record, "result_digest", "") else {}),
    }


def compile_prompt_proposal(service: Any, compiler: PromptCompiler,
                            intent: Dict[str, Any], metadata: Dict[str, Any]) -> Dict[str, Any]:
    _require_human(metadata)
    proposal_id = str(intent.get("proposalId") or ("pp-" + _suffix(metadata["idempotencyKey"])))
    stream = PromptProposalAggregate.stream_id(proposal_id)
    if service.store.find_idempotent(metadata["idempotencyKey"]) is not None:
        return {"status": "idempotent", **service.store.require_state(stream)}
    if service.store.aggregate_version(stream) != 0:
        raise AuthorityViolation("PROMPT_PROPOSAL_ALREADY_EXISTS")
    original = str(intent.get("originalPrompt", "")).strip()
    target_root = str(intent.get("targetRoot", "")).strip()
    if not original or not target_root:
        raise AuthorityViolation("PROMPT_PROPOSAL_PROMPT_OR_TARGET_MISSING")
    request = PromptCompileRequest(
        original_prompt=original,
        target_root=target_root,
        requested_engine=str(intent.get("promptIntelligence", "AUTO")),
        mode=str(intent.get("mode", "normal")),
        requested_capabilities=tuple(intent.get("requestedCapabilities") or ()),
        execution_provider=str(intent.get("provider", "")),
        execution_model=str(intent.get("model", "")),
        requested_context_budget=int(intent.get("requestedContextBudget", 32_000)),
        reasoning_effort=str(intent.get("reasoningEffort", "") or ""),
        remote_compilation_authorized=bool(intent.get("remoteCompilationAuthorized", False)),
    )
    compiled = compiler.compile(request)
    snapshot = PromptProposalAggregate.create({
        "proposalId": proposal_id,
        "originalPrompt": compiled.original_prompt,
        "proposedPrompt": compiled.proposed_prompt,
        "mode": request.mode,
        "stageChain": [stage.value for stage in compiled.stage_chain],
        "stageRecords": [_stage_record(record, compiled) for record in compiled.stage_records],
        "targetRoot": target_root,
        "provider": request.execution_provider or None,
        "model": request.execution_model or None,
        "reasoningEffort": request.reasoning_effort,
        "requestedContextBudget": request.requested_context_budget,
        "effectiveContextBudget": request.requested_context_budget,
        "capabilityRequests": [{"capability": cap, "resource": target_root,
                                "rationale": "Operator requested; stages cannot widen it."}
                               for cap in request.requested_capabilities],
        "verificationContract": {
            "acceptanceCriteria": _bounded_list(compiled.verification_contract.acceptance_criteria)
        },
        "compilationStatus": compiled.status,
        "rationale": compiled.rationale,
        "unresolvedQuestions": _bounded_list(compiled.unresolved_questions),
        "blockingQuestions": _bounded_list(getattr(compiled, "blocking_questions", ()) or ()),
        "deliverables": list(getattr(compiled, "deliverables", ()) or ()),
        "artifact": getattr(compiled, "artifact", None),
    })
    require("PromptProposalSnapshot", snapshot)
    event = commands.envelope(
        event_id=metadata["commandId"] + "-proposal",
        stream_id=stream,
        event_type="PromptProposalCreated",
        payload={"eventType": "PromptProposalCreated", "proposal": snapshot},
        metadata=metadata,
        occurred_at=metadata["issuedAt"],
    )
    service._commit(
        [AppendRequest(stream, PromptProposalAggregate.KIND, 0, event, snapshot)], metadata
    )
    return {
        "status": compiled.status,
        **snapshot,
    }


def revise_prompt_proposal(service: Any, intent: Dict[str, Any],
                           metadata: Dict[str, Any]) -> Dict[str, Any]:
    _require_human(metadata)
    proposal_id = str(intent.get("proposalId", ""))
    stream = PromptProposalAggregate.stream_id(proposal_id)
    if service.store.find_idempotent(metadata["idempotencyKey"]) is not None:
        return {"status": "idempotent", **service.store.require_state(stream)}
    current = service.store.require_state(stream)
    revision = {
        "proposedPrompt": str(intent.get("proposedPrompt", "")).strip(),
        "stageChain": list(current["stageChain"]),
        "stageRecords": list(current["stageRecords"]),
        "provider": current.get("provider"),
        "model": current.get("model"),
        "reasoningEffort": current.get("reasoningEffort", ""),
        "requestedContextBudget": current["requestedContextBudget"],
        "effectiveContextBudget": current["effectiveContextBudget"],
        "capabilityRequests": list(current["capabilityRequests"]),
        "verificationContract": dict(current["verificationContract"]),
    }
    state = PromptProposalAggregate.revise(current, revision)
    require("PromptProposalSnapshot", state)
    event = commands.envelope(
        event_id=metadata["commandId"] + "-proposal",
        stream_id=stream,
        event_type="PromptProposalRevised",
        payload={"eventType": "PromptProposalRevised", "revision": revision},
        metadata=metadata,
        occurred_at=metadata["issuedAt"],
    )
    service._commit([
        AppendRequest(stream, PromptProposalAggregate.KIND,
                      service.store.aggregate_version(stream), event, state)
    ], metadata)
    return {"status": "applied", **state}


def cancel_prompt_proposal(service: Any, intent: Dict[str, Any],
                           metadata: Dict[str, Any]) -> Dict[str, Any]:
    _require_human(metadata)
    proposal_id = str(intent.get("proposalId", ""))
    stream = PromptProposalAggregate.stream_id(proposal_id)
    if service.store.find_idempotent(metadata["idempotencyKey"]) is not None:
        return {"status": "idempotent", **service.store.require_state(stream)}
    current = service.store.require_state(stream)
    reason = str(intent.get("reason") or "Operator cancelled prompt proposal.")
    state = PromptProposalAggregate.cancel(current, reason)
    cancellation = {"proposalId": proposal_id, "reason": reason}
    event = commands.envelope(
        event_id=metadata["commandId"] + "-proposal",
        stream_id=stream,
        event_type="PromptProposalCancelled",
        payload={"eventType": "PromptProposalCancelled", "cancellation": cancellation},
        metadata=metadata,
        occurred_at=metadata["issuedAt"],
    )
    service._commit([
        AppendRequest(stream, PromptProposalAggregate.KIND,
                      service.store.aggregate_version(stream), event, state)
    ], metadata)
    return {"status": "applied", **state}


def authoritative_proposal_binding_for_execution(
    store: Any, approval_request_id: str, objective: str
) -> Dict[str, Any] | None:
    """Recover proposal identity only from authoritative HumanApproval state."""
    approval = store.require_state("human_approval-" + str(approval_request_id))
    scope = approval.get("scope") if isinstance(approval, dict) else None
    binding = scope.get("approvalBinding") if isinstance(scope, dict) else None
    if not isinstance(binding, dict) or not binding.get("proposalId"):
        return None
    keys = (
        "proposalId", "proposalRevision", "proposalSnapshotDigest",
        "originalHumanPromptDigest", "selectedPromptKind", "selectedPromptDigest",
    )
    if any(key not in binding for key in keys):
        raise AuthorityViolation("PROMPT_PROPOSAL_APPROVAL_BINDING_INCOMPLETE")
    if str(binding["selectedPromptDigest"]) != digest(str(objective)):
        raise AuthorityViolation("PROMPT_PROPOSAL_SELECTED_PROMPT_MISMATCH_AT_EXECUTION")
    proposal = store.require_state(PromptProposalAggregate.stream_id(str(binding["proposalId"])))
    if proposal.get("state") != "active":
        raise AuthorityViolation("PROMPT_PROPOSAL_NOT_ACTIVE_AT_EXECUTION")
    if binding["selectedPromptKind"] == "upgrade" and proposal.get("compilationStatus") != "ready_for_approval":
        # Defence in depth for IC-04: the approval-time gate is authoritative,
        # but an approval recorded before that gate existed, or by another
        # path, must not dispatch an ineligible enhancement.
        raise AuthorityViolation("PROMPT_PROPOSAL_NOT_ELIGIBLE_FOR_UPGRADE_AT_EXECUTION")
    if int(binding["proposalRevision"]) != int(proposal.get("revision", -1)):
        raise AuthorityViolation("PROMPT_PROPOSAL_REVISION_MISMATCH_AT_EXECUTION")
    if str(binding["originalHumanPromptDigest"]) != str(proposal.get("originalPromptDigest")):
        raise AuthorityViolation("PROMPT_PROPOSAL_ORIGINAL_DIGEST_MISMATCH_AT_EXECUTION")
    if str(binding["proposalSnapshotDigest"]) != digest(proposal):
        raise AuthorityViolation("PROMPT_PROPOSAL_SNAPSHOT_MISMATCH_AT_EXECUTION")
    return {key: binding[key] for key in keys}


def request_prompt_proposal_approval(service: Any, intent: Dict[str, Any],
                                     metadata: Dict[str, Any]) -> Dict[str, Any]:
    _require_human(metadata)
    proposal_id = str(intent.get("proposalId", ""))
    proposal = service.store.require_state(PromptProposalAggregate.stream_id(proposal_id))
    if proposal.get("state") != "active":
        raise AuthorityViolation("PROMPT_PROPOSAL_NOT_ACTIVE")
    offered_revision = int(intent.get("proposalRevision", -1))
    if offered_revision != int(proposal["revision"]):
        raise AuthorityViolation("PROMPT_PROPOSAL_REVISION_MISMATCH")
    selection = str(intent.get("selection", "")).lower()
    if selection == "upgrade":
        # IC-04: server-side eligibility, before the approval builder runs.
        # UI buttons are convenience; this is the authority. Only a
        # ready_for_approval compilation can be approved as an enhancement.
        # Original/edited selections remain explicit operator choices that
        # are never "enhanced-ready" and still pass ordinary runtime policy.
        status = proposal.get("compilationStatus")
        if status != "ready_for_approval":
            raise AuthorityViolation(
                "PROMPT_PROPOSAL_NOT_ELIGIBLE_FOR_UPGRADE: compilation status %s" % (status or "unknown")
            )
        artifact = proposal.get("artifact")
        if isinstance(artifact, dict) and artifact.get("status") != "valid":
            raise AuthorityViolation("PROMPT_PROPOSAL_NOT_ELIGIBLE_FOR_UPGRADE: artifact %s" % artifact.get("status"))
        if proposal.get("blockingQuestions"):
            raise AuthorityViolation("PROMPT_PROPOSAL_NOT_ELIGIBLE_FOR_UPGRADE: open blocking questions")
        selected = str(proposal["proposedPrompt"])
    elif selection == "original":
        selected = str(proposal["originalPrompt"])
    elif selection == "edited":
        selected = str(intent.get("editedPrompt", "")).strip()
        if not selected:
            raise AuthorityViolation("PROMPT_PROPOSAL_EDITED_PROMPT_MISSING")
    else:
        raise AuthorityViolation("PROMPT_PROPOSAL_SELECTION_INVALID")
    selected_digest = digest(selected)
    approval_intent = {
        "objective": selected,
        "targetRoot": proposal["targetRoot"],
        "provider": proposal.get("provider") or "",
        "model": proposal.get("model") or "",
        "reasoningEffort": str(proposal.get("reasoningEffort") or ""),
        "responseMode": str(intent.get("responseMode", "SPOCK")),
        "promptEnhancement": "OFF",
        "requestedContextBudget": int(proposal.get("requestedContextBudget", 32_000)),
        "humanVerificationRequired": bool(intent.get("humanVerificationRequired", True)),
        "executable": str(intent.get("executable", "") or ""),
    }
    for key in (
        "requestId", "missionId", "taskId", "driverRunId",
        "skillPackRoot", "skillNames", "managedSkillNames",
        "autoSelectSkills", "skillLimit", "authorityProfile", "cohortSpec",
    ):
        value = intent.get(key)
        if value is not None:
            approval_intent[key] = value
    proposal_binding = {
        "proposalId": proposal_id,
        "proposalRevision": int(proposal["revision"]),
        "proposalSnapshotDigest": digest(proposal),
        "originalHumanPromptDigest": proposal["originalPromptDigest"],
        "selectedPromptKind": selection,
        "selectedPromptDigest": selected_digest,
    }
    approval_intent.update(proposal_binding)
    result = request_model_prompt_approval(service, approval_intent, metadata)
    return {
        **result,
        **proposal_binding,
    }


def pi_attempt_status(store: Any, proposal_id: str,
                      active_attempts: set[str] | None = None) -> Dict[str, Any]:
    """Read-only reconciliation of an exact PI attempt. Never invokes compiler."""
    import re
    if not re.fullmatch(r"pp-[A-Za-z0-9-]{8,96}", proposal_id):
        raise ValueError("PI_PROPOSAL_ID_INVALID")
    state = store.load_state(PromptProposalAggregate.stream_id(proposal_id))
    if state is not None:
        # The persisted proposal is authoritative, even when the admission
        # completion receipt was interrupted after the EventStore commit.
        return {"proposalId": proposal_id, "status": "completed",
                "proposal": {"status": state["compilationStatus"], **state},
                "safeToAutoRetry": False}
    admission = store.find_idempotent("pi-admission:" + proposal_id)
    if admission is None:
        return {"proposalId": proposal_id, "status": "not_found",
                "safeToAutoRetry": False,
                "detail": "No durable admission found. Delivery before admission is unknown; do not automatically resend."}
    recorded = store.idempotent_result("pi-admission:" + proposal_id) or {}
    if recorded.get("status") == "failed":
        return {"proposalId": proposal_id, "status": "failed",
                "safeToAutoRetry": False,
                "detail": "PI attempt failed after admission; external usage may have occurred."}
    if active_attempts is not None and proposal_id in active_attempts:
        return {"proposalId": proposal_id, "status": "in_progress",
                "safeToAutoRetry": False}
    return {"proposalId": proposal_id, "status": "indeterminate",
            "safeToAutoRetry": False,
            "detail": "Attempt was durably admitted but no result exists and no live execution is known. Manual reconciliation required."}


def durable_pi_compile(service: Any, compiler: PromptCompiler,
                       intent: Dict[str, Any], metadata: Dict[str, Any],
                       *, active_attempts: set[str] | None = None) -> Dict[str, Any]:
    """One PI dispatch maximum for a durable attempt identity, across restarts.

    The separate pre-dispatch claim is essential: PromptProposalCreated is
    recorded only AFTER provider completion. The normal proposal EventStore
    transaction retains its existing independent idempotency key.
    """
    import re
    _require_human(metadata)
    proposal_id = str(intent.get("proposalId") or ("pp-" + _suffix(metadata["idempotencyKey"])))
    if not re.fullmatch(r"pp-[A-Za-z0-9-]{8,96}", proposal_id):
        raise AuthorityViolation("PI_PROPOSAL_ID_INVALID")
    fingerprint = commands.fingerprint("pi_attempt", intent)
    key = "pi-admission:" + proposal_id
    claim = service.store.claim_command(key, fingerprint, metadata["commandId"])
    if claim.get("replayed"):
        status = pi_attempt_status(service.store, proposal_id, active_attempts)
        if status["status"] == "completed":
            return {**status["proposal"], "status": "idempotent"}
        if status["status"] in ("in_progress", "indeterminate", "failed"):
            return {"status": "in_progress", "proposalId": proposal_id,
                    "reconciliationStatus": status["status"],
                    "safeToAutoRetry": False}
        raise AuthorityViolation("PI_ADMISSION_WITHOUT_RESULT")
    if active_attempts is not None:
        active_attempts.add(proposal_id)
    try:
        result = compile_prompt_proposal(
            service, compiler, {**intent, "proposalId": proposal_id}, metadata
        )
        service.store.complete_claimed_command(
            key, fingerprint, {"status": "completed", "proposalId": proposal_id}
        )
        return result
    except Exception:
        # An exception may occur before or after external dispatch. Keep it
        # admitted and non-retriable. A later read reports indeterminate,
        # unless a committed proposal takes precedence.
        raise
    finally:
        if active_attempts is not None:
            active_attempts.discard(proposal_id)
