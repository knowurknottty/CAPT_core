"""Model round grants: one human approval for a fixed list of model calls.

A round grant rides the same approval -> grant -> reservation -> consumption
chain as Standup grants (see standup_grant.py). The human approves one frozen
manifest. The manifest names every call the round may make: its call id,
provider, model, the sha256 of the exact objective text, the sha256 of the
normalized cohort spec (or null), and a worst-case spend for the call. It also
carries a round spend ceiling and an expiry judged by the server clock.

What this module enforces:
    - only the human operator can request a grant, reserve or finalize a call;
    - a call outside the manifest, or with a different model, provider,
      objective or cohort spec, is refused before any reservation exists;
    - each call runs at most once; a call whose outcome is "failed" (the
      provider was never reached) may be reserved once more;
    - spend is counted at worst case while a call is open or its outcome is
      unknown, and at the recorded amount once it is known; a reservation that
      could push the round past its ceiling is refused;
    - expiry and revocation stop new reservations; an open reservation can
      still be finalized so lost calls are recorded, never silently dropped.

What it does not do (yet): it does not make the model-run path accept a grant
in place of a per-call approval. That needs a reviewed change to the run
admission in desktop/capt_runtime_service.py and is a separate step.
Outcome mapping mirrors Standup:
    replied, model_ran_failed          -> succeeded
    not_sent, refused_before_send      -> failed (use returned, one retry)
    lost_after_send, timeout, unknown  -> indeterminate (counted, worst cost)
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from . import commands, contracts
from .aggregates.capability import CapabilityAggregate
from .aggregates.human_approval import HumanApprovalAggregate
from .authority import AuthorityViolation

GRANT_SCHEMA = "model.round.grant.v1"
COMMITMENT_KIND = "inversion.model-round-grant.v1"
CAPABILITY_ID = "cap.model.round"
APPROVAL_OPERATION = "ModelRoundCalls"
CALL_OPERATION = "model_round.run_call"
CALL_TOOL_PREFIX = "model-round-call:"
RESERVATION_PREFIX = "model-round-call:"
EXEC_ACTOR = {"actorId": "exec-model-round", "kind": "execution_plane"}

MAX_CALLS = 48
MAX_ATTEMPTS_PER_CALL = 2
MAX_ROUND_MICRO_USD = 5_000_000          # $5.00 hard ceiling for any one round
MAX_CALL_MICRO_USD = 1_000_000           # $1.00 worst case for any one call
EXPIRY_MINUTES = (5, 720)
MAX_RESOURCE_BYTES = 16_384

_CALL = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")
_ROUND = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")
_PROVIDER = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
_MODEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_./:-]{0,127}$")
_DIGEST = re.compile(r"^(?:sha256:)?([0-9a-f]{64})$")
_USD_TAG = re.compile(r":usd=(\d{1,10})$")

OUTCOMES = {
    "replied": "succeeded",
    "model_ran_failed": "succeeded",
    "not_sent": "failed",
    "refused_before_send": "failed",
    "lost_after_send": "indeterminate",
    "timeout": "indeterminate",
    "unknown": "indeterminate",
}


def _clock() -> datetime:
    """Server time. Expiry is judged here, never from a client timestamp."""
    return datetime.now(timezone.utc)


def _fail(code: str) -> AuthorityViolation:
    return AuthorityViolation(code)


def _require_human(metadata: Dict[str, Any], code: str) -> None:
    if (metadata.get("actor") or {}).get("kind") != "human":
        raise _fail(code)


def _parse_ts(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def _fmt_ts(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _norm_digest(value: Any, code: str) -> str:
    match = _DIGEST.match(value) if isinstance(value, str) else None
    if not match:
        raise _fail(code)
    return "sha256:" + match.group(1)


def _opt_digest(value: Any, code: str) -> Optional[str]:
    return None if value is None else _norm_digest(value, code)


def _int(value: Any, low: int, high: int, code: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise _fail(code)
    return value


def _suffix(seed: str) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:20]


def text_digest(text: str) -> str:
    """The digest a manifest entry carries for an objective's exact text."""
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def _exec_meta(prefix: str, seed: str, operation: str, subject: Any,
               metadata: Dict[str, Any]) -> Dict[str, Any]:
    """Inner metadata: the human expressed intent, the execution plane acts."""
    tag = _suffix(seed)
    return commands.command(
        command_id="cmd-" + prefix + "-" + tag,
        idempotency_key="idem-" + prefix + "-" + tag,
        operation_fingerprint=commands.fingerprint(operation, subject),
        correlation_id=metadata["correlationId"],
        actor_id=EXEC_ACTOR["actorId"],
        actor_kind=EXEC_ACTOR["kind"],
        issued_at=metadata["issuedAt"],
        replay_policy="never",
    )


