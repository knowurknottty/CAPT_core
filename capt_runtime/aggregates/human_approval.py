"""Human approval aggregate (M1 governed operator actions, ADR-DT-M1-001).

A HumanApprovalRequest is raised by the execution plane / governance kernel
before a consequential action. A human operator decides (approve / deny).
The aggregate enforces:

* idempotent decisions keyed by the decision's idempotencyKey;
* expiry: a request past `expiresAt` cannot be approved (deny still allowed
  for audit, but approval is refused as `expired`);
* operator binding: the deciding operator must be present in the decision
  (the service layer confirms it matches the authenticated session);
* terminal state: once decided (approved/denied) or expired, no further
  decision is accepted.

This aggregate owns ONLY approval state. It never mutates missions, tasks,
DriverRuns, capabilities, evidence, or verification. Those remain owned by
their respective aggregates and the RuntimeService command path.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, FrozenSet

from ..errors import AuthorityViolation, IllegalTransition

KIND = "human_approval"

APPROVAL_TERMINAL: FrozenSet[str] = frozenset({"denied", "expired", "consumed", "revoked"})

APPROVAL_TRANSITIONS: Dict[str, FrozenSet[str]] = {
    "requested": frozenset({"approved", "denied", "expired"}),
    "approved": frozenset({"consumed", "expired", "revoked"}),
    "denied": frozenset(),
    "expired": frozenset(),
    "consumed": frozenset(),
    "revoked": frozenset(),
}


def _parse_rfc3339(value):
    """Parse an RFC3339 timestamp to an aware datetime.

    Accepts the contract's Timestamp form (UTC ``Z``, optional fractional
    seconds) and any other ISO-8601 form ``datetime.fromisoformat`` accepts,
    including numeric offsets. Naive values are read as UTC. Returns None
    when the value is not a parseable timestamp string.
    """
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def approval_expired(now, expires_at):
    """Chronological expiry: expired at or after ``expires_at``.

    Expired at the equality instant, matching the projection's
    ``raw_delta <= 0`` (``_derive_expiry``). Unparseable or missing input
    fails closed (treated as expired) so a malformed timestamp can never
    approve or consume authority.
    """
    current = _parse_rfc3339(now)
    deadline = _parse_rfc3339(expires_at)
    if current is None or deadline is None:
        return True
    return current >= deadline


def timestamp_after(a, b):
    """True iff ``a`` is strictly after ``b`` chronologically.

    Unparseable or missing input fails closed (treated as after) so a
    malformed timestamp can never widen authority: a grant that cannot
    prove it does not outlive the approval is refused, and a grant
    that cannot prove it was issued after the decision is refused.
    """
    first = _parse_rfc3339(a)
    second = _parse_rfc3339(b)
    if first is None or second is None:
        return True
    return first > second


class HumanApprovalAggregate(object):
    """Owns a single bounded approval request and its operator decision."""

    KIND = "human_approval"
    OWNED_FIELDS = frozenset(
        {
            "human_approval.state",
            "human_approval.operations",
            "human_approval.decision",
            "human_approval.operatorId",
            "human_approval.decidedAt",
            "human_approval.note",
            "human_approval.decidedIdempotencyKeys",
            "human_approval.remainingUses",
            "human_approval.consumedAt",
            "human_approval.consumedBy",
            "human_approval.revocation",
        }
    )
    REFERENCE_FIELDS = frozenset({"requestId", "missionId", "taskId", "externalCommitments"})

    @staticmethod
    def stream_id(request_id: str) -> str:
        return "human_approval-" + request_id

    @staticmethod
    def create(request: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "requestId": request["requestId"],
            "missionId": request["missionId"],
            "taskId": request["taskId"],
            "requestedCapability": request["requestedCapability"],
            "resource": request["resource"],
            "operation": request["operation"],
            "operations": list(request.get("operations") or []),
            "capabilitySubject": request.get("capabilitySubject"),
            "capabilityConditions": list(request.get("capabilityConditions") or []),
            "capabilityMaxUses": request.get("capabilityMaxUses"),
            "scope": request.get("scope", {}),
            "riskClassification": request["riskClassification"],
            "policyReason": request["policyReason"],
            "requestedBy": request["requestedBy"],
            "expiresAt": request["expiresAt"],
            "remainingUses": request.get("remainingUses"),
            "correlationId": request["correlationId"],
            "createdAt": request["createdAt"],
            "promptAssemblyDigest": request.get("promptAssemblyDigest"),
            "externalCommitments": list(request.get("externalCommitments") or []),
            "state": "requested",
            "decision": None,
            "operatorId": None,
            "decidedAt": None,
            "note": None,
            "decidedIdempotencyKeys": [],
            "consumedAt": None,
            "consumedBy": None,
            "revocation": None,
        }

    @staticmethod
    def decide(
        state: Dict[str, Any],
        decision: Dict[str, Any],
        now: str,
    ) -> Dict[str, Any]:
        """Apply an operator decision.

        `now` is the decision timestamp (RFC3339); expiry is compared
        chronologically (parsed aware datetimes, expired at or after
        `expiresAt`), matching the projection's `raw_delta <= 0`.
        Idempotent replay (same idempotencyKey) returns state unchanged.
        """
        current = state["state"]
        idek = decision["idempotencyKey"]
        # Idempotent replay: same decision already applied -> no new event.
        if idek in state["decidedIdempotencyKeys"]:
            return state

        if current != "requested":
            raise IllegalTransition(
                "approval %s cannot be decided from %s" % (state["requestId"], current),
                current,
                decision["decision"],
            )

        decision_value = decision["decision"]
        if decision_value == "approve":
            if approval_expired(now, state["expiresAt"]):
                raise AuthorityViolation(
                    "approval %s expired at %s; approval refused"
                    % (state["requestId"], state["expiresAt"])
                )

        if not decision.get("operatorId"):
            raise AuthorityViolation(
                "approval %s decision missing operatorId" % state["requestId"]
            )

        nxt = dict(state)
        nxt["state"] = "approved" if decision_value == "approve" else "denied"
        nxt["decision"] = decision_value
        nxt["operatorId"] = decision["operatorId"]
        nxt["decidedAt"] = decision["decidedAt"]
        nxt["note"] = decision.get("note")
        keys = list(nxt["decidedIdempotencyKeys"])
        if idek not in keys:
            keys.append(idek)
        nxt["decidedIdempotencyKeys"] = keys
        return nxt

    @staticmethod
    def revoke(state: Dict[str, Any], revocation: Dict[str, Any]) -> Dict[str, Any]:
        """Revoke unused approved authority while preserving the original decision."""
        if state.get("state") != "approved":
            raise IllegalTransition("only approved authority may be revoked",
                                    str(state.get("state")), "revoked")
        if revocation.get("requestId") != state.get("requestId") or not revocation.get("operatorId"):
            raise AuthorityViolation("APPROVAL_REVOCATION_IDENTITY_MISMATCH")
        if not revocation.get("reason") or not revocation.get("revokedAt"):
            raise AuthorityViolation("APPROVAL_REVOCATION_EVIDENCE_REQUIRED")
        nxt = dict(state)
        nxt["state"] = "revoked"
        nxt["revocation"] = dict(revocation)
        return nxt

    @staticmethod
    def mark_expired(state: Dict[str, Any]) -> Dict[str, Any]:
        if state["state"] in APPROVAL_TERMINAL:
            return state
        nxt = dict(state)
        nxt["state"] = "expired"
        return nxt

    @staticmethod
    def consume(state: Dict[str, Any], use_id: str, now: str) -> Dict[str, Any]:
        if state.get("state") != "approved":
            raise IllegalTransition(
                "approval %s cannot be consumed from %s"
                % (state["requestId"], state.get("state")),
                str(state.get("state")),
                "consumed",
            )
        if approval_expired(now, state["expiresAt"]):
            raise AuthorityViolation("MODEL_PROMPT_APPROVAL_EXPIRED")
        remaining = state.get("remainingUses")
        if remaining is None or int(remaining) < 1:
            raise AuthorityViolation("MODEL_PROMPT_APPROVAL_USE_LIMIT_MISSING")
        nxt = dict(state)
        nxt["remainingUses"] = int(remaining) - 1
        nxt["consumedAt"] = now
        nxt["consumedBy"] = use_id
        if nxt["remainingUses"] == 0:
            nxt["state"] = "consumed"
        return nxt
