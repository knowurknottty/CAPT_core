"""Regression tests: 9-digit fractional-second timestamp precision.

Syn's precision objection to the edd8632f boundary fix (mesh 00:19:44 CST
2026-11-28): the contract Timestamp schema permits 1-9 fractional digits,
but ``datetime.fromisoformat`` truncates to microseconds, so
``timestamp_after(.0000002Z, .0000001Z)`` returned False and
``approval_expired`` prematurely expired sub-microsecond future deadlines
-- which can defeat the strict grant bounds. The authority layer orders
timestamps at nanosecond precision (``capt_runtime.timestamps``); these
tests pin that through the actual decision paths: aggregate decide +
consume, RuntimeService submit, grant issue, capability activation.
"""
import pytest

from capt_runtime import commands, contracts
from capt_runtime.aggregates.human_approval import (
    HumanApprovalAggregate, approval_expired, timestamp_after)
from capt_runtime.approved_capability_authority import (
    issue_approved_capability_authority)
from capt_runtime.errors import AuthorityViolation, ContractViolation
from capt_runtime.services import RuntimeService
from capt_runtime.store import EventStore
from capt_runtime.timestamps import parse_rfc3339_nanos

# ---- parser ---------------------------------------------------------------

NANO_100 = "2026-11-28T03:00:00.0000001Z"  # 100ns past the whole second
NANO_200 = "2026-11-28T03:00:00.0000002Z"  # 200ns past the whole second
WHOLE = "2026-11-28T03:00:00Z"


def test_parse_nanos_nine_digit_exact():
    import calendar
    from datetime import datetime, timezone
    base = calendar.timegm(
        datetime(2026, 11, 28, 3, 0, 0, tzinfo=timezone.utc).utctimetuple())
    assert parse_rfc3339_nanos(NANO_100) == base * 1_000_000_000 + 100
    assert parse_rfc3339_nanos(NANO_200) == base * 1_000_000_000 + 200
    assert parse_rfc3339_nanos(WHOLE) == base * 1_000_000_000
    assert parse_rfc3339_nanos("2026-11-28T05:00:00.0000001+02:00") == \
        parse_rfc3339_nanos(NANO_100)


def test_parse_nanos_rejects_over_nine_digits():
    assert parse_rfc3339_nanos("2026-11-28T03:00:00.0000000001Z") is None
    assert parse_rfc3339_nanos("not-a-timestamp") is None
    assert parse_rfc3339_nanos(None) is None
    assert parse_rfc3339_nanos("") is None


def test_timestamp_after_nine_digit_ordering():
    assert timestamp_after(NANO_200, NANO_100) is True
    assert timestamp_after(NANO_100, NANO_200) is False
    assert timestamp_after(NANO_100, NANO_100) is False
    # Cross-precision: 100ns < 1us.
    assert timestamp_after("2026-11-28T03:00:00.000001Z", NANO_100) is True
    assert timestamp_after(NANO_100, "2026-11-28T03:00:00.000001Z") is False


def test_approval_expired_nine_digit():
    assert approval_expired(WHOLE, NANO_100) is False  # 100ns of life left
    assert approval_expired(NANO_200, NANO_100) is True  # 100ns past
    assert approval_expired(NANO_100, NANO_100) is True  # equality expires
    # Beyond the schema's 9-digit ceiling: fail closed.
    assert approval_expired(WHOLE, "2026-11-28T03:00:00.0000000001Z") is True


# ---- aggregate decide / consume -------------------------------------------

def _base_request(expires_at):
    return {
        "schemaVersion": "1.0.0", "requestId": "precision-req-1",
        "missionId": "precision-mission-1", "taskId": "precision-task-1",
        "requestedCapability": "cap.fs.read", "resource": "/tmp",
        "operation": "RepositoryRead", "operations": ["repository.read"],
        "riskClassification": "low", "policyReason": "precision-test",
        "requestedBy": {"actorId": "exec-1", "kind": "execution_plane"},
        "expiresAt": expires_at, "remainingUses": 1,
        "scope": {"kind": "filesystem", "rootPath": "/tmp", "recursive": False},
        "correlationId": "precision-corr-1", "createdAt": "2026-11-28T01:00:00Z",
    }