def freeze_binding(intent: Dict[str, Any], issued_at: str) -> Dict[str, Any]:
    """Validate a round intent and return the exact manifest Capt approves."""
    if not isinstance(intent, dict):
        raise _fail("MODEL_ROUND_INTENT_INVALID")
    round_id = intent.get("roundId")
    if not isinstance(round_id, str) or not _ROUND.match(round_id):
        raise _fail("MODEL_ROUND_ID_INVALID")
    raw = intent.get("calls")
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_CALLS:
        raise _fail("MODEL_ROUND_CALLS_INVALID")
    calls: List[Dict[str, Any]] = []
    seen = set()
    worst = 0
    for entry in raw:
        if not isinstance(entry, dict):
            raise _fail("MODEL_ROUND_CALL_INVALID")
        extra = set(entry) - {"callId", "provider", "model", "objectiveDigest",
                              "cohortSpecDigest", "maxMicroUsd"}
        if extra:
            raise _fail("MODEL_ROUND_CALL_FIELD_UNKNOWN")
        call_id = entry.get("callId")
        if not isinstance(call_id, str) or not _CALL.match(call_id):
            raise _fail("MODEL_ROUND_CALL_ID_INVALID")
        if call_id in seen:
            raise _fail("MODEL_ROUND_CALL_DUPLICATE")
        seen.add(call_id)
        provider = entry.get("provider")
        model = entry.get("model")
        if not isinstance(provider, str) or not _PROVIDER.match(provider):
            raise _fail("MODEL_ROUND_PROVIDER_INVALID")
        if not isinstance(model, str) or not _MODEL.match(model):
            raise _fail("MODEL_ROUND_MODEL_INVALID")
        cost = _int(entry.get("maxMicroUsd"), 1, MAX_CALL_MICRO_USD,
                    "MODEL_ROUND_CALL_COST_INVALID")
        worst += cost
        calls.append({
            "callId": call_id,
            "provider": provider,
            "model": model,
            "objectiveDigest": _norm_digest(entry.get("objectiveDigest"),
                                            "MODEL_ROUND_OBJECTIVE_DIGEST_INVALID"),
            "cohortSpecDigest": _opt_digest(entry.get("cohortSpecDigest"),
                                            "MODEL_ROUND_COHORT_DIGEST_INVALID"),
            "maxMicroUsd": cost,
        })
    ceiling = _int(intent.get("maxSpendMicroUsd"), 1, MAX_ROUND_MICRO_USD,
                   "MODEL_ROUND_SPEND_CEILING_INVALID")
    if worst > ceiling * MAX_ATTEMPTS_PER_CALL:
        # The ceiling may sit below the sum of worst cases (the ceiling is the
        # binding limit), but not so far below that most calls could never run.
        raise _fail("MODEL_ROUND_SPEND_CEILING_TOO_LOW")
    if max(c["maxMicroUsd"] for c in calls) > ceiling:
        raise _fail("MODEL_ROUND_SPEND_CEILING_TOO_LOW")
    minutes = _int(intent.get("expiresInMinutes"), *EXPIRY_MINUTES,
                   "MODEL_ROUND_EXPIRY_INVALID")
    return {
        "schema": GRANT_SCHEMA,
        "roundId": round_id,
        "calls": calls,
        "maxCalls": len(calls),
        "maxSpendMicroUsd": ceiling,
        "expiresAt": _fmt_ts(_parse_ts(issued_at) + timedelta(minutes=minutes)),
    }


