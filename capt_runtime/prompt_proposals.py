"""Durable PromptProposal planning and exact HumanApproval selection."""
from __future__ import annotations

import json
from typing import Any, Dict, Optional

from . import commands
from .aggregates.prompt_proposal import PromptProposalAggregate
from .contracts import digest, require
from .errors import AuthorityViolation
from .resource_governor import BudgetCeilingExceeded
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


def require_canonical_target_root(target_root: str) -> None:
    """Software-development proposals scan the target root in FORGE/SIGMA.

    Root enforcement is unchanged (no alias, symlink or traversal is resolved
    on the operator's behalf). This only moves the same check in front of any
    compiler call and gives it a typed, operator-facing code, instead of an
    internal ValueError after the intent passes have already run.
    """
    from .prompt_compiler.repository_intelligence import _validate_root
    from pathlib import Path
    try:
        _validate_root(Path(target_root))
    except ValueError as exc:
        hint = ""
        try:
            raw = Path(target_root).expanduser()
            if raw.is_absolute() and raw.exists():
                resolved = str(raw.resolve(strict=True))
                if resolved != str(raw):
                    hint = "; the canonical path is %s" % resolved
        except OSError:
            pass
        raise AuthorityViolation("PROMPT_PROPOSAL_TARGET_ROOT_NOT_CANONICAL: %s%s" % (exc, hint)) from None


def bind_target_identity(target_root: str) -> Dict[str, Any]:
    """Exact canonical target, bound before the first compiler call (any mode).

    The identity is the canonical path plus the directory's (device, inode),
    so a different directory later placed at the same path (a retarget) is not
    the bound target. Content edits inside the same directory are not a
    retarget. Unavailable or non-canonical roots are refused; nothing falls
    back to another root.
    """
    import os
    from pathlib import Path
    require_canonical_target_root(target_root)
    if str(Path(target_root)) != target_root:
        raise AuthorityViolation("PROMPT_PROPOSAL_TARGET_ROOT_NOT_CANONICAL: not in canonical form")
    try:
        st = os.stat(target_root, follow_symlinks=False)
    except OSError as exc:
        raise AuthorityViolation("PROMPT_PROPOSAL_TARGET_UNAVAILABLE: %s" % exc.__class__.__name__) from None
    return {"canonicalPath": target_root, "device": int(st.st_dev), "inode": int(st.st_ino)}


def require_bound_target(proposal: Dict[str, Any], where: str) -> Dict[str, Any]:
    """Revalidate the bound repository identity; a genuine retarget has no authority."""
    bound = proposal.get("targetIdentity")
    if not isinstance(bound, dict):
        raise AuthorityViolation("PROMPT_PROPOSAL_TARGET_IDENTITY_MISSING_AT_%s" % where)
    try:
        current = bind_target_identity(str(proposal.get("targetRoot") or ""))
    except AuthorityViolation as exc:
        raise AuthorityViolation("PROMPT_PROPOSAL_TARGET_UNAVAILABLE_AT_%s: %s" % (where, exc)) from None
    if current != bound:
        raise AuthorityViolation("PROMPT_PROPOSAL_TARGET_CHANGED_AT_%s" % where)
    return bound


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
    # Bound before any compiler call, in every mode (normal proposals too).
    target_identity = bind_target_identity(target_root)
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
        pass_action="start",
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
        "targetIdentity": target_identity,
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
        **({"compilerSession": compiled.session} if getattr(compiled, "session", None) is not None else {}),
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
    session = current.get("compilerSession")
    if isinstance(session, dict) and revision["proposedPrompt"]:
        # QUAD Dogfood R2: on a governed (capt.passes/1) proposal an operator edit
        # is the operator's own wording. It is recorded with provenance in the
        # session, in the same committed step as the new prompt, so a later
        # resume, answer or engineering step carries it instead of overwriting it.
        from .prompt_compiler.passes import edit_retention, record_operator_edit
        updated = record_operator_edit(
            session, revision["proposedPrompt"], actor_id=str(metadata["actor"]["actorId"]),
            command_id=metadata["commandId"], edited_at=metadata["issuedAt"],
            revision=int(current["revision"]) + 1)
        edit = updated["operatorEdits"][-1]
        # QUAD 0016: an edit that deletes user data without an operator binding
        # holds readiness (blocked) until it is bound or edited away.
        updated, status = edit_retention(updated, str(current.get("compilationStatus") or ""))
        blocking = [b for b in current.get("blockingQuestions") or [] if "(operator edit " not in b]
        blocking += [b for b in updated["blockers"] if "(operator edit " in b]
        state = _advance(service, stream, current, {"proposedPrompt": revision["proposedPrompt"],
                                                    "compilerSession": updated, "compilationStatus": status,
                                                    "blockingQuestions": _bounded_list(blocking)},
                         {"kind": "operator_edit_recorded", "editId": edit["editId"],
                          "textDigest": edit["textDigest"]}, metadata, "advance")
        return {"status": "applied", **state}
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