def _decide(expires_at, now, value="approve", idek="precision-idek-1"):
    st = HumanApprovalAggregate.create(_base_request(expires_at))
    dec = {"schemaVersion": "1.0.0", "requestId": "precision-req-1",
           "decision": value, "operatorId": "op-1", "decidedAt": now,
           "idempotencyKey": idek, "correlationId": "precision-corr-1"}
    return HumanApprovalAggregate.decide(st, dec, now)


def test_decide_nine_digit_approve_before_expiry():
    nxt = _decide(NANO_100, WHOLE)
    assert nxt["state"] == "approved"


def test_decide_nine_digit_refuse_after_expiry():
    with pytest.raises(AuthorityViolation):
        _decide(NANO_100, NANO_200)


def test_consume_nine_digit_before_expiry():
    st = HumanApprovalAggregate.create(_base_request(NANO_100))
    dec = {"schemaVersion": "1.0.0", "requestId": "precision-req-1",
           "decision": "approve", "operatorId": "op-1", "decidedAt": WHOLE,
           "idempotencyKey": "precision-idek-2", "correlationId": "precision-corr-1"}
    approved = HumanApprovalAggregate.decide(st, dec, WHOLE)
    nxt = HumanApprovalAggregate.consume(approved, "use-1", WHOLE)
    assert nxt["state"] == "consumed"


def test_consume_nine_digit_refuse_after_expiry():
    st = HumanApprovalAggregate.create(_base_request(NANO_100))
    dec = {"schemaVersion": "1.0.0", "requestId": "precision-req-1",
           "decision": "approve", "operatorId": "op-1", "decidedAt": WHOLE,
           "idempotencyKey": "precision-idek-3", "correlationId": "precision-corr-1"}
    approved = HumanApprovalAggregate.decide(st, dec, WHOLE)
    with pytest.raises(AuthorityViolation):
        HumanApprovalAggregate.consume(approved, "use-1", NANO_200)


# ---- RuntimeService submit -------------------------------------------------

def _service_with_approval(tag, expires_at):
    svc = RuntimeService(EventStore(":memory:"))
    intent = {
        "schemaVersion": "1.0.0", "missionId": "precision-mission-" + tag,
        "taskId": "precision-task-" + tag, "requestId": "precision-approval-" + tag,
        "objective": "Precision test.", "rawRequest": "Precision test.",
        "normalizedRequest": "precision test.",
        "scope": {"kind": "filesystem", "rootPath": "/tmp", "recursive": True},
        "constraints": [],
        "successCriteria": [{"criterionId": "postcondition",
                             "statement": "Precision test completes.",
                             "requiresVerification": True}],
        "terminationCriteria": [], "unresolvedAmbiguities": [],
        "requiresApproval": True, "requestedCapability": "cap.cvw.execute",
        "operations": ["file.write", "terminal.exec"], "consequential": True,
        "capabilitySubject": {"actorId": "exec-cvw", "kind": "execution_plane"},
        "capabilityConditions": [{"kind": "requires_approval",
                                  "approverRole": "human_operator"}],
        "capabilityMaxUses": 2, "maxAttempts": 2, "resource": "/tmp",
        "operation": "VerifiedWorkExecution", "riskClassification": "consequential",
        "policyReason": "Precision test.", "expiresAt": expires_at,
        "remainingUses": 1, "correlationId": "precision-corr-" + tag,
        "externalCommitments": [],
    }
    svc.create_mission_with_approval(
        intent,
        commands.command(command_id="create-" + tag,
                         idempotency_key="idem-create-" + tag,
                         operation_fingerprint=contracts.digest({"command": "create-" + tag}),
                         correlation_id="precision-corr-" + tag,
                         actor_id="captain", actor_kind="human",
                         issued_at="2026-11-28T01:00:00Z"))
    return svc


def _submit(svc, tag, decided_at):
    dec = {"schemaVersion": "1.0.0", "requestId": "precision-approval-" + tag,
           "decision": "approve", "operatorId": "captain",
           "decidedAt": decided_at, "note": "Precision test.",
           "idempotencyKey": "precision-dec-" + tag,
           "correlationId": "precision-corr-" + tag, "sessionId": "precision-session"}
    svc.submit_human_approval_decision(
        dec,
        commands.command(command_id="decide-" + tag,
                         idempotency_key="idem-decide-" + tag,
                         operation_fingerprint=contracts.digest({"command": "decide-" + tag}),
                         correlation_id="precision-corr-" + tag,
                         actor_id="captain", actor_kind="human",
                         issued_at="2026-11-28T01:00:00Z"))
    return svc.store.require_state(
        HumanApprovalAggregate.stream_id("precision-approval-" + tag))