def _summary(binding: Dict[str, Any]) -> Dict[str, Any]:
    return {k: binding[k] for k in ("roundId", "calls", "maxCalls",
                                     "maxSpendMicroUsd", "expiresAt")}


def request_model_round_grant(service: Any, intent: Dict[str, Any],
                              metadata: Dict[str, Any]) -> Dict[str, Any]:
    """Capt asks for one round. Returns the approval to decide and activate."""
    _require_human(metadata, "MODEL_ROUND_GRANT_HUMAN_ONLY")
    suffix = _suffix(metadata["idempotencyKey"])
    request_id = "approval-model-round-" + suffix
    existing = service.store.load_state(HumanApprovalAggregate.stream_id(request_id))
    if existing is not None:
        if existing.get("operation") != APPROVAL_OPERATION:
            raise _fail("MODEL_ROUND_GRANT_DOMAIN_MISMATCH")
        binding = json.loads(existing["resource"])
        fresh = freeze_binding(intent, binding["expiresAt"])
        if any(fresh[k] != binding.get(k) for k in fresh if k != "expiresAt"):
            raise _fail("MODEL_ROUND_GRANT_REPLAY_CONFLICT")
        return {"requestId": request_id, "state": existing.get("state"),
                "bindingDigest": contracts.digest(binding), "replayed": True,
                **_summary(binding)}
    binding = freeze_binding(intent, _fmt_ts(_clock()))
    resource = contracts.canonical_json(binding)
    if len(resource) > MAX_RESOURCE_BYTES:
        raise _fail("MODEL_ROUND_GRANT_TOO_LARGE")
    digest = contracts.digest(binding)
    mission = "m-model-round-" + suffix
    usd = binding["maxSpendMicroUsd"] / 1_000_000
    mission_intent = {
        "schemaVersion": "1.0.0",
        "missionId": mission,
        "taskId": mission + "-task-1",
        "requestId": request_id,
        "objective": "Model round %s: %d calls, at most $%.2f"
                     % (binding["roundId"], binding["maxCalls"], usd),
        "scope": {"kind": "tool",
                  "toolIds": [CALL_TOOL_PREFIX + c["callId"] for c in binding["calls"]]},
        "requiresApproval": True,
        "requestedCapability": CAPABILITY_ID,
        "resource": resource,
        "operation": APPROVAL_OPERATION,
        "operations": [CALL_OPERATION],
        "consequential": True,
        "capabilitySubject": dict(EXEC_ACTOR),
        "capabilityConditions": [
            {"kind": "requires_approval", "approverRole": "human_operator"},
        ],
        "capabilityMaxUses": binding["maxCalls"] * MAX_ATTEMPTS_PER_CALL,
        "riskClassification": "medium",
        "policyReason": (
            "Capt authorizes only the listed model calls, each with its exact model, "
            "provider and objective, within the round spend ceiling and before the "
            "expiry shown."
        ),
        "expiresAt": binding["expiresAt"],
        "remainingUses": 1,
        "correlationId": metadata["correlationId"],
        "externalCommitments": [
            {"kind": COMMITMENT_KIND, "digest": digest, "reference": request_id}],
    }
    service.create_mission_with_approval(mission_intent, metadata)
    return {"requestId": request_id, "state": "requested", "bindingDigest": digest,
            "replayed": False, **_summary(binding)}