# -- capt.passes/1: answers, resume, explicit software toggle -----------------

def _request_from_proposal(proposal: Dict[str, Any], *, action: str, session: Dict[str, Any],
                           remote_authorized: bool) -> PromptCompileRequest:
    return PromptCompileRequest(
        original_prompt=proposal["originalPrompt"], target_root=proposal["targetRoot"],
        requested_engine="AUTO", mode=proposal["mode"],
        requested_capabilities=tuple(c["capability"] for c in proposal.get("capabilityRequests", [])),
        execution_provider=proposal.get("provider") or "", execution_model=proposal.get("model") or "",
        requested_context_budget=int(proposal.get("requestedContextBudget", 32_000)),
        reasoning_effort=str(proposal.get("reasoningEffort") or ""),
        remote_compilation_authorized=remote_authorized, pass_action=action, session=session,
    )


def _load_session_proposal(service: Any, intent: Dict[str, Any]) -> tuple:
    proposal_id = str(intent.get("proposalId", ""))
    stream = PromptProposalAggregate.stream_id(proposal_id)
    proposal = service.store.require_state(stream)
    if proposal.get("state") != "active":
        raise AuthorityViolation("PROMPT_PROPOSAL_NOT_ACTIVE")
    if int(intent.get("proposalRevision", -1)) != int(proposal["revision"]):
        raise AuthorityViolation("PROMPT_PROPOSAL_REVISION_MISMATCH")
    session = proposal.get("compilerSession")
    if not isinstance(session, dict):
        raise AuthorityViolation("PROMPT_PROPOSAL_HAS_NO_COMPILER_SESSION")
    return proposal_id, stream, proposal, session


def _advance(service: Any, stream: str, current: Dict[str, Any], changes: Dict[str, Any],
             transition: Dict[str, Any], metadata: Dict[str, Any], suffix: str) -> Dict[str, Any]:
    state = PromptProposalAggregate.advance(current, changes)
    require("PromptProposalSnapshot", state)
    event = commands.envelope(
        event_id=metadata["commandId"] + "-" + suffix,
        stream_id=stream,
        event_type="PromptProposalCompilationAdvanced",
        payload={"eventType": "PromptProposalCompilationAdvanced", "transition": transition, "proposal": state},
        metadata=metadata,
        occurred_at=metadata["issuedAt"],
    )
    sub = dict(metadata)
    if suffix != "advance":
        # Two commits inside one command (durable answers, then the compiled
        # step) need distinct idempotency receipts.
        sub["idempotencyKey"] = metadata["idempotencyKey"] + ":" + suffix
        sub["commandId"] = metadata["commandId"] + "-" + suffix
    service._commit([AppendRequest(stream, PromptProposalAggregate.KIND,
                                   service.store.aggregate_version(stream), event, state)], sub)
    return state