def test_submit_nine_digit_approve_before_expiry():
    svc = _service_with_approval("s1", NANO_100)
    st = _submit(svc, "s1", WHOLE)
    assert st["state"] == "approved"


def test_submit_nine_digit_refuse_after_expiry():
    svc = _service_with_approval("s2", NANO_100)
    with pytest.raises(AuthorityViolation):
        _submit(svc, "s2", NANO_200)


# ---- grant bounds end to end (harness-2 fixture shapes) --------------------

ROOT = "/tmp/capt-approved-tool-work"
WORK_DIGEST = "sha256:" + ("a" * 64)
POLICY_DIGEST = contracts.digest({"policy": "human-approved-capability"})


def _meta(command_id, actor_kind, actor_id):
    return commands.command(
        command_id=command_id, idempotency_key="idem-" + command_id,
        operation_fingerprint=contracts.digest({"command": command_id}),
        correlation_id="wc-correlation-1", actor_id=actor_id,
        actor_kind=actor_kind, issued_at="2026-09-28T03:00:00Z")


def _intent(expires_at):
    return {
        "schemaVersion": "1.0.0", "missionId": "m-human-capability-1",
        "taskId": "t-human-capability-1",
        "requestId": "approval-human-capability-1",
        "objective": "Perform exactly the human-approved bounded tool operations.",
        "rawRequest": "Perform exactly the human-approved bounded tool operations.",
        "normalizedRequest": "perform exactly the human-approved bounded tool operations.",
        "scope": {"kind": "filesystem", "rootPath": ROOT, "recursive": True},
        "constraints": [],
        "successCriteria": [{"criterionId": "postcondition",
                             "statement": "The approved postcondition is verified.",
                             "requiresVerification": True}],
        "terminationCriteria": [], "unresolvedAmbiguities": [],
        "requiresApproval": True, "requestedCapability": "cap.cvw.execute",
        "operations": ["file.write", "terminal.exec"], "consequential": True,
        "capabilitySubject": {"actorId": "exec-cvw", "kind": "execution_plane"},
        "capabilityConditions": [{"kind": "requires_approval",
                                  "approverRole": "human_operator"}],
        "capabilityMaxUses": 2, "maxAttempts": 2, "resource": ROOT,
        "operation": "VerifiedWorkExecution",
        "riskClassification": "consequential",
        "policyReason": "Exact WorkContract-bound human approval required.",
        "expiresAt": expires_at, "remainingUses": 1,
        "correlationId": "wc-correlation-1",
        "externalCommitments": [{"kind": "inversion.work-contract.v0.1",
                                 "digest": WORK_DIGEST,
                                 "reference": "work-fixture-001"}],
    }


def _policy(expires_at):
    i = _intent(expires_at)
    return {
        "schemaVersion": "1.0.0", "policyDecisionId": "pd-human-capability-1",
        "policyBundleDigest": POLICY_DIGEST, "effect": "allow_with_conditions",
        "subject": {"actorId": "exec-cvw", "kind": "execution_plane"},
        "missionId": i["missionId"], "taskId": i["taskId"],
        "requestedOperations": list(i["operations"]),
        "requestedScope": dict(i["scope"]),
        "conditions": [{"kind": "requires_approval",
                        "approverRole": "human_operator"}],
        "rationale": "Governance allows only the exact human-approved work boundary.",
        "decidedBy": {"actorId": "gov-1", "kind": "governance_kernel"},
        "decidedAt": "2026-09-28T03:00:10Z",
        "externalCommitments": list(i["externalCommitments"]),
    }


def _grant(expires_at):
    i = _intent(expires_at)
    return {
        "schemaVersion": "1.0.0", "grantId": "grant-human-capability-1",
        "subject": {"actorId": "exec-cvw", "kind": "execution_plane"},
        "capabilityId": i["requestedCapability"],
        "operations": list(i["operations"]), "scope": dict(i["scope"]),
        "policyDecisionId": "pd-human-capability-1",
        "policyBundleDigest": POLICY_DIGEST,
        "approvalRequestId": i["requestId"],
        "conditions": [{"kind": "requires_approval",
                        "approverRole": "human_operator"}],
        "maxUses": 2, "validFrom": "2026-09-28T03:00:00Z",
        "validUntil": "2026-09-29T03:00:00Z",
        "issuedBy": {"actorId": "gov-1", "kind": "governance_kernel"},
        "issuedAt": "2026-09-28T03:00:20Z",
        "externalCommitments": list(i["externalCommitments"]),
    }