def load_grant(store: Any, grant_id: str) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Return (grant state, binding), refusing anything that is not intact."""
    if not isinstance(grant_id, str) or not grant_id:
        raise _fail("MODEL_ROUND_GRANT_ID_REQUIRED")
    grant = store.require_state(CapabilityAggregate.stream_id(grant_id))
    if grant.get("capabilityId") != CAPABILITY_ID:
        raise _fail("MODEL_ROUND_GRANT_DOMAIN_MISMATCH")
    approval = store.require_state(
        HumanApprovalAggregate.stream_id(str(grant.get("approvalRequestId") or "")))
    if approval.get("operation") != APPROVAL_OPERATION:
        raise _fail("MODEL_ROUND_GRANT_DOMAIN_MISMATCH")
    try:
        binding = json.loads(approval.get("resource") or "")
    except (TypeError, ValueError):
        raise _fail("MODEL_ROUND_GRANT_BINDING_TAMPERED") from None
    if not isinstance(binding, dict) or binding.get("schema") != GRANT_SCHEMA:
        raise _fail("MODEL_ROUND_GRANT_BINDING_TAMPERED")
    digest = contracts.digest(binding)
    for holder in (approval, grant):
        found = [c for c in (holder.get("externalCommitments") or [])
                 if c.get("kind") == COMMITMENT_KIND]
        if len(found) != 1 or found[0].get("digest") != digest:
            raise _fail("MODEL_ROUND_GRANT_BINDING_TAMPERED")
    expected = [CALL_TOOL_PREFIX + c["callId"] for c in binding.get("calls") or []]
    scope = grant.get("scope") or {}
    if scope.get("kind") != "tool" or scope.get("toolIds") != expected:
        raise _fail("MODEL_ROUND_GRANT_BINDING_TAMPERED")
    return grant, binding


def _call_of(reservation_id: str) -> Optional[str]:
    if not reservation_id.startswith(RESERVATION_PREFIX):
        return None
    return reservation_id[len(RESERVATION_PREFIX):].split(":", 1)[0]


def usage(grant: Dict[str, Any], binding: Dict[str, Any]) -> Dict[str, Any]:
    """Per call: attempts open/counted/returned, and spend counted so far."""
    entries = {c["callId"]: c for c in binding["calls"]}
    finals = {c["reservationId"]: c for c in grant.get("consumptions") or []}
    per_call = {cid: {"open": 0, "counted": 0, "returned": 0, "spentMicroUsd": 0,
                      "spendKnown": True} for cid in entries}
    for res in grant.get("reservations") or []:
        cid = _call_of(res["reservationId"])
        if cid not in per_call:
            continue
        row = per_call[cid]
        worst = entries[cid]["maxMicroUsd"]
        done = finals.get(res["reservationId"])
        if res["state"] == "open" or done is None:
            row["open"] += 1
            row["spentMicroUsd"] += worst
            row["spendKnown"] = False
        elif done["outcome"] == "failed":
            row["returned"] += 1
        else:
            row["counted"] += 1
            tag = _USD_TAG.search(done.get("sideEffectIdentity") or "")
            if done["outcome"] == "succeeded" and tag:
                row["spentMicroUsd"] += int(tag.group(1))
            else:  # indeterminate, or no recorded amount: assume the worst case
                row["spentMicroUsd"] += worst
                row["spendKnown"] = False
    return per_call


def grant_status(store: Any, grant_id: str, now: Optional[str] = None) -> Dict[str, Any]:
    grant, binding = load_grant(store, grant_id)
    now = now or _fmt_ts(_clock())
    calls = usage(grant, binding)
    spent = sum(c["spentMicroUsd"] for c in calls.values())
    finished = sum(1 for c in calls.values() if c["counted"] > 0)
    if grant.get("revocation") is not None:
        state = "revoked"
    elif now > grant["validUntil"]:
        state = "expired"
    elif finished >= binding["maxCalls"]:
        state = "spent"
    else:
        state = "active"
    return {
        "grantId": grant["grantId"],
        "leaseId": (grant.get("lease") or {}).get("leaseId"),
        "state": state,
        "roundId": binding["roundId"],
        "maxCalls": binding["maxCalls"],
        "maxSpendMicroUsd": binding["maxSpendMicroUsd"],
        "spentMicroUsd": spent,
        "spendKnown": all(c["spendKnown"] for c in calls.values()),
        "callsFinished": finished,
        "callsInFlight": sum(c["open"] for c in calls.values()),
        "expiresAt": grant["validUntil"],
        "calls": calls,
    }


def reserve_round_call(service: Any, payload: Dict[str, Any],
                       metadata: Dict[str, Any]) -> Dict[str, Any]:
    """Reserve one listed call before it is dispatched to its provider."""
    _require_human(metadata, "MODEL_ROUND_CALL_HUMAN_ONLY")
    if not isinstance(payload, dict):
        raise _fail("MODEL_ROUND_CALL_PAYLOAD_INVALID")
    grant_id = payload.get("grantId")
    grant, binding = load_grant(service.store, grant_id)
    if grant.get("revocation") is not None:
        raise _fail("MODEL_ROUND_GRANT_REVOKED")
    if _fmt_ts(_clock()) > grant["validUntil"]:
        raise _fail("MODEL_ROUND_GRANT_EXPIRED")
    call_id = payload.get("callId")
    if not isinstance(call_id, str) or not _CALL.match(call_id):
        raise _fail("MODEL_ROUND_CALL_ID_INVALID")
    entry = next((c for c in binding["calls"] if c["callId"] == call_id), None)
    if entry is None:
        raise _fail("MODEL_ROUND_CALL_NOT_IN_GRANT")
    if payload.get("provider") != entry["provider"] or payload.get("model") != entry["model"]:
        raise _fail("MODEL_ROUND_CALL_MODEL_CHANGED")
    if _norm_digest(payload.get("objectiveDigest"),
                    "MODEL_ROUND_OBJECTIVE_DIGEST_INVALID") != entry["objectiveDigest"]:
        raise _fail("MODEL_ROUND_CALL_OBJECTIVE_CHANGED")
    if _opt_digest(payload.get("cohortSpecDigest"),
                   "MODEL_ROUND_COHORT_DIGEST_INVALID") != entry["cohortSpecDigest"]:
        raise _fail("MODEL_ROUND_CALL_COHORT_CHANGED")
    attempt = _int(payload.get("attempt", 1), 1, MAX_ATTEMPTS_PER_CALL,
                   "MODEL_ROUND_CALL_ATTEMPT_INVALID")
    reservation_id = RESERVATION_PREFIX + call_id + ":" + str(attempt)
    subject = {"grantId": grant_id, "callId": call_id, "attempt": attempt,
               "objectiveDigest": entry["objectiveDigest"]}
    fingerprint = commands.fingerprint(CALL_OPERATION, subject)
    prior = next((r for r in grant.get("reservations") or []
                  if r["reservationId"] == reservation_id), None)
    if prior is not None:
        if prior["operationFingerprint"] != fingerprint:
            raise _fail("MODEL_ROUND_CALL_CONFLICT")
        return {"grantId": grant_id, "reservationId": reservation_id,
                "leaseId": prior["leaseId"], "callId": call_id, "attempt": attempt,
                "state": prior["state"], "expiresAt": grant["validUntil"],
                "replayed": True}
    calls = usage(grant, binding)
    mine = calls[call_id]
    if mine["open"] or mine["counted"]:
        raise _fail("MODEL_ROUND_CALL_ALREADY_USED")
    if attempt != mine["returned"] + 1:
        raise _fail("MODEL_ROUND_CALL_ATTEMPT_OUT_OF_ORDER")
    spent = sum(c["spentMicroUsd"] for c in calls.values())
    if spent + entry["maxMicroUsd"] > binding["maxSpendMicroUsd"]:
        raise _fail("MODEL_ROUND_SPEND_CEILING_REACHED")
    reservation = {
        "schemaVersion": "1.0.0",
        "reservationId": reservation_id,
        "leaseId": str((grant.get("lease") or {}).get("leaseId") or ""),
        "operation": CALL_OPERATION,
        "operationFingerprint": fingerprint,
        "idempotencyKey": reservation_id,
        "state": "open",
        "reservedAt": metadata["issuedAt"],
    }
    service.reserve_use(
        grant_id, reservation,
        _exec_meta("model-round-reserve", grant_id + "|" + reservation_id,
                   "reserve_use", subject, metadata),
    )
    return {"grantId": grant_id, "reservationId": reservation_id,
            "leaseId": reservation["leaseId"], "callId": call_id, "attempt": attempt,
            "state": "open", "expiresAt": grant["validUntil"], "replayed": False}


def finalize_round_call(service: Any, payload: Dict[str, Any],
                        metadata: Dict[str, Any]) -> Dict[str, Any]:
    """Record how one reserved call ended. Never schedules a retry."""
    _require_human(metadata, "MODEL_ROUND_CALL_HUMAN_ONLY")
    if not isinstance(payload, dict):
        raise _fail("MODEL_ROUND_CALL_PAYLOAD_INVALID")
    grant_id = payload.get("grantId")
    grant, binding = load_grant(service.store, grant_id)
    reservation_id = payload.get("reservationId")
    if not isinstance(reservation_id, str) or _call_of(reservation_id) is None:
        raise _fail("MODEL_ROUND_CALL_RESERVATION_INVALID")
    found = next((r for r in grant.get("reservations") or []
                  if r["reservationId"] == reservation_id), None)
    if found is None:
        raise _fail("MODEL_ROUND_CALL_RESERVATION_UNKNOWN")
    phase = payload.get("outcome")
    if phase not in OUTCOMES:
        raise _fail("MODEL_ROUND_CALL_OUTCOME_INVALID")
    outcome = OUTCOMES[phase]
    if found["state"] != "open":
        done = next((c for c in grant.get("consumptions") or []
                     if c["reservationId"] == reservation_id), None)
        if done is None or done["outcome"] != outcome:
            raise _fail("MODEL_ROUND_CALL_ALREADY_FINALIZED")
        return {"grantId": grant_id, "reservationId": reservation_id,
                "outcome": outcome, "phase": phase, "replayed": True}
    entry = next(c for c in binding["calls"] if c["callId"] == _call_of(reservation_id))
    cost = payload.get("actualMicroUsd")
    if outcome == "succeeded":
        cost = _int(cost, 0, MAX_CALL_MICRO_USD, "MODEL_ROUND_CALL_COST_REQUIRED")
    elif cost is not None:
        raise _fail("MODEL_ROUND_CALL_COST_UNEXPECTED")
    run_id = payload.get("driverRunId")
    if run_id is not None and (not isinstance(run_id, str)
                               or not re.match(r"^dr-model-[0-9a-f]{24}$", run_id)):
        raise _fail("MODEL_ROUND_CALL_RUN_ID_INVALID")
    identity = "model-round:" + reservation_id[len(RESERVATION_PREFIX):] + ":" + phase
    if run_id:
        identity += ":" + run_id
    if cost is not None:
        identity += ":usd=" + str(cost)
    consumption = {
        "schemaVersion": "1.0.0",
        "consumptionId": "model-round-use:" + _suffix(grant_id + "|" + reservation_id),
        "reservationId": reservation_id,
        "leaseId": found["leaseId"],
        "outcome": outcome,
        "sideEffectIdentity": identity,
        "finalizedAt": metadata["issuedAt"],
    }
    service.finalize_use(
        grant_id, consumption,
        _exec_meta("model-round-finalize", grant_id + "|" + reservation_id,
                   "finalize_use", {"reservationId": reservation_id, "outcome": outcome},
                   metadata),
    )
    over = cost is not None and cost > entry["maxMicroUsd"]
    return {"grantId": grant_id, "reservationId": reservation_id, "outcome": outcome,
            "phase": phase, "replayed": False, "overCallEstimate": over}
