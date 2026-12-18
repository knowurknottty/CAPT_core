"""Standup turn grants: Capt's one-click authorization for live agent turns.

Standup (the crew coordination app) may start a turn in another agent only
inside a grant that the human operator approved. This module maps that grant
onto CAPT's existing authority chain so Standup keeps no ledger of its own:

    request_standup_grant      -> a small mission whose one HumanApprovalRequest
                                  (operation StandupTurns) carries the boundary
    submit_approval_decision   -> existing human decision
    activate_approved_capability -> existing grant + lease, maxUses = turn budget,
                                  validUntil = the grant's expiry
    reserve_standup_turn       -> CapabilityReservation before each pushed turn
    finalize_standup_turn      -> CapabilityConsumptionRecord after it
    revoke_capability          -> existing "Stop meeting"

The grant's scope is a ToolScope whose toolIds are ``standup-seat:<seat>``.
Topic, mode, per-seat limit and (for a direct send) the message digest live in
the approval's ``resource`` as canonical JSON, bound by an external commitment
(digest of that JSON) that CAPT copies from the approval onto the grant. Any mismatch
between those three is treated as tampering and refuses the turn.

Outcome mapping (never retried automatically; an indeterminate use is counted):

    replied                       -> succeeded
    seat_failed  modelRan=yes     -> succeeded   (the turn ran and may have cost)
    seat_failed  modelRan=no      -> failed      (use returned)
    denied / not_sent             -> failed      (use returned)
    acknowledged_no_reply         -> indeterminate
    seat_failed  modelRan=unknown -> indeterminate
    timeout / unknown             -> indeterminate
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

GRANT_SCHEMA = "standup.grant.v1"
COMMITMENT_KIND = "inversion.standup-grant.v1"
CAPABILITY_ID = "cap.standup.turns"
APPROVAL_OPERATION = "StandupTurns"
TURN_OPERATION = "standup.push_turn"
SEAT_TOOL_PREFIX = "standup-seat:"
RESERVATION_PREFIX = "standup-turn:"
EXEC_ACTOR = {"actorId": "exec-standup", "kind": "execution_plane"}

MODES = ("meeting", "direct")
MAX_PARTICIPANTS = 16
MAX_TOPIC = 160
MAX_TURNS = 500
# Meeting windows run up to four hours; a direct send only needs long enough
# for every ticked seat to answer once (measured local worst case 61 s under
# four-way contention, see Standup TIMEOUTS.md), so ten minutes is ample and
# thirty is the ceiling.
MEETING_MINUTES = (1, 240)
DIRECT_MINUTES = (1, 30)

_SEAT = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
_OFFER = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_DIGEST = re.compile(r"^(?:sha256:)?([0-9a-f]{64})$")

OUTCOMES = {
    "replied": "succeeded",
    "seat_failed_model_ran": "succeeded",
    "seat_failed_model_not_run": "failed",
    "denied": "failed",
    "not_sent": "failed",
    "acknowledged_no_reply": "indeterminate",
    "seat_failed_model_unknown": "indeterminate",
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


def _int(value: Any, low: int, high: int, code: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise _fail(code)
    return value


def _suffix(seed: str) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:20]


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


# -- request -----------------------------------------------------------------


def freeze_binding(intent: Dict[str, Any], issued_at: str) -> Dict[str, Any]:
    """Validate a grant intent and return the exact binding Capt approves."""
    if not isinstance(intent, dict):
        raise _fail("STANDUP_GRANT_INTENT_INVALID")
    mode = intent.get("mode")
    if mode not in MODES:
        raise _fail("STANDUP_GRANT_MODE_INVALID")

    raw = intent.get("participants")
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_PARTICIPANTS:
        raise _fail("STANDUP_GRANT_PARTICIPANTS_INVALID")
    participants: List[str] = []
    for seat in raw:
        if not isinstance(seat, str) or not _SEAT.match(seat):
            raise _fail("STANDUP_GRANT_SEAT_INVALID")
        if seat in participants:
            raise _fail("STANDUP_GRANT_SEAT_DUPLICATE")
        participants.append(seat)

    topic = intent.get("topic")
    if not isinstance(topic, str) or not topic.strip() or len(topic) > MAX_TOPIC:
        raise _fail("STANDUP_GRANT_TOPIC_INVALID")
    if any(ord(ch) < 32 for ch in topic):
        raise _fail("STANDUP_GRANT_TOPIC_INVALID")

    low, high = MEETING_MINUTES if mode == "meeting" else DIRECT_MINUTES
    minutes = _int(intent.get("expiresInMinutes"), low, high, "STANDUP_GRANT_EXPIRY_INVALID")
    max_turns = _int(intent.get("maxTurns"), 1, MAX_TURNS, "STANDUP_GRANT_MAX_TURNS_INVALID")
    per_seat = _int(intent.get("maxTurnsPerSeat"), 1, max_turns,
                    "STANDUP_GRANT_PER_SEAT_INVALID")

    text_digest: Optional[str] = None
    if mode == "direct":
        # Send now: one turn per ticked seat, for exactly the message Capt saw.
        if max_turns != len(participants) or per_seat != 1:
            raise _fail("STANDUP_DIRECT_BUDGET_MISMATCH")
        text_digest = _norm_digest(intent.get("textDigest"), "STANDUP_DIRECT_TEXT_DIGEST_REQUIRED")
    elif intent.get("textDigest") is not None:
        raise _fail("STANDUP_MEETING_TEXT_DIGEST_FORBIDDEN")

    expires_at = _fmt_ts(_parse_ts(issued_at) + timedelta(minutes=minutes))
    return {
        "schema": GRANT_SCHEMA,
        "mode": mode,
        "participants": participants,
        "topic": topic.strip(),
        "maxTurns": max_turns,
        "maxTurnsPerSeat": per_seat,
        "textDigest": text_digest,
        "expiresAt": expires_at,
    }


def request_standup_grant(service: Any, intent: Dict[str, Any],
                          metadata: Dict[str, Any]) -> Dict[str, Any]:
    """Capt asks for a grant. Returns the approval to decide and activate."""
    _require_human(metadata, "STANDUP_GRANT_HUMAN_ONLY")
    suffix = _suffix(metadata["idempotencyKey"])
    request_id = "approval-standup-" + suffix
    existing = service.store.load_state(HumanApprovalAggregate.stream_id(request_id))
    if existing is not None:
        # Replay of the same press: answer with the boundary already recorded,
        # never a re-derived one (its expiry would drift with the clock).
        if existing.get("operation") != APPROVAL_OPERATION:
            raise _fail("STANDUP_GRANT_DOMAIN_MISMATCH")
        binding = json.loads(existing["resource"])
        fresh = freeze_binding(intent, binding["expiresAt"])
        if any(fresh[k] != binding.get(k) for k in fresh if k != "expiresAt"):
            raise _fail("STANDUP_GRANT_REPLAY_CONFLICT")
        return {"requestId": request_id, "state": existing.get("state"),
                "bindingDigest": contracts.digest(binding), "replayed": True,
                **{k: binding[k] for k in ("mode", "participants", "topic", "maxTurns",
                                           "maxTurnsPerSeat", "textDigest", "expiresAt")}}
    binding = freeze_binding(intent, _fmt_ts(_clock()))
    resource = contracts.canonical_json(binding)
    if len(resource) > 1024:
        raise _fail("STANDUP_GRANT_TOO_LARGE")
    digest = contracts.digest(binding)

    mission = "m-standup-" + suffix
    commitment = {"kind": COMMITMENT_KIND, "digest": digest, "reference": request_id}
    # A grant is a small CAPT mission of its own: the mission records that Capt
    # opened a meeting or a send, and its one approval carries the boundary.
    mission_intent = {
        "schemaVersion": "1.0.0",
        "missionId": mission,
        "taskId": mission + "-task-1",
        "requestId": request_id,
        "objective": ("Standup meeting: " if binding["mode"] == "meeting"
                      else "Standup send now: ") + binding["topic"],
        "scope": {"kind": "tool",
                  "toolIds": [SEAT_TOOL_PREFIX + seat for seat in binding["participants"]]},
        "requiresApproval": True,
        "requestedCapability": CAPABILITY_ID,
        "resource": resource,
        "operation": APPROVAL_OPERATION,
        "operations": [TURN_OPERATION],
        "consequential": True,
        "capabilitySubject": dict(EXEC_ACTOR),
        "capabilityConditions": [
            {"kind": "requires_approval", "approverRole": "human_operator"},
        ],
        "capabilityMaxUses": binding["maxTurns"],
        "riskClassification": "medium",
        "policyReason": (
            "Capt authorizes Standup to start live turns only in the listed seats, "
            "within the turn budget and before the expiry shown."
        ),
        "expiresAt": binding["expiresAt"],
        "remainingUses": 1,
        "correlationId": metadata["correlationId"],
        "externalCommitments": [commitment],
    }
    service.create_mission_with_approval(mission_intent, metadata)
    return {
        "requestId": request_id,
        "state": "requested",
        "bindingDigest": digest,
        "replayed": False,
        **{k: binding[k] for k in ("mode", "participants", "topic", "maxTurns",
                                   "maxTurnsPerSeat", "textDigest", "expiresAt")},
    }


# -- reading a grant back -----------------------------------------------------


def load_grant(store: Any, grant_id: str) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Return (grant state, binding), refusing anything that is not intact."""
    if not isinstance(grant_id, str) or not grant_id:
        raise _fail("STANDUP_GRANT_ID_REQUIRED")
    grant = store.require_state(CapabilityAggregate.stream_id(grant_id))
    if grant.get("capabilityId") != CAPABILITY_ID:
        raise _fail("STANDUP_GRANT_DOMAIN_MISMATCH")
    approval = store.require_state(
        HumanApprovalAggregate.stream_id(str(grant.get("approvalRequestId") or "")))
    if approval.get("operation") != APPROVAL_OPERATION:
        raise _fail("STANDUP_GRANT_DOMAIN_MISMATCH")
    try:
        binding = json.loads(approval.get("resource") or "")
    except (TypeError, ValueError):
        raise _fail("STANDUP_GRANT_BINDING_TAMPERED") from None
    if not isinstance(binding, dict) or binding.get("schema") != GRANT_SCHEMA:
        raise _fail("STANDUP_GRANT_BINDING_TAMPERED")
    digest = contracts.digest(binding)
    for holder in (approval, grant):
        commitments = [c for c in (holder.get("externalCommitments") or [])
                       if c.get("kind") == COMMITMENT_KIND]
        if len(commitments) != 1 or commitments[0].get("digest") != digest:
            raise _fail("STANDUP_GRANT_BINDING_TAMPERED")
    expected_tools = [SEAT_TOOL_PREFIX + seat for seat in binding.get("participants") or []]
    scope = grant.get("scope") or {}
    if scope.get("kind") != "tool" or scope.get("toolIds") != expected_tools:
        raise _fail("STANDUP_GRANT_BINDING_TAMPERED")
    return grant, binding