def _grant_meta(command_id, grant_obj, use_id, expires_at):
    return commands.command(
        command_id=command_id, idempotency_key="idem-" + command_id,
        operation_fingerprint=commands.fingerprint(
            "issue_grant_from_human_approval",
            {"requestId": _intent(expires_at)["requestId"],
             "grant": grant_obj, "useId": use_id}),
        correlation_id="wc-correlation-1", actor_id="gov-1",
        actor_kind="governance_kernel", issued_at="2026-09-28T03:00:20Z")


def _setup_grant_service(expires_at, decided_at):
    store = EventStore(":memory:")
    svc = RuntimeService(store)
    i = _intent(expires_at)
    svc.create_mission_with_approval(
        i, _meta("create-human-capability", "human", "captain"))
    svc.submit_human_approval_decision(
        {"schemaVersion": "1.0.0", "requestId": i["requestId"],
         "decision": "approve", "operatorId": "captain",
         "decidedAt": decided_at,
         "note": "Approve exact WorkContract-bound capability.",
         "idempotencyKey": "human-decision-1",
         "correlationId": i["correlationId"], "sessionId": "session-cvw"},
        _meta("decide-human-capability", "human", "captain"),
        now="2026-09-28T03:00:05Z")
    svc.evaluate_policy(_policy(expires_at),
                        _meta("policy-human-capability", "governance_kernel", "gov-1"))
    return store, svc


def _issue(expires_at, decided_at, grant_overrides, tag, use_id):
    _store, svc = _setup_grant_service(expires_at, decided_at)
    g = _grant(expires_at)
    g.update(grant_overrides)
    return svc.issue_grant_from_human_approval(
        _intent(expires_at)["requestId"], g,
        _grant_meta("grant-boundary-" + tag, g, use_id, expires_at),
        use_id=use_id, now="2026-09-28T03:00:20Z")


GRANT_EXP = "2026-09-29T03:00:00.0000001Z"  # approval expires 100ns past
GRANT_DEC = "2026-09-28T03:00:05.0000002Z"  # decided 200ns past


def test_grant_valid_until_100ns_past_expiry_refused():
    with pytest.raises(AuthorityViolation) as excinfo:
        _issue(GRANT_EXP, GRANT_DEC,
               {"validUntil": "2026-09-29T03:00:00.0000002Z"}, "g1", "use-g1")
    assert "HUMAN_APPROVAL_GRANT_OUTLIVES_APPROVAL" in str(excinfo.value)


def test_grant_issued_100ns_before_decision_refused():
    with pytest.raises(AuthorityViolation) as excinfo:
        _issue(GRANT_EXP, GRANT_DEC,
               {"issuedAt": "2026-09-28T03:00:05.0000001Z"}, "g2", "use-g2")
    assert "HUMAN_APPROVAL_GRANT_ISSUED_BEFORE_DECISION" in str(excinfo.value)


def test_grant_valid_until_equal_expiry_allowed():
    result = _issue(GRANT_EXP, GRANT_DEC, {"validUntil": GRANT_EXP},
                    "g3", "use-g3")
    assert result["status"] == "applied"


def test_grant_valid_until_100ns_before_expiry_allowed():
    result = _issue(GRANT_EXP, GRANT_DEC,
                    {"validUntil": "2026-09-29T02:59:59.9999999Z"},
                    "g4", "use-g4")
    assert result["status"] == "applied"


# ---- capability activation ---------------------------------------------------

def _authority(expires_at, issued_at, tag):
    _store, svc = _setup_grant_service(
        expires_at, "2026-09-28T03:00:05.0000002Z")
    return issue_approved_capability_authority(
        service=svc, request_id=_intent(expires_at)["requestId"],
        execution_context_id="ctx-" + tag, operator_id="captain",
        command_id="cmd-" + tag, idempotency_key="idem-" + tag,
        correlation_id="wc-correlation-1", issued_at=issued_at)


def test_authority_issued_100ns_past_expiry_refused():
    with pytest.raises(AuthorityViolation) as excinfo:
        _authority(GRANT_EXP, "2026-09-29T03:00:00.0000002Z", "a1")
    assert "APPROVED_CAPABILITY_REQUEST_EXPIRED" in str(excinfo.value)


