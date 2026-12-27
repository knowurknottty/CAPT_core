"""CAPT Desktop Runtime M1 — thin operator command relay (authoritative side).

This module lives on the AUTHORITATIVE runtime side (same process as the
read-only query service). It performs transport concerns only and delegates
planning, authority, aggregate mutation, idempotency, and lifecycle to CAPT
runtime modules/services.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed

import hashlib
import json
import secrets
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, Optional

from capt_runtime.cohort_contract import MAX_COHORTS, normalize_cohort_spec
from capt_runtime import commands
from capt_runtime.approved_capability_authority import issue_approved_capability_authority
from capt_runtime.errors import AuthorityViolation, CaptRuntimeError, IdempotencyConflict
from capt_runtime.approval_dispatch import register_expected_prompt_digest
from capt_runtime.diagnostic_receipts import (
    safe_cohort_receipt, council_submission_digest, safe_model_authority_reason,
    safe_model_validation_code,
)
from capt_runtime.prompt_approval import request_model_prompt_approval
from capt_runtime.cohort_contract import MAX_COHORTS, normalize_cohort_spec
from capt_runtime.prompt_compiler import PromptCompiler
from capt_runtime.prompt_proposals import (
    cancel_prompt_proposal,
    compile_prompt_proposal,
    request_prompt_proposal_approval,
    revise_prompt_proposal,
)
from capt_runtime.services import RuntimeService
from capt_runtime.store import EventStore
from capt_runtime.tool_broker import ToolBrokerError, ToolUnavailable
from capt_runtime.tools.registry import UnknownToolId
from desktop.operator_control import OperatorControlStale, OperatorControlStore

CONTRACT_SCHEMA_VERSION = "1.0.0"

_REQUIRED_ENVELOPE = (
    "commandId",
    "operatorId",
    "sessionId",
    "schemaVersion",
    "correlationId",
    "idempotencyKey",
    "timestamp",
    "op",
    "payload",
)

_VALID_OPS = (
    "create_mission",
    "prepare_media_approval",
    "submit_approved_media",
    "poll_media_job",
    "fetch_media_artifact",
    "request_standup_grant",
    "reserve_standup_turn",
    "finalize_standup_turn",
    "request_model_round_grant",
    "reserve_model_round_call",
    "finalize_model_round_call",
    "register_bot",
    "operator_chat_new",
    "operator_execution_config_set",
    "operator_prompt_submit",
    "operator_proposal_select",
    "compile_prompt_proposal",
    "revise_prompt_proposal",
    "cancel_prompt_proposal",
    "request_prompt_proposal_approval",
    "request_model_prompt_approval",
    "submit_approval_decision",
    "activate_approved_capability",
    "submit_provider_result_review",
    "mission_disposition",
    "cancel_task",
    "cancel_driver_run",
    "update_memory_trigger_policy",
    "run_fixed_openharness_inspection",
    "run_approved_council_inspection",
    "run_approved_hermes_inspection",
    "run_approved_council_inspection",
    "checkpoint_runtime",
    "shutdown",
    "resume_runtime",
    "run_tool",
    "install_managed_skill",
    "create_managed_skill",
)


def _now_rfc3339() -> str:
    import time

    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class RuntimeCommandService:
    """Execute governed operator commands against the canonical RuntimeService."""

    def __init__(
        self,
        store: EventStore,
        operator_id: str,
        session_id: str,
        memory_engine: Any = None,
        runtime_service: Optional[RuntimeService] = None,
        tool_broker: Any = None,
        prompt_compiler: Optional[PromptCompiler] = None,
        operator_control: Optional[OperatorControlStore] = None,
        media_registry: Any = None,
        media_transport: Any = None,
        media_credential_resolver: Any = None,
    ) -> None:
        self.store = store
        self.svc = runtime_service or RuntimeService(store)
        self.operator_id = operator_id
        self.session_id = session_id
        self.memory_engine = memory_engine
        self.tool_broker = tool_broker
        self.prompt_compiler = prompt_compiler or PromptCompiler()
        # Shared, per-process live attempts; never persisted as a claim of
        # execution after RuntimeService restarts.
        self.pi_active_attempts: set[str] = set()
        self.operator_control = operator_control
        self.media_registry = media_registry
        self.media_transport = media_transport
        self.media_credential_resolver = media_credential_resolver
        self.fixed_openharness_runner = None
        self.approved_hermes_runner: Any = None
        self.runtime_checkpoint_runner = None
        self.shutdown_runner = None
        self.resume_runner = None
        # IPC principal bound by RuntimeService for this connection
        # (desktop/ipc_principal.py). Defaults to the historical human principal.
        self.principal_kind = "human"

    def _validate_envelope(self, cmd: Dict[str, Any]) -> Optional[str]:
        if not isinstance(cmd, dict):
            return "malformed"
        if [field for field in _REQUIRED_ENVELOPE if field not in cmd]:
            return "malformed"
        if cmd.get("schemaVersion") != CONTRACT_SCHEMA_VERSION:
            return "malformed"
        if cmd.get("op") not in _VALID_OPS:
            return "malformed"
        if cmd.get("operatorId") != self.operator_id:
            return "unauthorized"
        if cmd.get("sessionId") != self.session_id:
            return "unauthorized"
        return None

    def _record_identity_rejection(self, cmd: Dict[str, Any]) -> None:
        """Record an envelope-identity refusal in the security audit trail.

        A command whose envelope carries a foreign operatorId/sessionId is
        refused as ``unauthorized`` — but that refusal previously left NO audit
        trace, so the most security-relevant refusal class was the invisible one
        while a merely missing session token was recorded.

        Only DIGESTS of the identifiers are written. The audit trail must prove
        that a mismatch occurred without itself becoming a store of the
        identifiers it exists to protect.

        A failure here must never change the outcome: the command is already
        refused, and an audit write must not be able to turn a refusal into a
        crash or an accept.
        """
        def digest(value: Any) -> Optional[str]:
            if not isinstance(value, str) or not value:
                return None
            return "sha256:" + hashlib.sha256(value.encode("utf-8")).hexdigest()[:32]

        mismatched = []
        if cmd.get("operatorId") != self.operator_id:
            mismatched.append("operatorId")
        if cmd.get("sessionId") != self.session_id:
            mismatched.append("sessionId")

        op = cmd.get("op")
        command_id = cmd.get("commandId")
        try:
            self.store.record_security_rejection(
                rejection_id="rej-identity-" + secrets.token_hex(8),
                rejection_kind="unauthorized_envelope_identity",
                details={
                    "reason": "envelope_identity_not_bound_to_session",
                    "mismatchedFields": mismatched,
                    "presentedOperatorDigest": digest(cmd.get("operatorId")),
                    "presentedSessionDigest": digest(cmd.get("sessionId")),
                    "boundOperatorDigest": digest(self.operator_id),
                    "boundSessionDigest": digest(self.session_id),
                    "op": op if isinstance(op, str) else None,
                    "commandId": command_id if isinstance(command_id, str) else None,
                },
                actor_id=digest(cmd.get("operatorId")),
            )
        except Exception:  # noqa: BLE001 - auditing must never alter the refusal
            pass

    def _mission_context_usage(self, payload: Dict[str, Any]) -> Any:
        from capt_runtime.memory.accounting import ContextUsage, estimate_tokens

        usage = ContextUsage()
        usage.mission_spec = estimate_tokens(json.dumps(payload))
        usage.policy_constraints = estimate_tokens("capt_runtime authority governance policy")
        usage.system_instructions = estimate_tokens("capt runtime operator mission")
        return usage

    def _operator_metadata(self, cmd: Dict[str, Any]) -> Dict[str, Any]:
        return commands.command(
            command_id=cmd["commandId"],
            idempotency_key=cmd["idempotencyKey"],
            operation_fingerprint=commands.fingerprint(cmd["op"], cmd["payload"]),
            correlation_id=cmd["correlationId"],
            actor_id=self.operator_id,
            # Defense in depth: an agent principal's commands are never "human",
            # so the authority table refuses human acts even if the IPC allowlist
            # (desktop/ipc_principal.py) regressed.
            actor_kind="human" if self.principal_kind == "human" else "external_driver",
            issued_at=cmd.get("timestamp") or _now_rfc3339(),
            replay_policy="never",
        )

    def _control(self) -> OperatorControlStore:
        if self.operator_control is None:
            raise RuntimeError("OPERATOR_CONTROL_UNAVAILABLE")
        return self.operator_control

    @staticmethod
    def _control_revision(payload: Dict[str, Any], key: str = "expectedRevision") -> int:
        value = payload.get(key)
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("OPERATOR_CONTROL_REVISION_REQUIRED")
        return value

    def _managed_skill_mutation_result(self, verified: Dict[str, Any], root: Path) -> Dict[str, Any]:
        return {
            "installed": True,
            "packRoot": str(root.resolve()),
            "packName": str(verified.get("packName", "ultimate")),
            "packVersion": str(verified.get("packVersion", "managed-1")),
            "manifestDigest": str(verified["manifestDigest"]),
            "skillNames": [str(item["name"]) for item in verified.get("skills", [])],
        }

    def _execute_managed_skill_mutation(self, cmd: Dict[str, Any], mutation) -> Dict[str, Any]:
        """Durably claim one operator skill-pack mutation before swapping files."""
        fingerprint = commands.fingerprint(cmd["op"], cmd["payload"])
        claim = self.store.claim_command(
            cmd["idempotencyKey"], fingerprint, cmd["commandId"]
        )
        if claim.get("replayed"):
            if claim.get("status") == "in_progress":
                return self._receipt(
                    cmd, status="in_progress", classification="in_progress",
                    result={"operation": cmd["op"]},
                )
            result = claim.get("result") if isinstance(claim.get("result"), dict) else {}
            return self._receipt(
                cmd, status="idempotent", classification="duplicate", result=result
            )
        try:
            result = mutation()
        except Exception as exc:
            self.store.complete_claimed_command(
                cmd["idempotencyKey"], fingerprint,
                {
                    "status": "failed",
                    "operation": cmd["op"],
                    "errorType": type(exc).__name__,
                    "detail": str(exc)[:240],
                    "result": {},
                },
            )
            raise
        self.store.complete_claimed_command(
            cmd["idempotencyKey"], fingerprint,
            {"status": "completed", "operation": cmd["op"], "result": result},
        )
        return self._receipt(
            cmd, status="accepted", classification="accepted", result=result
        )

    def execute(self, cmd: Dict[str, Any]) -> Dict[str, Any]:
        envelope_err = self._validate_envelope(cmd)
        if envelope_err:
            if envelope_err == "unauthorized":
                # Identity refusals are the most security-relevant class and were
                # the only one with no durable trace. Record before returning.
                self._record_identity_rejection(cmd)
            return self._receipt(
                cmd,
                status="rejected",
                classification=envelope_err,
                error=self._error_envelope(
                    cmd, envelope_err, "ENVELOPE_%s" % envelope_err.upper()
                ),
            )
        op = cmd["op"]
        meta = self._operator_metadata(cmd)
        try:
            if op in ("prepare_media_approval", "submit_approved_media",
                      "poll_media_job", "fetch_media_artifact"):
                from capt_runtime.media_execution import (
                    MediaHTTPTransport, MediaRouteRegistry, fetch_media_artifact,
                    poll_media_job, prepare_media_approval, submit_approved_media,
                )
                routes = self.media_registry or MediaRouteRegistry({})
                http = self.media_transport or MediaHTTPTransport()
                resolver = self.media_credential_resolver or (lambda _provider: "")
                if op == "prepare_media_approval":
                    result = prepare_media_approval(
                        self.svc, cmd["payload"], meta, registry=routes)
                    return self._receipt(cmd, status="accepted", classification="accepted",
                        result=result, stream_id="human_approval-" + result["requestId"])
                request_id = str(cmd["payload"].get("requestId") or "")
                if not request_id.startswith("approval-media-"):
                    raise AuthorityViolation("MEDIA_REQUEST_ID_INVALID")
                if op == "submit_approved_media":
                    result = submit_approved_media(
                        self.svc, request_id, meta, registry=routes,
                        transport=http, credential_resolver=resolver)
                elif op == "poll_media_job":
                    result = poll_media_job(
                        self.svc, request_id, registry=routes,
                        transport=http, credential_resolver=resolver)
                else:
                    result = fetch_media_artifact(
                        self.svc, request_id, registry=routes,
                        transport=http, credential_resolver=resolver)
                return self._receipt(cmd, status="accepted", classification="accepted",
                    result=result, stream_id="driverrun-" + result["driverRunId"])
            if op in ("request_standup_grant", "reserve_standup_turn",
                      "finalize_standup_turn"):
                from capt_runtime.standup_grant import (
                    finalize_standup_turn, request_standup_grant, reserve_standup_turn,
                )
                if op == "request_standup_grant":
                    result = request_standup_grant(self.svc, cmd["payload"], meta)
                    stream = "human_approval-" + result["requestId"]
                elif op == "reserve_standup_turn":
                    result = reserve_standup_turn(self.svc, cmd["payload"], meta)
                    stream = "capability-" + result["grantId"]
                else:
                    result = finalize_standup_turn(self.svc, cmd["payload"], meta)
                    stream = "capability-" + result["grantId"]
                return self._receipt(cmd, status="accepted", classification="accepted",
                    result=result, stream_id=stream)
            if op in ("request_model_round_grant", "reserve_model_round_call",
                      "finalize_model_round_call"):
                from capt_runtime.model_round_grant import (
                    finalize_round_call, request_model_round_grant, reserve_round_call,
                )
                if op == "request_model_round_grant":
                    result = request_model_round_grant(self.svc, cmd["payload"], meta)
                    stream = "human_approval-" + result["requestId"]
                elif op == "reserve_model_round_call":
                    result = reserve_round_call(self.svc, cmd["payload"], meta)
                    stream = "capability-" + result["grantId"]
                else:
                    result = finalize_round_call(self.svc, cmd["payload"], meta)
                    stream = "capability-" + result["grantId"]
                return self._receipt(cmd, status="accepted", classification="accepted",
                    result=result, stream_id=stream)
            if op == "operator_chat_new":
                payload = cmd["payload"]
                result = self._control().new_chat(
                    expected_revision=self._control_revision(payload),
                    provider=payload.get("provider"), model=payload.get("model"),
                    target_root=payload.get("targetRoot"),
                    prompt_intelligence=payload.get("promptIntelligence"),
                )
                return self._receipt(
                    cmd, status="accepted", classification="accepted", result=result
                )

            if op == "operator_execution_config_set":
                payload = cmd["payload"]
                result = self._control().set_configuration(
                    expected_revision=self._control_revision(payload),
                    provider=payload.get("provider"), model=payload.get("model"),
                    target_root=payload.get("targetRoot"),
                    prompt_intelligence=payload.get("promptIntelligence"),
                )
                return self._receipt(
                    cmd, status="accepted", classification="accepted", result=result
                )

            if op == "operator_prompt_submit":
                payload = cmd["payload"]
                prior = self.store.find_idempotent(cmd["idempotencyKey"])
                if prior is not None:
                    control = self._control().snapshot()
                    proposal_id = control.get("proposalId")
                    proposal = (
                        self.store.load_state("prompt_proposal-" + str(proposal_id))
                        if proposal_id else None
                    )
                    return self._receipt(
                        cmd, status="idempotent", classification="duplicate",
                        result={"control": control, "proposal": proposal or {}},
                    )
                control = self._control().require_current(
                    expected_revision=self._control_revision(payload, "controlRevision"),
                    configuration_digest=str(payload.get("configurationDigest") or ""),
                )
                text = str(payload.get("text") or "").strip()
                if not text:
                    raise ValueError("OPERATOR_PROMPT_TEXT_REQUIRED")
                proposal = compile_prompt_proposal(
                    self.svc, self.prompt_compiler,
                    {
                        "originalPrompt": text,
                        "targetRoot": control["targetRoot"],
                        "promptIntelligence": control["promptIntelligence"],
                        "mode": str(payload.get("mode") or "normal"),
                        "provider": control["provider"],
                        "model": control["model"],
                        "requestedContextBudget": int(payload.get("requestedContextBudget", 32_000)),
                        "requestedCapabilities": list(payload.get("requestedCapabilities") or []),
                        "remoteCompilationAuthorized": bool(payload.get("remoteCompilationAuthorized", False)),
                    },
                    meta,
                )
                bound = self._control().bind_proposal(
                    expected_revision=control["revision"],
                    configuration_digest=control["configurationDigest"],
                    proposal=proposal,
                )
                return self._receipt(
                    cmd, status="accepted", classification="accepted",
                    result={"control": bound, "proposal": proposal},
                    stream_id="prompt_proposal-" + str(proposal["proposalId"]),
                )

            if op == "operator_proposal_select":
                payload = cmd["payload"]
                prior = self.store.find_idempotent(cmd["idempotencyKey"])
                if prior is not None:
                    control = self._control().snapshot()
                    approval_id = control.get("approvalRequestId")
                    approval = (
                        self.store.load_state("human_approval-" + str(approval_id))
                        if approval_id else None
                    )
                    return self._receipt(
                        cmd, status="idempotent", classification="duplicate",
                        result={"control": control, "approval": approval or {}},
                    )
                control = self._control().require_current(
                    expected_revision=self._control_revision(payload, "controlRevision"),
                    configuration_digest=str(payload.get("configurationDigest") or ""),
                )
                proposal_id = str(payload.get("proposalId") or "")
                if proposal_id != str(control.get("proposalId") or ""):
                    raise OperatorControlStale(control)
                proposal = self.store.require_state("prompt_proposal-" + proposal_id)
                basis = str(payload.get("basis") or "").lower()
                selection = {"original": "original", "proposed": "upgrade", "edited": "edited"}.get(basis)
                if selection is None:
                    raise ValueError("OPERATOR_PROPOSAL_BASIS_INVALID")
                approval_payload = {
                    "proposalId": proposal_id,
                    "proposalRevision": int(proposal["revision"]),
                    "selection": selection,
                    "editedPrompt": str(payload.get("editedPrompt") or ""),
                    "responseMode": str(payload.get("responseMode") or "SPOCK"),
                    "humanVerificationRequired": bool(payload.get("humanVerificationRequired", True)),
                }
                # When the operator has just admitted a durable Mission/Task,
                # bind the approval to that actual TaskNode rather than
                # manufacturing an orphan synthetic task identifier.
                if "taskId" in payload:
                    linked_mission = str(payload.get("missionId") or "")
                    linked_task = str(payload.get("taskId") or "")
                    existing_task = self.store.load_state("task-" + linked_task)
                    if (not linked_mission or not linked_task
                            or not existing_task
                            or existing_task.get("missionId") != linked_mission):
                        raise AuthorityViolation("OPERATOR_PROPOSAL_TASK_MISSION_BINDING_MISMATCH")
                    if existing_task.get("state") in ("completed", "cancelled", "failed", "succeeded"):
                        raise AuthorityViolation("OPERATOR_PROPOSAL_TASK_TERMINAL")
                    approval_payload["taskId"] = linked_task
                for key in (
                    "missionId", "managedSkillNames", "autoSelectSkills",
                    "skillLimit", "authorityProfile", "executable",
                ):
                    if key in payload:
                        approval_payload[key] = payload[key]
                approval = request_prompt_proposal_approval(
                    self.svc, approval_payload, meta
                )
                bound = self._control().bind_approval(
                    expected_revision=control["revision"],
                    configuration_digest=control["configurationDigest"],
                    proposal_id=proposal_id, selection=basis, approval=approval,
                )
                return self._receipt(
                    cmd, status="accepted", classification="accepted",
                    result={"control": bound, "approval": approval},
                    stream_id="human_approval-" + str(approval["requestId"]),
                )

            if op == "install_managed_skill":
                from capt_runtime.managed_skills import (
                    default_managed_skill_root, install_managed_skill_source,
                )
                payload = cmd["payload"]
                source = payload.get("sourcePath")
                pack_name = str(payload.get("packName") or "ultimate")
                if not isinstance(source, str) or not source.strip():
                    raise ValueError("MANAGED_SKILL_SOURCE_PATH_REQUIRED")
                root = default_managed_skill_root(Path(self.store.path).parent, pack_name)
                return self._execute_managed_skill_mutation(
                    cmd,
                    lambda: self._managed_skill_mutation_result(
                        install_managed_skill_source(source, root, pack_name=pack_name), root
                    ),
                )

            if op == "create_managed_skill":
                from capt_runtime.managed_skills import (
                    create_managed_skill, default_managed_skill_root,
                )
                payload = cmd["payload"]
                pack_name = str(payload.get("packName") or "ultimate")
                root = default_managed_skill_root(Path(self.store.path).parent, pack_name)
                return self._execute_managed_skill_mutation(
                    cmd,
                    lambda: self._managed_skill_mutation_result(
                        create_managed_skill(
                            root,
                            name=str(payload.get("name") or ""),
                            description=str(payload.get("description") or ""),
                            version=str(payload.get("version") or "1.0.0"),
                            body=str(payload.get("body") or ""),
                            pack_name=pack_name,
                        ),
                        root,
                    ),
                )

            if op == "run_tool":
                if self.tool_broker is None:
                    return self._receipt(
                        cmd,
                        status="rejected",
                        classification="internal",
                        error=self._error_envelope(
                            cmd, "internal", "TOOL_BROKER_UNAVAILABLE"
                        ),
                    )
                request = cmd["payload"]
                if not isinstance(request, dict):
                    return self._receipt(
                        cmd,
                        status="rejected",
                        classification="validation",
                        error=self._error_envelope(
                            cmd, "validation", "TOOL_REQUEST_MALFORMED"
                        ),
                    )
                if request.get("idempotencyKey") != cmd["idempotencyKey"]:
                    raise AuthorityViolation(
                        "run_tool envelope and ToolRequest idempotency keys must match"
                    )
                result = self.tool_broker.execute(
                    request,
                    operator_id=self.operator_id,
                    session_id=self.session_id,
                )
                replayed = bool(result.get("replayed"))
                return self._receipt(
                    cmd,
                    status="idempotent" if replayed else "accepted",
                    classification="duplicate" if replayed else "accepted",
                    result=result,
                    stream_id="tool_execution-" + str(result["toolExecutionId"]),
                )

            if op == "compile_prompt_proposal":
                # Durable admission happens BEFORE any model/network operation.
                # A disconnected socket or service restart must never trigger
                # another compiler dispatch with the same attempt identity.
                from capt_runtime.prompt_proposals import durable_pi_compile
                result = durable_pi_compile(
                    self.svc, self.prompt_compiler, cmd["payload"], meta,
                    active_attempts=self.pi_active_attempts,
                )
                if result.get("status") == "in_progress":
                    return self._receipt(cmd, status="in_progress",
                        classification="in_progress", result=result)
                status = "idempotent" if result.get("status") == "idempotent" else "accepted"
                return self._receipt(
                    cmd, status=status,
                    classification="duplicate" if status == "idempotent" else "accepted",
                    result=result,
                    stream_id="prompt_proposal-" + str(result.get("proposalId", "")),
                )

            elif op == "revise_prompt_proposal":
                result = revise_prompt_proposal(self.svc, cmd["payload"], meta)
                status = "idempotent" if result.get("status") == "idempotent" else "accepted"
                return self._receipt(
                    cmd, status=status,
                    classification="duplicate" if status == "idempotent" else "accepted",
                    result=result,
                    stream_id="prompt_proposal-" + str(result.get("proposalId", "")),
                )

            elif op == "cancel_prompt_proposal":
                result = cancel_prompt_proposal(self.svc, cmd["payload"], meta)
                status = "idempotent" if result.get("status") == "idempotent" else "accepted"
                return self._receipt(
                    cmd, status=status,
                    classification="duplicate" if status == "idempotent" else "accepted",
                    result=result,
                    stream_id="prompt_proposal-" + str(result.get("proposalId", "")),
                )

            elif op == "request_prompt_proposal_approval":
                result = request_prompt_proposal_approval(self.svc, cmd["payload"], meta)
                status = "idempotent" if result.get("status") == "idempotent" else "accepted"
                return self._receipt(
                    cmd, status=status,
                    classification="duplicate" if status == "idempotent" else "accepted",
                    result=result,
                    stream_id="human_approval-" + str(result.get("requestId", "")),
                )

            elif op == "register_bot":
                # Runtime-authenticated human is the author; never trust an
                # untrusted manifest to choose actor identity or timestamps.
                payload = cmd["payload"]
                if not isinstance(payload, dict) or set(payload) != {"bot"}:
                    raise AuthorityViolation("BOT_REGISTRATION_PAYLOAD_INVALID")
                bot = payload["bot"]
                if not isinstance(bot, dict):
                    raise AuthorityViolation("BOT_REGISTRATION_MANIFEST_REQUIRED")
                if "createdBy" in bot or "createdAt" in bot:
                    raise AuthorityViolation("BOT_REGISTRATION_ACTOR_SPOOFING")
                manifest = {
                    **bot,
                    "createdBy": {"actorId": self.operator_id, "kind": "human", "displayName": None},
                    "createdAt": _now_rfc3339(),
                }
                result = self.svc.register_bot(manifest, meta)
                return self._receipt(
                    cmd,
                    status="idempotent" if result.get("status") == "idempotent" else "accepted",
                    classification="duplicate" if result.get("status") == "idempotent" else "accepted",
                    result={"botId": manifest["botId"], "displayName": manifest["displayName"],
                            "identityOnly": True,
                            "note": "Bot identity and policy created; no tools, lease or autonomous run granted."},
                    stream_id="bot-" + str(manifest["botId"]),
                )

            elif op == "create_mission":
                if self.memory_engine is not None:
                    mid = cmd["payload"].get("missionId", "")
                    usage = self._mission_context_usage(cmd["payload"])
                    self.memory_engine.require_retrieval_before_planning(mid, usage)
                result = self.svc.create_mission_with_approval(cmd["payload"], meta)

            elif op == "request_model_prompt_approval":
                result = request_model_prompt_approval(self.svc, cmd["payload"], meta)
                status = "idempotent" if result.get("status") == "idempotent" else "accepted"
                return self._receipt(
                    cmd,
                    status=status,
                    classification="duplicate" if status == "idempotent" else "accepted",
                    result=result,
                    stream_id="human_approval-" + str(result.get("requestId", "")),
                )

            elif op == "mission_disposition":
                p = cmd["payload"]
                expected_fields = {
                    "missionId", "target", "expectedVersion",
                    "previewDigest", "reason", "confirmedMissionId",
                }
                if not isinstance(p, dict) or set(p) != expected_fields:
                    raise AuthorityViolation("MISSION_DISPOSITION_PAYLOAD_INVALID")
                mission_id = str(p["missionId"])
                if p["confirmedMissionId"] != mission_id:
                    raise AuthorityViolation("MISSION_DISPOSITION_EXPLICIT_CONFIRMATION_REQUIRED")
                result = self.svc.dispose_mission(
                    mission_id, str(p["target"]), int(p["expectedVersion"]),
                    str(p["previewDigest"]), str(p["reason"]), meta,
                )
                status = "idempotent" if result.get("status") == "idempotent" else "accepted"
                return self._receipt(
                    cmd, status=status,
                    classification="duplicate" if status == "idempotent" else "accepted",
                    result={"missionId": mission_id, "missionState": result.get("missionState"),
                            "settledEvents": result.get("settledEvents")},
                    stream_id="mission-" + mission_id,
                )

            elif op == "submit_approval_decision":
                p = cmd["payload"]
                decision = {
                    "schemaVersion": CONTRACT_SCHEMA_VERSION,
                    "requestId": p["requestId"],
                    "decision": p["decision"],
                    "operatorId": self.operator_id,
                    "decidedAt": _now_rfc3339(),
                    "note": p.get("note"),
                    "idempotencyKey": cmd["idempotencyKey"],
                    "correlationId": cmd["correlationId"],
                    "sessionId": self.session_id,
                }
                result = self.svc.submit_human_approval_decision(decision, meta)

            elif op == "activate_approved_capability":
                p = cmd["payload"]
                required = {"requestId", "executionContextId"}
                if not isinstance(p, dict) or set(p) != required:
                    return self._receipt(
                        cmd,
                        status="rejected",
                        classification="malformed",
                        error=self._error_envelope(
                            cmd, "malformed", "APPROVED_CAPABILITY_PAYLOAD_INVALID"
                        ),
                        detail="payload must contain only requestId and executionContextId",
                    )
                request_id = p["requestId"]
                execution_context_id = p["executionContextId"]
                if not isinstance(request_id, str) or not request_id.strip():
                    raise ValueError("APPROVED_CAPABILITY_REQUEST_ID_REQUIRED")
                if not isinstance(execution_context_id, str) or not execution_context_id.strip():
                    raise ValueError("APPROVED_CAPABILITY_EXECUTION_CONTEXT_REQUIRED")
                authority = issue_approved_capability_authority(
                    service=self.svc,
                    request_id=request_id,
                    execution_context_id=execution_context_id,
                    operator_id=self.operator_id,
                    command_id=cmd["commandId"],
                    idempotency_key=cmd["idempotencyKey"],
                    correlation_id=cmd["correlationId"],
                    issued_at=cmd.get("timestamp") or _now_rfc3339(),
                )
                status = "idempotent" if authority.status == "idempotent" else "accepted"
                return self._receipt(
                    cmd,
                    status=status,
                    classification="duplicate" if status == "idempotent" else "accepted",
                    result={
                        "requestId": authority.request_id,
                        "policyDecisionId": authority.policy_id,
                        "grantId": authority.grant_id,
                        "leaseId": authority.lease_id,
                    },
                    stream_id="capability-" + authority.grant_id,
                )

            elif op == "submit_provider_result_review":
                p = cmd["payload"]
                run_id = p.get("driverRunId")
                claim_id = p.get("claimId")
                disposition = p.get("disposition")
                if disposition not in {"accept", "reject"}:
                    raise ValueError("PROVIDER_RESULT_REVIEW_DISPOSITION_INVALID")
                if (not isinstance(run_id, str) or not run_id.strip()) and isinstance(claim_id, str) and claim_id.strip():
                    claim = self.store.require_state("claim-" + claim_id)
                    task_id = claim.get("taskId")
                    matches = []
                    for stream_id, kind, _version in self.store.all_aggregates():
                        if kind != "driverrun":
                            continue
                        candidate = self.store.load_state(stream_id)
                        if (candidate and candidate.get("taskId") == task_id
                                and candidate.get("driverId") == "provider"
                                and candidate.get("state") == "completed"
                                and candidate.get("reconciliationStatus") == "not_required"):
                            matches.append(candidate)
                    if len(matches) != 1:
                        raise AuthorityViolation(
                            "provider result review claim requires exactly one completed provider DriverRun for task %s; found %d"
                            % (task_id, len(matches))
                        )
                    run_id = matches[0]["driverRunId"]
                if not isinstance(run_id, str) or not run_id.strip():
                    raise ValueError("PROVIDER_RESULT_REVIEW_DRIVER_RUN_OR_CLAIM_REQUIRED")
                run = self.store.require_state("driverrun-" + run_id)
                if run.get("driverId") != "provider":
                    raise AuthorityViolation("provider result review requires a provider DriverRun")
                if run.get("state") != "completed":
                    raise AuthorityViolation("provider result review requires a completed DriverRun")
                if run.get("reconciliationStatus") != "not_required":
                    raise AuthorityViolation("provider result review requires reconciliationStatus=not_required")
                task_id = run.get("taskId")
                candidates = []
                for stream_id, kind, _version in self.store.all_aggregates():
                    if kind != "claim":
                        continue
                    state = self.store.load_state(stream_id)
                    if (
                        state
                        and state.get("taskId") == task_id
                        and state.get("kind") == "completion"
                        and state.get("promotionState") == "proposed"
                    ):
                        candidates.append(state)
                if len(candidates) != 1:
                    raise AuthorityViolation(
                        "provider result review requires exactly one proposed completion claim for task %s; found %d"
                        % (task_id, len(candidates))
                    )
                result = self.svc.review_claim_with_human_attestation(
                    claim_id=candidates[0]["claimId"],
                    disposition=disposition,
                    operator_id=self.operator_id,
                    note=p.get("note"),
                    metadata=meta,
                )
                return self._receipt(
                    cmd,
                    status="accepted",
                    classification="accepted",
                    result={**result, "driverRunId": run_id},
                    stream_id="claim-" + str(result["claimId"]),
                )

            elif op == "cancel_task":
                result = self.svc.cancel_task(
                    cmd["payload"]["taskId"],
                    cmd["payload"].get("reason", "Operator cancelled."),
                    meta,
                )

            elif op == "cancel_driver_run":
                result = self.svc.cancel_driver_run(
                    cmd["payload"]["driverRunId"],
                    cmd["payload"].get("reason", "Operator cancelled."),
                    meta,
                )

            elif op == "update_memory_trigger_policy":
                if self.memory_engine is None:
                    return self._receipt(
                        cmd,
                        status="rejected",
                        classification="internal_failure",
                        error=self._error_envelope(
                            cmd, "internal_failure", "MEMORY_ENGINE_ABSENT"
                        ),
                        detail="memory engine not wired into this runtime instance",
                    )
                p = cmd["payload"]
                try:
                    new_policy = self.memory_engine.update_policy(
                        retrieval_trigger_steps=p.get("retrievalTriggerSteps"),
                        compression_trigger_steps=p.get("compressionTriggerSteps"),
                        checkpoint_trigger_steps=p.get("checkpointTriggerSteps"),
                        consolidation_trigger_steps=p.get("consolidationTriggerSteps"),
                        hard_stop_trigger_steps=p.get("hardStopTriggerSteps"),
                        model_safe_limit_steps=p.get("modelSafeLimitSteps"),
                        source="operator_selected",
                        operator_id=self.operator_id,
                        command_id=cmd["commandId"],
                        correlation_id=cmd["correlationId"],
                    )
                except ValueError as exc:
                    return self._receipt(
                        cmd,
                        status="rejected",
                        classification="policy_denied",
                        error=self._error_envelope(
                            cmd,
                            "policy_denied",
                            "MEMORY_TRIGGER_CONFIGURATION_INVALID",
                        ),
                        detail=str(exc)[:240],
                    )
                return self._receipt(
                    cmd,
                    status="accepted",
                    classification="accepted",
                    result={
                        "policyVersion": new_policy.policy_version,
                        "policyDigest": new_policy.policy_digest,
                        "retrievalTriggerSteps": new_policy.retrieval_trigger_steps,
                        "retrievalTokens": new_policy.retrieval_tokens(),
                        "compressionTriggerSteps": new_policy.compression_trigger_steps,
                        "compressionTokens": new_policy.compression_tokens(),
                        "checkpointTriggerSteps": new_policy.checkpoint_trigger_steps,
                        "checkpointTokens": new_policy.checkpoint_tokens(),
                        "consolidationTriggerSteps": new_policy.consolidation_trigger_steps,
                        "consolidationTokens": new_policy.consolidation_tokens(),
                        "hardStopTriggerSteps": new_policy.hard_stop_trigger_steps,
                        "hardStopTokens": new_policy.hard_stop_tokens(),
                        "modelSafeLimitSteps": new_policy.model_safe_limit_steps,
                        "source": new_policy.source,
                    },
                )

            elif op == "run_fixed_openharness_inspection":
                runner = getattr(self, "fixed_openharness_runner", None)
                if runner is None:
                    return self._receipt(
                        cmd,
                        status="rejected",
                        classification="internal_failure",
                        error=self._error_envelope(
                            cmd, "internal_failure", "FIXED_DRIVER_UNAVAILABLE"
                        ),
                    )
                result = runner(cmd)
                status = "idempotent" if result.pop("_idempotent", False) else "accepted"
                return self._receipt(
                    cmd,
                    status=status,
                    classification="duplicate" if status == "idempotent" else "accepted",
                    result=result,
                )

            elif op == "run_approved_council_inspection":
                payload = cmd["payload"]
                executions = payload.get("executions")
                if not isinstance(executions, list) or not executions:
                    raise ValueError("COUNCIL_EXECUTIONS_REQUIRED")
                if len(executions) > MAX_COHORTS:
                    raise ValueError("COUNCIL_COHORT_COUNT_RANGE")
                normalized = []
                cohort_ids = set()
                vessel_counts = set()
                for item in executions:
                    if not isinstance(item, dict):
                        raise ValueError("COUNCIL_EXECUTION_MUST_BE_OBJECT")
                    spec = normalize_cohort_spec(item.get("cohortSpec"))
                    if spec is None:
                        raise ValueError("COUNCIL_COHORT_SPEC_REQUIRED")
                    cohort_id = spec["cohortId"]
                    if cohort_id in cohort_ids:
                        raise ValueError("COUNCIL_DUPLICATE_COHORT_ID")
                    cohort_ids.add(cohort_id)
                    vessel_counts.add(spec["vesselsPerCohort"])
                    normalized.append((spec, dict(item)))
                if len(vessel_counts) != 1:
                    raise ValueError("COUNCIL_VESSEL_COUNT_MISMATCH")
                raw_limit = payload.get("maxConcurrentCohorts", len(normalized))
                if isinstance(raw_limit, bool) or not isinstance(raw_limit, int):
                    raise ValueError("COUNCIL_CONCURRENCY_INVALID")
                if not 1 <= raw_limit <= MAX_COHORTS:
                    raise ValueError("COUNCIL_CONCURRENCY_RANGE")

                council_id = str(payload.get("councilId") or ("council-" + hashlib.sha256(
                    cmd["commandId"].encode()).hexdigest()[:24]))
                manifest = [
                    {"cohortId": spec["cohortId"], "driverRunId": str(item.get("driverRunId", ""))}
                    for spec, item in normalized
                ]
                admitted, is_new = self.store.begin_council_receipt(
                    council_id, council_submission_digest(cmd), cmd["commandId"],
                    manifest, _now_rfc3339(),
                )
                if not is_new:
                    # Repeated or crash-recovered council submissions are read-only.
                    # Never dispatch a second set of provider calls.
                    return self._receipt(
                        cmd, status="idempotent", classification="duplicate",
                        result=admitted,
                    )

                lock = threading.Lock()
                active = 0
                peak = 0

                def run_one(index: int, spec: Dict[str, Any], item: Dict[str, Any]):
                    nonlocal active, peak
                    # P0.1: stamp each cohort subcommand with authoritative runtime
                    # time at dispatch. The outer council timestamp is provenance only.
                    cohort_dispatched_at = _now_rfc3339()
                    sub = {
                        "commandId": "%s-cohort-%02d" % (cmd["commandId"], index + 1),
                        "operatorId": cmd["operatorId"],
                        "sessionId": cmd["sessionId"],
                        "schemaVersion": cmd["schemaVersion"],
                        "correlationId": cmd["correlationId"],
                        "idempotencyKey": "%s:cohort:%s" % (
                            cmd["idempotencyKey"], spec["cohortId"]
                        ),
                        "timestamp": cohort_dispatched_at,
                        "councilIssuedAt": cmd["timestamp"],
                        "op": "run_approved_hermes_inspection",
                        "payload": item,
                    }
                    with lock:
                        active += 1
                        peak = max(peak, active)
                    try:
                        receipt = self.execute(sub)
                        run_id = item.get("driverRunId")
                        state = (
                            self.store.load_state("driverrun-" + run_id)
                            if isinstance(run_id, str) and run_id else None
                        )
                        diagnostic = (
                            self.store.get_provider_failure_diagnostic(run_id)
                            if isinstance(run_id, str) and run_id else None
                        )
                        self.store.record_council_member_receipt(
                            council_id, safe_cohort_receipt(
                                spec["cohortId"], item, receipt, state, diagnostic
                            ),
                            _now_rfc3339(),
                        )
                        return spec["cohortId"], receipt
                    finally:
                        with lock:
                            active -= 1

                results = {}
                if raw_limit == 1:
                    # Sequential cohorts are dependent handoffs. After any
                    # rejected precursor, persist sanitized blocked receipts
                    # for remaining cohorts WITHOUT consuming their approvals
                    # or dispatching additional (potentially billable) calls.
                    failed_predecessor = ""
                    for index, (spec, item) in enumerate(normalized):
                        if failed_predecessor:
                            receipt = {
                                "status": "blocked",
                                "classification": "predecessor_failed",
                            }
                            self.store.record_council_member_receipt(
                                council_id, safe_cohort_receipt(
                                    spec["cohortId"], item, receipt,
                                ), _now_rfc3339(),
                            )
                            results[spec["cohortId"]] = receipt
                            continue
                        cohort_id, receipt = run_one(index, spec, item)
                        results[cohort_id] = receipt
                        if receipt.get("status") not in ("accepted", "idempotent"):
                            failed_predecessor = cohort_id
                else:
                    with ThreadPoolExecutor(
                        max_workers=min(raw_limit, len(normalized)),
                        thread_name_prefix="capt-cohort",
                    ) as pool:
                        futures = {
                            pool.submit(run_one, index, spec, item): spec["cohortId"]
                            for index, (spec, item) in enumerate(normalized)
                        }
                        for future in as_completed(futures):
                            cohort_id, receipt = future.result()
                            results[cohort_id] = receipt

                ordered = [
                    {"cohortId": spec["cohortId"], "receipt": results[spec["cohortId"]]}
                    for spec, _item in normalized
                ]
                unresolved = [x["cohortId"] for x in ordered
                              if x["receipt"].get("status") not in ("accepted", "idempotent")]
                result = {
                    "councilId": council_id,
                    "durableReceiptQuery": {"op": "council_receipt", "councilId": council_id},
                    "durableReceiptState": "terminal",
                    "durability": "encrypted_local_projection_not_event_chain",
                    "cohortCount": len(normalized),
                    "vesselsPerCohort": next(iter(vessel_counts)),
                    "logicalVessels": len(normalized) * next(iter(vessel_counts)),
                    "providerCallInvariant": "one_governed_execution_per_cohort",
                    "physicalHttpCallsCountedSeparately": True,
                    "maxConcurrentCohorts": raw_limit,
                    "peakConcurrentCohortExecutions": peak,
                    "cohorts": ordered,
                    # Acceptance means the Council command was processed, not
                    # that any provider output was verified. Expose failures
                    # directly rather than incorrectly labeling them success.
                    "outcome": "incomplete" if unresolved else "dispatched",
                    "unresolvedCohortIds": unresolved,
                }
                return self._receipt(
                    cmd,
                    status="accepted",
                    classification="partial_failure" if unresolved else "accepted",
                    result=result,
                )

            elif op == "run_approved_hermes_inspection":
                runner = getattr(self, "approved_hermes_runner", None)
                if runner is None or not callable(getattr(runner, "prepare", None)) or not callable(getattr(runner, "execute", None)):
                    return self._receipt(
                        cmd,
                        status="rejected",
                        classification="internal_failure",
                        error=self._error_envelope(
                            cmd, "internal_failure", "HERMES_DRIVER_UNAVAILABLE"
                        ),
                    )
                # Admission owns the original command's idempotency key. Check it
                # before preparation so a consumed one-use approval is never read
                # or reconstructed on a retry/crash replay.
                prior_admission = self.store.find_idempotent(cmd["idempotencyKey"])
                if prior_admission is not None:
                    if prior_admission["command_id"] != cmd["commandId"]:
                        raise IdempotencyConflict(
                            "idempotency key %r reused by a different command" % cmd["idempotencyKey"])
                    return self._receipt(
                        cmd, status="idempotent", classification="duplicate",
                        result=self.store.idempotent_result(cmd["idempotencyKey"]) or {},
                    )
                run_fingerprint = commands.fingerprint(
                    "run_approved_hermes_inspection", cmd["payload"]
                )
                prior_run_command = self.store.find_idempotent(cmd["idempotencyKey"])
                if (
                    prior_run_command is not None
                    and prior_run_command["operation_fingerprint"] != run_fingerprint
                ):
                    raise IdempotencyConflict(
                        "idempotency key %r reused with a different operation fingerprint"
                        % cmd["idempotencyKey"]
                    )
                # Preparation is deterministic and side-effect-free. It must
                # precede one-use approval consumption.
                prepared = runner.prepare(cmd)
                identity = prepared.approval_identity
                # The original command idempotency record is committed with the
                # approval consumption and DriverRun intent, bound to the exact
                # credential-free prepared digest.
                admission_meta = commands.command(
                    command_id=prepared.command_id,
                    idempotency_key=prepared.idempotency_key,
                    operation_fingerprint=commands.fingerprint(
                        "admit_approved_model_execution",
                        {"preparedExecutionDigest": prepared.prepared_execution_digest},
                    ),
                    correlation_id=prepared.correlation_id,
                    actor_id="exec-1", actor_kind="execution_plane",
                    issued_at=prepared.issued_at, replay_policy="never",
                )
                admission = self.svc.admit_approved_model_execution(
                    prepared.approval_request_id,
                    identity["promptAssemblyDigest"],
                    prepared.operation,
                    mission_id=identity["missionId"],
                    task_id=identity["taskId"],
                    driver_run_id=identity["driverRunId"],
                    resource=identity["resource"],
                    use_id=prepared.idempotency_key,
                    now=prepared.issued_at,
                    metadata=admission_meta,
                    driver_id="provider" if prepared.provider_id else "hermes",
                    prepared_execution_digest=prepared.prepared_execution_digest,
                )
                if admission.get("status") == "idempotent":
                    # An admission record survives crashes. Never reconstruct
                    # command data or re-dispatch a durable intent on replay.
                    return self._receipt(
                        cmd, status="idempotent", classification="duplicate",
                        result={"driverRunId": prepared.driver_run_id,
                                "preparedExecutionDigest": prepared.prepared_execution_digest},
                    )
                register_expected_prompt_digest(
                    identity["driverRunId"], prepared.dispatch_prompt_digest
                )
                result = runner.execute(prepared)
                # The durable admission receipt is updated only after execution
                # returns; a crash before this line still replays as no-dispatch.
                self.store.complete_claimed_command(
                    prepared.idempotency_key, admission_meta["operationFingerprint"], result)
                if admission.get("status") == "idempotent":
                    result["_idempotent"] = True
                if result.get("status") == "in_progress":
                    return self._receipt(
                        cmd,
                        status="in_progress",
                        classification="in_progress",
                        result=result,
                    )
                status = "idempotent" if result.pop("_idempotent", False) else "accepted"
                return self._receipt(
                    cmd,
                    status=status,
                    classification="duplicate" if status == "idempotent" else "accepted",
                    result=result,
                )

            elif op == "checkpoint_runtime":
                runner = self.runtime_checkpoint_runner
                if runner is None:
                    return self._receipt(
                        cmd,
                        status="rejected",
                        classification="internal_failure",
                        error=self._error_envelope(
                            cmd, "internal_failure", "CHECKPOINT_UNAVAILABLE"
                        ),
                    )
                result = runner(cmd)
                status = "idempotent" if result.pop("_idempotent", False) else "accepted"
                return self._receipt(
                    cmd,
                    status=status,
                    classification="duplicate" if status == "idempotent" else "accepted",
                    result=result,
                )

            elif op == "shutdown":
                runner = self.shutdown_runner
                if runner is None:
                    return self._receipt(
                        cmd,
                        status="rejected",
                        classification="internal_failure",
                        error=self._error_envelope(
                            cmd, "internal_failure", "SHUTDOWN_UNAVAILABLE"
                        ),
                    )
                return self._receipt(
                    cmd,
                    status="accepted",
                    classification="accepted",
                    result=runner(),
                )

            elif op == "resume_runtime":
                runner = self.resume_runner
                if runner is None:
                    return self._receipt(
                        cmd,
                        status="rejected",
                        classification="internal_failure",
                        error=self._error_envelope(
                            cmd, "internal_failure", "RESUME_UNAVAILABLE"
                        ),
                    )
                return self._receipt(
                    cmd,
                    status="accepted",
                    classification="accepted",
                    result=runner(),
                )

            else:
                return self._receipt(
                    cmd,
                    status="rejected",
                    classification="malformed",
                    error=self._error_envelope(cmd, "malformed", "UNKNOWN_OP"),
                )

            return self._receipt_from_runtime(cmd, result)

        except OperatorControlStale as exc:
            return self._receipt(
                cmd, status="rejected", classification="concurrency",
                error=self._error_envelope(
                    cmd, "concurrency", "E_OPERATOR_CONTROL_STALE"
                ),
                result={"current": exc.current_snapshot},
                detail="E_OPERATOR_CONTROL_STALE",
            )
        except ToolUnavailable as exc:
            return self._receipt(
                cmd,
                status="rejected",
                classification="internal",
                error=self._error_envelope(cmd, "internal", "TOOL_UNAVAILABLE"),
                detail=(
                    "MODEL_TOOL_FAILURE_DETAILS_REDACTED"
                    if cmd.get("op") == "run_approved_hermes_inspection"
                    else str(exc)[:240]
                ),
            )
        except UnknownToolId as exc:
            return self._receipt(
                cmd,
                status="rejected",
                classification="not_found",
                error=self._error_envelope(cmd, "not_found", "TOOL_NOT_FOUND"),
                detail=str(exc)[:240],
            )
        except ToolBrokerError as exc:
            return self._receipt(
                cmd,
                status="rejected",
                classification="internal",
                error=self._error_envelope(cmd, "internal", "TOOL_BROKER_ERROR"),
                detail=(
                    "MODEL_TOOL_BROKER_DETAILS_REDACTED"
                    if cmd.get("op") == "run_approved_hermes_inspection"
                    else str(exc)[:240]
                ),
            )
        except CaptRuntimeError as exc:
            classification = getattr(exc, "category", "internal_failure")
            return self._receipt(
                cmd,
                status="rejected",
                classification=classification,
                error=self._error_envelope(
                    cmd, classification, type(exc).__name__.upper()
                ),
                detail=(
                    safe_model_authority_reason(exc)
                    if cmd.get("op") == "run_approved_hermes_inspection"
                    and isinstance(exc, AuthorityViolation)
                    else "MODEL_AUTHORITY_FAILURE_DETAILS_REDACTED"
                    if cmd.get("op") == "run_approved_hermes_inspection"
                    else str(exc)[:240]
                ),
            )
        except Exception as exc:  # noqa: BLE001
            provider_exc = type(exc).__name__ in {"ProviderDriverFailure", "DispatchBoundaryError"}
            is_model = cmd.get("op") == "run_approved_hermes_inspection"
            validation_code = safe_model_validation_code(exc) if is_model else None
            return self._receipt(
                cmd,
                status="rejected",
                classification="internal_failure",
                error=self._error_envelope(
                    cmd, "internal_failure",
                    validation_code if is_model and type(exc) is ValueError
                    else type(exc).__name__.upper()
                ),
                detail=(
                    "PROVIDER_FAILURE_DIAGNOSTIC_AVAILABLE_OR_OUTCOME_UNKNOWN"
                    if provider_exc
                    else validation_code
                    if is_model
                    else str(exc)[:240]
                ),
            )

    def _receipt_from_runtime(
        self, cmd: Dict[str, Any], result: Dict[str, Any]
    ) -> Dict[str, Any]:
        status = result.get("status", "applied")
        classification = "duplicate" if status == "idempotent" else "accepted"
        return self._receipt(
            cmd,
            status="idempotent" if status == "idempotent" else "accepted",
            classification=classification,
            result={
                "missionId": result.get("missionId"),
                "taskId": result.get("taskId"),
                "requestId": result.get("requestId"),
                "targetId": result.get("targetId"),
                "state": result.get("state"),
            },
            stream_id=self._stream_for(cmd, result),
        )

    def _stream_for(
        self, cmd: Dict[str, Any], result: Dict[str, Any]
    ) -> Optional[str]:
        p = cmd["payload"]
        if cmd["op"] == "create_mission":
            return "mission-" + str(result.get("missionId") or p.get("missionId", ""))
        if cmd["op"] == "request_model_prompt_approval":
            return "human_approval-" + str(result.get("requestId", ""))
        if cmd["op"] == "submit_approval_decision":
            return "human_approval-" + str(p.get("requestId", ""))
        if cmd["op"] == "cancel_task":
            return "task-" + str(p.get("taskId", ""))
        if cmd["op"] == "cancel_driver_run":
            return "driverrun-" + str(p.get("driverRunId", ""))
        return None

    def _receipt(
        self,
        cmd: Dict[str, Any],
        status: str,
        classification: str,
        result: Optional[Dict[str, Any]] = None,
        error: Optional[Dict[str, Any]] = None,
        stream_id: Optional[str] = None,
        detail: Optional[str] = None,
    ) -> Dict[str, Any]:
        return {
            "status": status,
            "classification": classification,
            "commandId": cmd.get("commandId"),
            "idempotencyKey": cmd.get("idempotencyKey"),
            "operatorId": self.operator_id,
            "sessionId": self.session_id,
            "streamId": stream_id,
            "result": result or {},
            "error": error,
            "detail": detail,
            "ledgerHead": self.store.head_sequence(),
        }

    def _error_envelope(
        self, cmd: Dict[str, Any], category: str, code: str
    ) -> Dict[str, Any]:
        return {
            "schemaVersion": CONTRACT_SCHEMA_VERSION,
            "category": category,
            "code": code,
            "message": "%s for command %s" % (category, cmd.get("commandId")),
            "occurredAt": _now_rfc3339(),
            "correlationId": cmd.get("correlationId"),
            "streamId": None,
            "expectedVersion": cmd.get("expectedVersion"),
            "actualVersion": None,
        }