def _seat_of(reservation_id: str) -> Optional[str]:
    if not reservation_id.startswith(RESERVATION_PREFIX):
        return None
    return reservation_id[len(RESERVATION_PREFIX):].split(":", 1)[0]


def usage(grant: Dict[str, Any], binding: Dict[str, Any]) -> Dict[str, Any]:
    """Turns per seat that are open, counted, or returned."""
    outcomes = {c["reservationId"]: c["outcome"] for c in grant.get("consumptions") or []}
    per_seat = {seat: {"open": 0, "counted": 0, "returned": 0}
                for seat in binding["participants"]}
    for res in grant.get("reservations") or []:
        seat = _seat_of(res["reservationId"])
        if seat not in per_seat:
            continue
        if res["state"] == "open":
            per_seat[seat]["open"] += 1
        elif outcomes.get(res["reservationId"]) == "failed":
            per_seat[seat]["returned"] += 1
        else:  # succeeded, or indeterminate awaiting reconciliation
            per_seat[seat]["counted"] += 1
    return per_seat


def grant_status(store: Any, grant_id: str, now: Optional[str] = None) -> Dict[str, Any]:
    grant, binding = load_grant(store, grant_id)
    now = now or _fmt_ts(_clock())
    lease = grant.get("lease") or {}
    seats = usage(grant, binding)
    in_flight = sum(s["open"] for s in seats.values())
    counted = sum(s["counted"] for s in seats.values())
    if grant.get("revocation") is not None:
        state = "revoked"
    elif now > grant["validUntil"]:
        state = "expired"
    elif counted >= binding["maxTurns"]:
        state = "spent"
    else:
        state = "active"
    return {
        "grantId": grant["grantId"],
        "leaseId": lease.get("leaseId"),
        "state": state,
        "mode": binding["mode"],
        "participants": binding["participants"],
        "topic": binding["topic"],
        "maxTurns": binding["maxTurns"],
        "maxTurnsPerSeat": binding["maxTurnsPerSeat"],
        "textDigest": binding["textDigest"],
        "expiresAt": grant["validUntil"],
        "turnsCounted": counted,
        "turnsInFlight": in_flight,
        "seats": seats,
    }