def _compiled_changes(compiled: Any, prior_session: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    session = compiled.session
    if session is not None and prior_session and prior_session.get("failedAttempts"):
        # Failed-attempt evidence is runtime-owned; the compiler never drops it.
        session = {**session, "failedAttempts": list(prior_session["failedAttempts"])}
    return {
        "proposedPrompt": compiled.proposed_prompt,
        "stageChain": [stage.value for stage in compiled.stage_chain],
        "stageRecords": [_stage_record(record, compiled) for record in compiled.stage_records],
        "verificationContract": {"acceptanceCriteria": _bounded_list(compiled.verification_contract.acceptance_criteria)},
        "compilationStatus": compiled.status,
        "unresolvedQuestions": _bounded_list(compiled.unresolved_questions),
        "blockingQuestions": _bounded_list(compiled.blocking_questions),
        "deliverables": list(compiled.deliverables),
        "artifact": compiled.artifact,
        "compilerSession": session,
    }


def _checkpoint(proposal: Dict[str, Any], session: Dict[str, Any]) -> Dict[str, Any]:
    """The last durably committed state a failed or interrupted step leaves in place."""
    from .prompt_compiler.passes import session_digest
    lineage = session.get("lineage") or []
    last = lineage[-1] if lineage else {}
    return {
        "proposalRevision": int(proposal["revision"]),
        "phase": session.get("phase"),
        "answers": len(session.get("answers") or []),
        "lineageEntries": len(lineage),
        "lastLineage": ({"stage": last.get("stage"), "passNo": last.get("passNo"), "step": last.get("step")}
                        if last else None),
        "sessionDigest": session_digest(session),
    }


def _failure_error(record: Dict[str, Any]) -> AuthorityViolation:
    return AuthorityViolation("PROMPT_COMPILER_UNAVAILABLE_FOR_STEP: %s; accounting=%s; attempt=%s"
                              % (record["code"], record["accounting"], record["attemptId"]))


def _record_step_failure(service: Any, stream: str, proposal: Dict[str, Any], session: Dict[str, Any],
                         key: str, fingerprint: str, proposal_id: str, action: str, metadata: Dict[str, Any],
                         raw: Optional[Dict[str, Any]], acknowledged: bool) -> Dict[str, Any]:
    """G03: persist sanitized evidence of a failed step, keeping prior answers and stage records."""
    from .prompt_compiler.attempts import MAX_FAILED_ATTEMPTS, sanitize_failure
    record = sanitize_failure(raw)
    record.update({
        "attemptId": key, "commandId": str(metadata["commandId"]), "action": action,
        "proposalRevision": int(proposal["revision"]), "recordedAt": metadata["issuedAt"],
        "acknowledgedIndeterminateRetry": bool(acknowledged),
        "checkpoint": _checkpoint(proposal, session),
    })
    updated = json.loads(json.dumps(session))
    attempts = updated.setdefault("failedAttempts", [])
    if len(attempts) < MAX_FAILED_ATTEMPTS:
        attempts.append(record)
    else:
        record["code"], record["accounting"] = "FAILED_ATTEMPT_LOG_FULL", "unknown"
    _advance(service, stream, proposal, {"compilerSession": updated},
             {"kind": "compiler_step_failed", "attemptId": key, "action": action, "code": record["code"],
              "accounting": record["accounting"]}, metadata, "failure")
    service.store.complete_claimed_command(key, fingerprint, {"status": "failed", "proposalId": proposal_id,
                                                              "failure": record})
    return record


def _raise_recorded_failure(service: Any, stream: str, metadata: Dict[str, Any]) -> None:
    """Replay of a command whose step already failed: report the recorded
    evidence by its original identity; never dispatch again."""
    if service.store.find_idempotent(metadata["idempotencyKey"] + ":failure") is None:
        return
    latest = service.store.require_state(stream)
    recorded = [f for f in (latest.get("compilerSession") or {}).get("failedAttempts") or []
                if f.get("commandId") == str(metadata["commandId"])]
    if recorded:
        raise _failure_error(recorded[-1])
    raise AuthorityViolation("PROMPT_COMPILER_UNAVAILABLE_FOR_STEP: replayed failed command")


def _dispatch_step(service: Any, compiler: Any, proposal_id: str, stream: str, proposal: Dict[str, Any],
                   session: Dict[str, Any], action: str, intent: Dict[str, Any], metadata: Dict[str, Any],
                   transition: Dict[str, Any]) -> Dict[str, Any]:
    """At most one compiler dispatch per proposal revision, across restarts."""
    _raise_recorded_failure(service, stream, metadata)
    if service.store.find_idempotent(metadata["idempotencyKey"]) is not None:
        # Replay of a command whose step already committed.
        return {**service.store.require_state(stream), "status": "idempotent"}
    acknowledged = bool(intent.get("acknowledgeIndeterminate"))
    failures = session.get("failedAttempts") or []
    if failures and failures[-1].get("accounting") == "unknown" and not acknowledged:
        last = failures[-1]
        raise AuthorityViolation(
            "PROMPT_COMPILER_PRIOR_OUTCOME_UNKNOWN: attempt %s may have incurred usage; resume only with "
            "acknowledgeIndeterminate=true" % last.get("attemptId"))
    key = "pi-advance:%s:%d" % (proposal_id, int(proposal["revision"]))
    if acknowledged:
        # Operator-acknowledged retry after an interrupted dispatch: a new
        # attempt identity, recorded in the transition (usage may double).
        key += ":retry:" + str(metadata["commandId"])
        transition = {**transition, "acknowledgedIndeterminateRetry": True}
    fingerprint = commands.fingerprint("pi_advance", {"proposalId": proposal_id, "revision": proposal["revision"],
                                                      "action": action})
    claim = service.store.claim_command(key, fingerprint, metadata["commandId"])
    if claim.get("replayed"):
        latest = service.store.require_state(stream)
        if int(latest["revision"]) > int(proposal["revision"]):
            return {**latest, "status": "idempotent"}
        return {"status": "in_progress", "proposalId": proposal_id, "reconciliationStatus": "indeterminate",
                "safeToAutoRetry": False, "attemptId": key, "checkpoint": _checkpoint(proposal, session),
                "detail": "A compiler step for this revision was admitted and has no result. Retry only with "
                          "acknowledgeIndeterminate=true; usage may already have occurred."}
    request = _request_from_proposal(proposal, action=action, session=session,
                                     remote_authorized=bool(intent.get("remoteCompilationAuthorized", False)))
    try:
        compiled = compiler.compile(request)
    except (AuthorityViolation, BudgetCeilingExceeded, OSError, TimeoutError, ValueError) as exc:
        # Classified failures only. Anything else is treated like a process
        # death: the claim stays admitted and replay reports it indeterminate.
        raw = getattr(exc, "capt_failure", None)
        if raw is None:
            from .prompt_compiler.attempts import failure_code
            # Raised before the engine dispatched (authority, policy, ceiling).
            transport = getattr(exc, "capt_transport", "not_dispatched")
            raw = {"code": failure_code(exc), "transport": transport}
        record = _record_step_failure(service, stream, proposal, session, key, fingerprint, proposal_id, action,
                                      metadata, raw, acknowledged)
        if isinstance(exc, AuthorityViolation):
            raise
        raise _failure_error(record) from None
    if getattr(compiled, "session", None) is None:
        raw = dict(getattr(compiled, "failure", None) or {"code": "COMPILER_UNAVAILABLE",
                                                           "transport": "not_dispatched"})
        record = _record_step_failure(service, stream, proposal, session, key, fingerprint, proposal_id, action,
                                      metadata, raw, acknowledged)
        raise _failure_error(record)
    state = _advance(service, stream, proposal, _compiled_changes(compiled, session),
                     {**transition, "action": action, "attemptId": key,
                      "callsBefore": session["metering"]["providerCalls"],
                      "callsAfter": compiled.session["metering"]["providerCalls"]}, metadata, "advance")
    service.store.complete_claimed_command(key, fingerprint, {"status": "completed", "proposalId": proposal_id})
    return {**state, "status": state["compilationStatus"]}


def answer_prompt_proposal_questions(service: Any, compiler: Any, intent: Dict[str, Any],
                                     metadata: Dict[str, Any]) -> Dict[str, Any]:
    """Persist operator answers (durably, before any dispatch), then resume the same pass."""
    from .prompt_compiler.passes import record_answers
    _require_human(metadata)
    if service.store.find_idempotent(metadata["idempotencyKey"] + ":answers") is not None:
        stream = PromptProposalAggregate.stream_id(str(intent.get("proposalId", "")))
        _raise_recorded_failure(service, stream, metadata)
        return {"status": "idempotent", **service.store.require_state(stream)}
    proposal_id, stream, proposal, session = _load_session_proposal(service, intent)
    updated = record_answers(session, intent.get("answers") or [],
                             actor_id=str(metadata["actor"]["actorId"]), command_id=metadata["commandId"],
                             answered_at=metadata["issuedAt"])
    answered = [a["questionId"] for a in updated["answers"][len(session["answers"]):]]
    state = _advance(service, stream, proposal, {"compilerSession": updated},
                     {"kind": "answers_recorded", "questionIds": answered}, metadata, "answers")
    if intent.get("resume", True) is False:
        return {**state, "status": state["compilationStatus"]}
    return _dispatch_step(service, compiler, proposal_id, stream, state, updated, "resume", intent, metadata,
                          {"kind": "resumed_after_answers", "questionIds": answered})


def resume_prompt_proposal_compilation(service: Any, compiler: Any, intent: Dict[str, Any],
                                       metadata: Dict[str, Any]) -> Dict[str, Any]:
    """Continue a halted session (e.g. after a restart) without new answers."""
    from .prompt_compiler.passes import open_questions
    _require_human(metadata)
    proposal_id, stream, proposal, session = _load_session_proposal(service, intent)
    if open_questions(session):
        raise AuthorityViolation("PROMPT_PROPOSAL_AWAITING_OPERATOR_ANSWERS: %s"
                                 % ", ".join(q["id"] for q in open_questions(session)))
    phase = session.get("phase")
    if phase == "engineering":
        # The toggle was recorded but its FORGE/SIGMA dispatch never committed
        # (e.g. the process died). Re-run the engineering phase from its start;
        # the per-revision claim still requires acknowledgeIndeterminate.
        return _dispatch_step(service, compiler, proposal_id, stream, proposal, session, "engineer", intent,
                              metadata, {"kind": "engineering_resumed"})
    if phase != "intent":
        raise AuthorityViolation("PROMPT_PROPOSAL_NOTHING_TO_RESUME: %s" % phase)
    return _dispatch_step(service, compiler, proposal_id, stream, proposal, session, "resume", intent, metadata,
                          {"kind": "resumed"})


def enable_prompt_proposal_software_development(service: Any, compiler: Any, intent: Dict[str, Any],
                                                metadata: Dict[str, Any]) -> Dict[str, Any]:
    """Explicit operator toggle, only after intent pass 3; then FORGE and SIGMA run their passes."""
    from .prompt_compiler.passes import enable_software
    _require_human(metadata)
    if service.store.find_idempotent(metadata["idempotencyKey"] + ":toggle") is not None:
        stream = PromptProposalAggregate.stream_id(str(intent.get("proposalId", "")))
        return {"status": "idempotent", **service.store.require_state(stream)}
    proposal_id, stream, proposal, session = _load_session_proposal(service, intent)
    # Authority boundary: the persisted proposal mode decides, independently of
    # the session flag, so neither can be used alone to pivot a normal proposal.
    if proposal.get("mode") != "software-development":
        raise AuthorityViolation("PROMPT_PROPOSAL_SOFTWARE_TOGGLE_NOT_SOFTWARE_MODE")
    # Checked before the toggle is recorded, so a non-canonical root can never
    # leave the proposal stuck in an engineering phase that cannot start.
    require_canonical_target_root(str(proposal.get("targetRoot") or ""))
    updated = enable_software(session, actor_id=str(metadata["actor"]["actorId"]),
                              command_id=metadata["commandId"], at=metadata["issuedAt"])
    state = _advance(service, stream, proposal, {"compilerSession": updated,
                                                 "compilationStatus": "draft_generated"},
                     {"kind": "software_development_enabled"}, metadata, "toggle")
    return _dispatch_step(service, compiler, proposal_id, stream, state, updated, "engineer", intent, metadata,
                          {"kind": "engineering_passes"})


def _sdr_binding_check(proposal: Dict[str, Any], binding: Dict[str, Any], objective: str) -> None:
    """Fail closed unless the executor receives exactly the approved SDR."""
    from .prompt_compiler.passes import sdr_handoff_block
    from .prompt_compiler.sdr import normalize_sdr
    import json as _json
    artifact = proposal.get("artifact")
    document = artifact.get("document") if isinstance(artifact, dict) else None
    if document is None:
        if binding.get("sdrDigest"):
            raise AuthorityViolation("PROMPT_PROPOSAL_SDR_DIGEST_WITHOUT_SDR_AT_EXECUTION")
        return
    canonical = digest(_json.loads(_json.dumps(normalize_sdr(document)[0], sort_keys=True)))
    if canonical != artifact.get("documentDigest"):
        raise AuthorityViolation("PROMPT_PROPOSAL_SDR_NOT_CANONICAL_AT_EXECUTION")
    if str(binding.get("sdrDigest") or "") != canonical:
        raise AuthorityViolation("PROMPT_PROPOSAL_SDR_DIGEST_MISMATCH_AT_EXECUTION")
    if binding.get("selectedPromptKind") in ("upgrade", "edited") and sdr_handoff_block(artifact) not in objective:
        raise AuthorityViolation("PROMPT_PROPOSAL_SDR_HANDOFF_OMITTED_AT_EXECUTION")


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
    bound = require_bound_target(proposal, "EXECUTION")
    if binding.get("targetIdentityDigest") != digest(bound):
        raise AuthorityViolation("PROMPT_PROPOSAL_TARGET_BINDING_MISMATCH_AT_EXECUTION")
    _sdr_binding_check(proposal, binding, str(objective))
    out = {key: binding[key] for key in keys}
    if "sdrDigest" in binding:
        out["sdrDigest"] = binding["sdrDigest"]
    # Carried so the execution-time binding rebuild reproduces the approved
    # binding byte-for-byte (any omission is an approval-binding mismatch).
    out["targetIdentityDigest"] = binding["targetIdentityDigest"]
    return out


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
        session = proposal.get("compilerSession")
        if isinstance(session, dict):
            from .prompt_compiler.passes import PASSES_PER_PHASE
            done = [session["intent"]["passesCompleted"]]
            if session["software"]["enabled"]:
                done += [session["forge"]["passesCompleted"], session["sigma"]["passesCompleted"]]
            if any(n != PASSES_PER_PHASE for n in done) or session.get("defects"):
                raise AuthorityViolation("PROMPT_PROPOSAL_NOT_ELIGIBLE_FOR_UPGRADE: passes incomplete %s" % done)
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
        "targetIdentityDigest": digest(require_bound_target(proposal, "APPROVAL")),
    }
    artifact = proposal.get("artifact")
    if isinstance(artifact, dict) and artifact.get("document") is not None:
        # The approval pins the canonical SDR digest; execution re-derives it
        # and refuses any handoff that omits or substitutes the SDR.
        proposal_binding["sdrDigest"] = str(artifact.get("documentDigest") or "")
        if selection in ("upgrade", "edited"):
            # An operator revision (revise_prompt_proposal) or edit may not
            # drop the SDR the executor must receive.
            from .prompt_compiler.passes import sdr_handoff_block
            if sdr_handoff_block(artifact) not in selected:
                raise AuthorityViolation("PROMPT_PROPOSAL_%s_PROMPT_OMITS_SDR_HANDOFF" % selection.upper())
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