def test_authority_issued_100ns_before_expiry_allowed():
    auth = _authority(GRANT_EXP, "2026-09-29T03:00:00Z", "a2")
    assert auth.request_id == _intent(GRANT_EXP)["requestId"]


# ---- malformed-offset regression tests (Syn mesh 02:33:19 CST 2026-11-28) ----
# Syn's REVIEW of f3c77934: +99:00 now returns an integer whereas prior
# fromisoformat rejects it; +01:99 also accepted. The parser validates the
# offset range BEFORE arithmetic (hours <= 23, minutes <= 59) and fails
# closed on a malformed offset. Premise correction, recorded in the ledger:
# the old fromisoformat path rejected +99:00 (offset must be < 24h) but
# ACCEPTED +01:99 (timedelta normalizes 99 minutes to 1h39m) -- so the
# validation is a genuine behavior change relative to both parsers, not a
# restoration.

MALFORMED_OFFSETS = (
    "2026-11-28T03:00:00+99:00",
    "2026-11-28T03:00:00+01:99",
    "2026-11-28T03:00:00-99:00",
    "2026-11-28T03:00:00+24:00",
    "2026-11-28T03:00:00+00:60",
    "2026-11-28T03:00:00-24:00",
)


def test_parse_nanos_rejects_malformed_offsets():
    for value in MALFORMED_OFFSETS:
        assert parse_rfc3339_nanos(value) is None, value


def test_parse_nanos_accepts_boundary_offsets():
    import calendar
    from datetime import datetime, timezone
    base = calendar.timegm(
        datetime(2026, 11, 28, 3, 0, 0, tzinfo=timezone.utc).utctimetuple())
    # +23:59 is the largest valid offset; -23:59 the smallest.
    assert parse_rfc3339_nanos("2026-11-28T02:59:00+23:59") == \
        (base - 24 * 3600) * 1_000_000_000
    assert parse_rfc3339_nanos("2026-11-27T03:01:00-23:59") == \
        base * 1_000_000_000
    assert parse_rfc3339_nanos("2026-11-28T03:00:00+00:00") == \
        base * 1_000_000_000
    assert parse_rfc3339_nanos("2026-11-28T03:00:00-00:00") == \
        base * 1_000_000_000
    assert parse_rfc3339_nanos("2026-11-28T08:00:00+05") == \
        base * 1_000_000_000


def test_timestamp_after_malformed_offset_fails_closed():
    # Unparseable input fails closed as "after": a grant that cannot prove
    # it does not outlive the approval is refused.
    assert timestamp_after("2026-11-28T03:00:00+99:00", WHOLE) is True
    assert timestamp_after(WHOLE, "2026-11-28T03:00:00+99:00") is True
    # Valid offsets still order exactly.
    assert timestamp_after("2026-11-28T05:00:01+02:00", WHOLE) is True
    assert timestamp_after("2026-11-28T04:59:59+02:00", WHOLE) is False


def test_approval_expired_malformed_offset_fails_closed():
    # Unparseable input fails closed as expired: a malformed timestamp can
    # never approve or consume authority.
    assert approval_expired(WHOLE, "2026-11-28T03:00:00-99:00") is True
    assert approval_expired("2026-11-28T03:00:00+99:00", WHOLE) is True


def test_decide_malformed_offset_expiry_refused():
    with pytest.raises(AuthorityViolation):
        _decide("2026-11-28T03:00:00-99:00", WHOLE)


def test_decide_valid_offset_expiry_orders():
    nxt = _decide("2026-11-28T05:00:01+02:00", WHOLE)
    assert nxt["state"] == "approved"
    with pytest.raises(AuthorityViolation):
        _decide("2026-11-28T04:59:59+02:00", WHOLE)


def test_submit_malformed_offset_expiry_rejected_by_contract():
    # Offsets cannot enter through the service layer: the Timestamp pattern
    # is Z-only, so create_mission_with_approval rejects them before any
    # timestamp comparison runs. Pins the reachability boundary.
    with pytest.raises(ContractViolation):
        _service_with_approval("o1", "2026-11-28T03:00:00+99:00")


def test_grant_malformed_offset_valid_until_rejected_by_contract():
    with pytest.raises(ContractViolation):
        _issue(GRANT_EXP, GRANT_DEC,
               {"validUntil": "2026-09-29T03:00:00+99:00"}, "o2", "use-o2")