# -- reserve / finalize -------------------------------------------------------


def reserve_standup_turn(service: Any, payload: Dict[str, Any],
                         metadata: Dict[str, Any]) -> Dict[str, Any]:
    """Reserve one turn for one seat before Standup pushes the offer."""
    _require_human(metadata, "STANDUP_TURN_HUMAN_ONLY")
    if not isinstance(payload, dict):
        raise _fail("STANDUP_TURN_PAYLOAD_INVALID")
    grant_id = payload.get("grantId")
    grant, binding = load_grant(service.store, grant_id)
    if _fmt_ts(_clock()) > grant["validUntil"]:
        raise _fail("STANDUP_GRANT_EXPIRED")
    seat = payload.get("seatId")
    offer_id = payload.get("offerId")
    if not isinstance(seat, str) or not _SEAT.match(seat):
        raise _fail("STANDUP_TURN_SEAT_INVALID")
    if not isinstance(offer_id, str) or not _OFFER.match(offer_id):
        raise _fail("STANDUP_TURN_OFFER_INVALID")
    offer_digest = _norm_digest(payload.get("offerDigest"), "STANDUP_TURN_OFFER_DIGEST_INVALID")
    if seat not in binding["participants"]:
        # Excluded seats get nothing: refused before any reservation exists.
        raise _fail("STANDUP_TURN_SEAT_NOT_IN_GRANT")
    if binding["mode"] == "direct":
        text = _norm_digest(payload.get("textDigest"), "STANDUP_DIRECT_TEXT_DIGEST_REQUIRED")
        if text != binding["textDigest"]:
            raise _fail("STANDUP_DIRECT_TEXT_CHANGED")

    reservation_id = RESERVATION_PREFIX + seat + ":" + offer_id
    subject = {"grantId": grant_id, "seatId": seat, "offerId": offer_id,
               "offerDigest": offer_digest}
    fingerprint = commands.fingerprint(TURN_OPERATION, subject)
    lease = grant.get("lease") or {}
    prior = next((r for r in grant.get("reservations") or []
                  if r["reservationId"] == reservation_id), None)
    if prior is not None:
        # A replay of the same reserve is answered from the ledger; the same
        # offer id carrying different content is refused, never re-reserved.
        if prior["operationFingerprint"] != fingerprint:
            raise _fail("STANDUP_TURN_OFFER_CONFLICT")
        return {"grantId": grant_id, "reservationId": reservation_id,
                "leaseId": prior["leaseId"], "seatId": seat, "offerId": offer_id,
                "state": prior["state"], "expiresAt": grant["validUntil"],
                "replayed": True}

    seats = usage(grant, binding)
    mine = seats[seat]
    if mine["open"] + mine["counted"] >= binding["maxTurnsPerSeat"]:
        raise _fail("STANDUP_TURN_SEAT_BUDGET_SPENT")
    # check_lease counts only finalized uses; an open reservation must also
    # hold its place, or parallel pushes could overrun the approved budget.
    if sum(s["open"] + s["counted"] for s in seats.values()) >= binding["maxTurns"]:
        raise _fail("STANDUP_TURN_BUDGET_SPENT")

    reservation = {
        "schemaVersion": "1.0.0",
        "reservationId": reservation_id,
        "leaseId": str(lease.get("leaseId") or ""),
        "operation": TURN_OPERATION,
        "operationFingerprint": fingerprint,
        "idempotencyKey": reservation_id,
        "state": "open",
        "reservedAt": metadata["issuedAt"],
    }
    service.reserve_use(
        grant_id, reservation,
        _exec_meta("standup-reserve", grant_id + "|" + reservation_id,
                   "reserve_use", subject, metadata),
    )
    return {"grantId": grant_id, "reservationId": reservation_id,
            "leaseId": reservation["leaseId"], "seatId": seat, "offerId": offer_id,
            "state": "open", "expiresAt": grant["validUntil"], "replayed": False}


