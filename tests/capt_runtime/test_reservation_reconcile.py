"""Human-only reconciliation closes unresolved reservations without retrying them.

An open or awaiting_reconciliation reservation blocks checkpoints and releases
until a human records a finding about the outside world. These tests drive the
operator command surface, the ledger and replay.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from capt_runtime.aggregates import CapabilityAggregate
from capt_runtime.checkpoint import can_dispatch_consequential, create_checkpoint
from capt_runtime.replay import ReplayState, _apply

from tests.capt_runtime.test_standup_grant import Harness, _cmd, _digest, _meeting, OPERATOR, SESSION

EVIDENCE = "sha256:" + hashlib.sha256(b"review report").hexdigest()


def _reconcile(h: Harness, grant_id: str, reservation: str, prior: str,
               disposition: str = "no_external_effect", **over) -> dict:
    payload = {"grantId": grant_id, "reservationId": reservation, "priorState": prior,
               "disposition": disposition, "reason": "Reviewed by Capt.", "evidenceDigest": EVIDENCE}
    payload.update(over)
    return h.run("reconcile_reservation", payload)


def _grant_state(h: Harness, grant_id: str) -> dict:
    return h.runtime.store.require_state(CapabilityAggregate.stream_id(grant_id))


@pytest.fixture()
def h(tmp_path: Path) -> Harness:
    return Harness(tmp_path)


@pytest.fixture()
def unresolved(h: Harness) -> dict:
    """One open reservation and one awaiting_reconciliation reservation."""
    g = h.grant(_meeting())
    open_id = h.reserve(g["grantId"], "deepseek", "o-open")["result"]["reservationId"]
    lost = h.reserve(g["grantId"], "hermes", "o-lost")["result"]["reservationId"]
    assert h.finalize(g["grantId"], lost, "unknown")["status"] == "accepted"
    st = _grant_state(h, g["grantId"])
    assert sorted(CapabilityAggregate.unresolved_reservations(st)) == sorted([open_id, lost])
    return {"grantId": g["grantId"], "open": open_id, "lost": lost}


def test_reconciling_both_kinds_clears_unresolved(h: Harness, unresolved: dict) -> None:
    g = unresolved["grantId"]
    used_before = _grant_state(h, g)["usesConsumed"]
    a = _reconcile(h, g, unresolved["open"], "open", "not_executed")
    b = _reconcile(h, g, unresolved["lost"], "awaiting_reconciliation", "no_external_effect")
    assert a["status"] == "accepted" and b["status"] == "accepted", (a, b)
    st = _grant_state(h, g)
    assert CapabilityAggregate.unresolved_reservations(st) == []
    assert {r["reservationId"]: r["state"] for r in st["reservations"]} == {
        unresolved["open"]: "reconciled", unresolved["lost"]: "reconciled"}
    # Use accounting is unchanged: the indeterminate use stays counted.
    assert st["usesConsumed"] == used_before
    rec = b["result"]["reconciliation"]
    assert rec["reconciledBy"]["kind"] == "human" and rec["reconciledBy"]["actorId"] == OPERATOR
    assert rec["evidenceDigest"] == EVIDENCE


def test_reconciled_reservation_can_never_be_finalized_or_reconciled_again(h: Harness, unresolved: dict) -> None:
    g, rid = unresolved["grantId"], unresolved["open"]
    assert _reconcile(h, g, rid, "open", "not_executed")["status"] == "accepted"
    again = _reconcile(h, g, rid, "open", "not_executed")
    assert again["status"] == "rejected" and "only unresolved reservations" in json.dumps(again)
    fin = h.finalize(g, rid, "replied")
    assert fin["status"] == "rejected"


def test_reviewed_state_must_still_hold(h: Harness, unresolved: dict) -> None:
    rec = _reconcile(h, unresolved["grantId"], unresolved["lost"], "open")
    assert rec["status"] == "rejected" and "review it again" in json.dumps(rec)
    assert unresolved["lost"] in CapabilityAggregate.unresolved_reservations(
        _grant_state(h, unresolved["grantId"]))


def test_finalized_reservation_is_refused(h: Harness) -> None:
    g = h.grant(_meeting())
    rid = h.reserve(g["grantId"], "deepseek", "done")["result"]["reservationId"]
    assert h.finalize(g["grantId"], rid, "replied")["status"] == "accepted"
    for prior in ("open", "awaiting_reconciliation"):
        assert _reconcile(h, g["grantId"], rid, prior)["status"] == "rejected"


def test_replay_is_idempotent_and_changed_finding_conflicts(h: Harness, unresolved: dict) -> None:
    g, rid = unresolved["grantId"], unresolved["lost"]
    payload = {"grantId": g, "reservationId": rid, "priorState": "awaiting_reconciliation",
               "disposition": "effect_accepted", "reason": "Reviewed.", "evidenceDigest": EVIDENCE}
    first = h.relay.execute(_cmd("reconcile_reservation", payload, "fixed"))
    assert first["status"] == "accepted", first
    again = h.relay.execute(_cmd("reconcile_reservation", payload, "fixed"))
    assert again["status"] == "idempotent", again
    changed = h.relay.execute(_cmd("reconcile_reservation", dict(payload, disposition="not_executed"), "fixed"))
    assert changed["status"] == "rejected" and "IDEMPOTENCY_CONFLICT" in json.dumps(changed)


@pytest.mark.parametrize("over", [
    {"disposition": "retry"}, {"priorState": "finalized"}, {"reason": "  "},
    {"evidenceDigest": "not-a-digest"}, {"grantId": ""}, {"reservationId": None},
])
def test_bad_findings_are_refused(h: Harness, unresolved: dict, over: dict) -> None:
    rec = _reconcile(h, unresolved["grantId"], unresolved["lost"], "awaiting_reconciliation", **over)
    assert rec["status"] == "rejected", rec
    assert unresolved["lost"] in CapabilityAggregate.unresolved_reservations(
        _grant_state(h, unresolved["grantId"]))


def test_agent_principal_cannot_reconcile(h: Harness, unresolved: dict) -> None:
    h.relay.principal_kind = "agent"
    rec = _reconcile(h, unresolved["grantId"], unresolved["lost"], "awaiting_reconciliation")
    assert rec["status"] == "rejected" and rec["classification"] == "unauthorized", rec


def test_authority_table_refuses_non_human_actors(h: Harness, unresolved: dict) -> None:
    from capt_runtime.authority import require_authority
    from capt_runtime.errors import AuthorityViolation
    require_authority("reconcile_reservation", "human")
    for kind in ("governance_kernel", "execution_plane", "system", "external_driver"):
        with pytest.raises(AuthorityViolation):
            require_authority("reconcile_reservation", kind)


def test_checkpoint_is_clean_and_replay_matches_after_reconciling(h: Harness, unresolved: dict) -> None:
    store = h.runtime.store
    dirty = create_checkpoint(store, "cp-before", "2026-12-19T00:00:00Z", "sha256:" + "b" * 64)
    assert dirty["recoveryState"]["kind"] == "awaiting_reconciliation"
    assert not can_dispatch_consequential(dirty)
    g = unresolved["grantId"]
    assert _reconcile(h, g, unresolved["open"], "open", "not_executed")["status"] == "accepted"
    assert _reconcile(h, g, unresolved["lost"], "awaiting_reconciliation")["status"] == "accepted"
    clean = create_checkpoint(store, "cp-after", "2026-12-19T00:01:00Z", "sha256:" + "b" * 64)
    assert clean["recoveryState"] == {"kind": "clean"}
    assert can_dispatch_consequential(clean)
    # The capability stream folds back to the stored state through the replay
    # reducers, including the new CapabilityReservationReconciled event.
    stream = CapabilityAggregate.stream_id(g)
    rebuilt = ReplayState()
    events = store.read_stream(stream)
    assert events[-1]["eventType"] == "CapabilityReservationReconciled"
    for envelope in events:
        _apply(rebuilt, envelope)
    assert rebuilt.aggregates[stream] == store.require_state(stream)


def test_capabilities_advertise_reconcile() -> None:
    from capt_runtime.store import EventStore
    from desktop.capt_runtime_service import RuntimeQueryService
    store = EventStore(":memory:")
    try:
        ops = set(RuntimeQueryService(store).handle({"op": "capabilities"})["result"]["commandOperations"])
        assert "reconcile_reservation" in ops
    finally:
        store.close()
