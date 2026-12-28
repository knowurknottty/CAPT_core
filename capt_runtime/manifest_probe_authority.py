"""R0 manifest commitment and exact approval-to-grant boundary.

This is an offline development seam, not a dispatch adapter. The grant has
no lease and authorizes no network operation. Runtime identity must be
provided by the trusted host before production integration; no caller
assertion is sufficient as serving-identity evidence.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from .contracts import canonical_json, SPEC
from .offline_probe_sse import wire_bounds
from .manifest_execution_contract import (
    _COMMIT, _SHA, _integer, _require, _string, digest,
)
from .manifest_route_probe import ProbePlan, compile_probe_plan

CAPABILITY = "cap.manhattan.r0.offline"
# Reserved until the distinct provider-only grant/ledger is integrated.
PROVIDER_CAPABILITY = "cap.manhattan.r0.provider"
OPERATION = "manhattan.r0.offline"
SCOPE = {"kind": "tool", "toolIds": ["manhattan.r0.offline"]}
KIND = "manhattan.r0.offline-manifest.v1"


def utc_timestamp(epoch: int) -> str:
    return datetime.fromtimestamp(_integer(epoch, 1, 253402300799),
                                  timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def manifest_bytes(plan: ProbePlan, *, manifest_id: str, code_commit: str,
                   credential_identity: str, account_identity: str,
                   expires_at_epoch: int, max_open: int) -> bytes:
    """Derive exact review bytes from the compiled plan, never caller totals."""
    calls = sorted(plan.calls.values(), key=lambda c: c.sequence)
    schema_max = SPEC["types"]["OfflineProbeWireChunkPayload"]["properties"]["sequence"]["maximum"]
    _require(all(wire_bounds(c.token_limit)[0] <= schema_max for c in calls), "R0_WIRE_SCHEMA_BOUND")
    return canonical_json({
        "schema": KIND,
        "manifest_id": _string(manifest_id),
        "phase": "R0",
        "mode": "offline-only",
        "code_commit": _string(code_commit, _COMMIT),
        "account_identity": _string(account_identity),
        "credential_identity": _string(credential_identity),
        "expires_at_epoch": _integer(expires_at_epoch, 1, 253402300799),
        "max_open": _integer(max_open, 1, 96),
        "model": plan.model,
        "endpoint": plan.endpoint,
        "declared_precision": plan.declared_precision,
        "accepted_model_names": list(plan.accepted_model_names),
        "accepted_provider_names": list(plan.accepted_provider_names),
        "deadline_ceiling_seconds": plan.deadline_ceiling_seconds,
        "call_source": plan.source_hash,
        "prompt_source": plan.prompts_hash,
        "settings_source": plan.settings_hash,
        "max_calls": len(calls),
        "max_attempts": len(calls),
        "max_tokens": plan.token_ceiling,
        "max_cost_units": plan.cost_ceiling_units,
        "cost_units_per_usd": 10_000_000_000,
        "calls": [{
            "invocation_id": c.invocation_id, "sequence": c.sequence,
            "wave": c.wave, "role": c.role, "input_tokens": c.input_tokens,
            "overhead_tokens": c.overhead_tokens, "generated_tokens": c.generated_tokens,
            "token_limit": c.token_limit, "max_cost_units": c.max_cost_units,
            "execution_seconds": c.execution_seconds, "prompt_hash": c.prompt_hash,
            "request_hash": c.request_hash,
            "prompt_rate_units": c.prompt_rate_units, "completion_rate_units": c.completion_rate_units,
        } for c in calls],
    }).encode("utf-8")


def commitment(raw: bytes, manifest_id: str) -> dict[str, str]:
    return {"kind": KIND, "digest": digest(raw), "reference": _string(manifest_id)}


def verify_manifest(raw: bytes, *, call_bytes: bytes, prompt_bytes: bytes,
                    settings_bytes: bytes, model_key: str, provider_name: str,
                    expected_precision: str, running_commit: str,
                    expected_digest: str, manifest_id: str,
                    credential_identity: str, account_identity: str,
                    expires_at_epoch: int, max_open: int,
                    accepted_model_names: tuple[str, ...] | None = None,
                    deadline_ceiling_seconds: int = 10800) -> ProbePlan:
    """Recompile the sources and require byte equality to the approved object."""
    _require(type(raw) is bytes and digest(raw) == _string(expected_digest, _SHA),
             "R0_APPROVED_MANIFEST_DIGEST")
    # Every derived field, including the source hashes, is covered by the
    # final byte equality; hashing the supplied inputs here grants no authority.
    plan = compile_probe_plan(
        call_bytes=call_bytes, prompt_bytes=prompt_bytes, settings_bytes=settings_bytes,
        expected_call_hash=digest(call_bytes), expected_prompt_hash=digest(prompt_bytes),
        expected_settings_hash=digest(settings_bytes), model_key=model_key,
        provider_name=provider_name, expected_precision=expected_precision,
        accepted_model_names=accepted_model_names, deadline_ceiling_seconds=deadline_ceiling_seconds,
    )
    expected = manifest_bytes(
        plan, manifest_id=manifest_id, code_commit=running_commit,
        credential_identity=credential_identity, account_identity=account_identity,
        expires_at_epoch=expires_at_epoch, max_open=max_open,
    )
    _require(raw == expected, "R0_MANIFEST_SOURCE_OR_CONTEXT_MISMATCH")
    return plan


def validate_grant(grant: dict[str, Any], approval: dict[str, Any], *,
                   raw: bytes, manifest_id: str, expires_at_epoch: int,
                   now_epoch: int, expected_actor_id: str) -> None:
    """Refuse generic, widened or unapproved capabilities before consumption."""
    binding = [commitment(raw, manifest_id)]
    expires = utc_timestamp(expires_at_epoch)
    _require(_integer(now_epoch, 1) < expires_at_epoch, "R0_EXPIRED")
    _require(approval.get("externalCommitments") == binding
             and grant.get("externalCommitments") == binding, "R0_APPROVAL_BINDING")
    _require(approval.get("requestedCapability") == CAPABILITY
             and grant.get("capabilityId") == CAPABILITY, "R0_CAPABILITY")
    _require(approval.get("operations") == [OPERATION]
             and grant.get("operations") == [OPERATION], "R0_OPERATION")
    _require(approval.get("scope") == SCOPE and grant.get("scope") == SCOPE, "R0_SCOPE")
    _require(approval.get("capabilityMaxUses") == 99 and grant.get("maxUses") == 99,
             "R0_ATTEMPTS")
    _require(approval.get("expiresAt") == expires and grant.get("validUntil") == expires,
             "R0_EXPIRY_BINDING")
    _require(grant.get("subject", {}).get("actorId") == expected_actor_id
             and grant.get("subject", {}).get("kind") == "execution_plane",
             "R0_EXECUTION_SUBJECT")
    _require({"kind": "no_network"} in grant.get("conditions", []),
             "R0_OFFLINE_CONDITION")