def proposal_feature_map(store: Any, proposal_id: str) -> Dict[str, Any]:
    """Read-only, advisory capt.featuremap/1 projection of a governed proposal.

    No event, no model call, no state change. The repository is observed with
    the same bounded, secret-excluding, root-enforcing scanner FORGE uses; only
    paths and sha256 digests appear in the map, never file contents.
    """
    import re
    from .prompt_compiler.feature_map import build_proposal_feature_map, render_feature_map_markdown
    from .prompt_compiler.repository_intelligence import take_repository_snapshot
    if not re.fullmatch(r"pp-[A-Za-z0-9-]{8,96}", proposal_id):
        raise ValueError("PROMPT_PROPOSAL_ID_INVALID")
    proposal = store.load_state(PromptProposalAggregate.stream_id(proposal_id))
    if proposal is None:
        raise ValueError("PROMPT_PROPOSAL_NOT_FOUND")
    snapshot, error = None, ""
    if proposal.get("mode") == "software-development":
        try:
            snapshot = take_repository_snapshot(str(proposal.get("targetRoot") or ""))
        except ValueError as exc:
            error = "TARGET_ROOT_NOT_CANONICAL: %s" % exc
    fmap = build_proposal_feature_map(proposal, snapshot=snapshot, snapshot_error=error)
    return {"featureMap": fmap, "markdown": render_feature_map_markdown(fmap)}