def finalize_standup_turn(service: Any, payload: Dict[str, Any],
                          metadata: Dict[str, Any]) -> Dict[str, Any]:
    """Record how one pushed turn ended. Never schedules a retry."""
    _require_human(metadata, "STANDUP_TURN_HUMAN_ONLY")
    if not isinstance(payload, dict):
        raise _fail("STANDUP_TURN_PAYLOAD_INVALID")
    grant_id = payload.get("grantId")
    grant, _binding = load_grant(service.store, grant_id)
    reservation_id = payload.get("reservationId")
    if not isinstance(reservation_id, str) or _seat_of(reservation_id) is None:
        raise _fail("STANDUP_TURN_RESERVATION_INVALID")
    found = next((r for r in grant.get("reservations") or []
                  if r["reservationId"] == reservation_id), None)
    if found is None:
        raise _fail("STANDUP_TURN_RESERVATION_UNKNOWN")
    phase = payload.get("outcome")
    if phase not in OUTCOMES:
        raise _fail("STANDUP_TURN_OUTCOME_INVALID")
    outcome = OUTCOMES[phase]
    if found["state"] != "open":
        # Late or repeated evidence never rewrites a settled turn.
        done = next((c for c in grant.get("consumptions") or []
                     if c["reservationId"] == reservation_id), None)
        if done is None or done["outcome"] != outcome:
            raise _fail("STANDUP_TURN_ALREADY_FINALIZED")
        return {"grantId": grant_id, "reservationId": reservation_id,
                "outcome": outcome, "phase": phase, "replayed": True}
    reply_id = payload.get("replyId")
    if reply_id is not None and (not isinstance(reply_id, str) or not _OFFER.match(reply_id)):
        raise _fail("STANDUP_TURN_REPLY_ID_INVALID")
    identity = "standup:" + reservation_id[len(RESERVATION_PREFIX):] + ":" + phase
    if reply_id:
        identity += ":" + reply_id

    consumption = {
        "schemaVersion": "1.0.0",
        "consumptionId": "standup-use:" + _suffix(grant_id + "|" + reservation_id),
        "reservationId": reservation_id,
        "leaseId": found["leaseId"],
        "outcome": outcome,
        "sideEffectIdentity": identity,
        "finalizedAt": metadata["issuedAt"],
    }
    service.finalize_use(
        grant_id, consumption,
        _exec_meta("standup-finalize", grant_id + "|" + reservation_id,
                   "finalize_use", {"reservationId": reservation_id, "outcome": outcome},
                   metadata),
    )
    return {"grantId": grant_id, "reservationId": reservation_id,
            "outcome": outcome, "phase": phase, "replayed": False}
