"""Standup turn grants ride CAPT's approval -> grant -> reservation chain.

These tests drive the operator command surface the Standup app uses, so they
cover the dispatch wiring as well as the authority checks.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from capt_runtime import contracts, standup_grant
from capt_runtime.aggregates import CapabilityAggregate, HumanApprovalAggregate
from capt_runtime.composition import create_runtime
from capt_runtime.standup_grant import freeze_binding, grant_status

OPERATOR = "captain-test"
SESSION = "session-standup"


def _now(offset_s: int = 0) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=offset_s)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def _cmd(op: str, payload: dict, n: str, *, ts: str | None = None) -> dict:
    return {
        "commandId": "cmd-standup-" + n,
        "operatorId": OPERATOR,
        "sessionId": SESSION,
        "schemaVersion": "1.0.0",
        "correlationId": "corr-standup",
        "idempotencyKey": "idem-standup-" + n,
        "timestamp": ts or _now(),
        "op": op,
        "payload": payload,
    }


def _digest(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


class Harness:
    def __init__(self, tmp_path: Path) -> None:
        self.runtime = create_runtime(str(tmp_path / "runtime.db"))
        self.relay = self.runtime.command_service(OPERATOR, SESSION)
        self._n = 0

    def run(self, op: str, payload: dict, *, ts: str | None = None) -> dict:
        self._n += 1
        return self.relay.execute(_cmd(op, payload, str(self._n), ts=ts))

    def ok(self, op: str, payload: dict, **kw) -> dict:
        receipt = self.run(op, payload, **kw)
        assert receipt["status"] == "accepted", receipt
        return receipt["result"]

    def grant(self, intent: dict) -> dict:
        """One press: request, approve, activate. Returns grant + lease ids."""
        req = self.ok("request_standup_grant", intent)
        self.ok("submit_approval_decision", {
            "requestId": req["requestId"], "decision": "approve",
            "note": "Capt pressed Authorize."})
        act = self.ok("activate_approved_capability", {
            "requestId": req["requestId"],
            "executionContextId": "execctx-" + req["requestId"]})
        return {**req, **act}

    def reserve(self, grant_id: str, seat: str, offer: str, **extra) -> dict:
        return self.run("reserve_standup_turn", {
            "grantId": grant_id, "seatId": seat, "offerId": offer,
            "offerDigest": _digest(offer), **extra})

    def finalize(self, grant_id: str, reservation: str, outcome: str, **extra) -> dict:
        return self.run("finalize_standup_turn", {
            "grantId": grant_id, "reservationId": reservation,
            "outcome": outcome, **extra})

    def status(self, grant_id: str) -> dict:
        return grant_status(self.runtime.store, grant_id)


def _meeting(**over) -> dict:
    intent = {"mode": "meeting", "participants": ["deepseek", "local-9b", "hermes"],
              "topic": "Standup front door test", "expiresInMinutes": 60,
              "maxTurns": 4, "maxTurnsPerSeat": 2}
    intent.update(over)
    return intent


def _direct(text: str, seats=("deepseek", "local-9b")) -> dict:
    return {"mode": "direct", "participants": list(seats), "topic": "Send now",
            "expiresInMinutes": 10, "maxTurns": len(seats), "maxTurnsPerSeat": 1,
            "textDigest": _digest(text)}


def _code(receipt: dict) -> str:
    assert receipt["status"] == "rejected", receipt
    return json.dumps(receipt)


@pytest.fixture()
def h(tmp_path: Path) -> Harness:
    return Harness(tmp_path)


def test_one_press_materializes_a_scoped_grant(h: Harness) -> None:
    g = h.grant(_meeting())
    approval = h.runtime.store.require_state(HumanApprovalAggregate.stream_id(g["requestId"]))
    grant = h.runtime.store.require_state(CapabilityAggregate.stream_id(g["grantId"]))
    assert approval["state"] == "consumed"
    assert grant["capabilityId"] == "cap.standup.turns"
    assert grant["operations"] == ["standup.push_turn"]
    assert grant["scope"] == {"kind": "tool", "toolIds": [
        "standup-seat:deepseek", "standup-seat:local-9b", "standup-seat:hermes"]}
    assert grant["maxUses"] == 4
    assert grant["validUntil"] == g["expiresAt"]
    st = h.status(g["grantId"])
    assert st["state"] == "active" and st["turnsCounted"] == 0
    assert st["topic"] == "Standup front door test"


def test_turn_lifecycle_records_reservation_and_consumption(h: Harness) -> None:
    g = h.grant(_meeting())
    r = h.reserve(g["grantId"], "deepseek", "offer-1")
    assert r["status"] == "accepted", r
    rid = r["result"]["reservationId"]
    assert rid == "standup-turn:deepseek:offer-1"
    assert h.status(g["grantId"])["turnsInFlight"] == 1
    f = h.finalize(g["grantId"], rid, "replied", replyId="reply-1")
    assert f["status"] == "accepted", f
    grant = h.runtime.store.require_state(CapabilityAggregate.stream_id(g["grantId"]))
    assert grant["usesConsumed"] == 1
    assert grant["consumptions"][0]["sideEffectIdentity"] == "standup:deepseek:offer-1:replied:reply-1"
    st = h.status(g["grantId"])
    assert st["turnsCounted"] == 1 and st["turnsInFlight"] == 0


def test_excluded_seat_is_refused_before_any_reservation(h: Harness) -> None:
    g = h.grant(_meeting())
    assert "STANDUP_TURN_SEAT_NOT_IN_GRANT" in _code(h.reserve(g["grantId"], "dot", "offer-x"))
    grant = h.runtime.store.require_state(CapabilityAggregate.stream_id(g["grantId"]))
    assert grant["reservations"] == []


def test_per_seat_limit_counts_open_reservations(h: Harness) -> None:
    g = h.grant(_meeting())
    assert h.reserve(g["grantId"], "deepseek", "o1")["status"] == "accepted"
    assert h.reserve(g["grantId"], "deepseek", "o2")["status"] == "accepted"
    assert "STANDUP_TURN_SEAT_BUDGET_SPENT" in _code(h.reserve(g["grantId"], "deepseek", "o3"))


def test_total_budget_holds_against_parallel_open_turns(h: Harness) -> None:
    g = h.grant(_meeting(maxTurns=3, maxTurnsPerSeat=3))
    for i, seat in enumerate(["deepseek", "local-9b", "hermes"]):
        assert h.reserve(g["grantId"], seat, "p%d" % i)["status"] == "accepted"
    assert "STANDUP_TURN_BUDGET_SPENT" in _code(h.reserve(g["grantId"], "deepseek", "p9"))


def test_failed_turn_returns_its_use_and_indeterminate_keeps_it(h: Harness) -> None:
    g = h.grant(_meeting(maxTurns=2, maxTurnsPerSeat=2))
    a = h.reserve(g["grantId"], "deepseek", "a")["result"]["reservationId"]
    assert h.finalize(g["grantId"], a, "seat_failed_model_not_run")["status"] == "accepted"
    b = h.reserve(g["grantId"], "deepseek", "b")["result"]["reservationId"]
    assert h.finalize(g["grantId"], b, "timeout")["status"] == "accepted"
    st = h.status(g["grantId"])
    assert st["seats"]["deepseek"] == {"open": 0, "counted": 1, "returned": 1}
    # The timed-out turn is still counted, so no free automatic retry.
    assert h.reserve(g["grantId"], "deepseek", "c")["status"] == "accepted"
    assert "STANDUP_TURN_SEAT_BUDGET_SPENT" in _code(h.reserve(g["grantId"], "deepseek", "d"))


def test_finalize_replay_is_idempotent_and_conflict_is_refused(h: Harness) -> None:
    g = h.grant(_meeting())
    rid = h.reserve(g["grantId"], "hermes", "once")["result"]["reservationId"]
    first = h.finalize(g["grantId"], rid, "replied")
    assert first["status"] == "accepted" and first["result"]["replayed"] is False
    again = h.finalize(g["grantId"], rid, "replied")
    assert again["status"] == "accepted" and again["result"]["replayed"] is True
    assert "STANDUP_TURN_ALREADY_FINALIZED" in _code(h.finalize(g["grantId"], rid, "timeout"))
    grant = h.runtime.store.require_state(CapabilityAggregate.stream_id(g["grantId"]))
    assert len(grant["consumptions"]) == 1 and grant["usesConsumed"] == 1


def test_reserve_replay_is_idempotent_and_changed_offer_is_refused(h: Harness) -> None:
    g = h.grant(_meeting())
    first = h.reserve(g["grantId"], "hermes", "same")
    again = h.reserve(g["grantId"], "hermes", "same")
    assert again["status"] == "accepted" and again["result"]["replayed"] is True
    assert first["result"]["reservationId"] == again["result"]["reservationId"]
    changed = h.run("reserve_standup_turn", {
        "grantId": g["grantId"], "seatId": "hermes", "offerId": "same",
        "offerDigest": _digest("different body")})
    assert "STANDUP_TURN_OFFER_CONFLICT" in _code(changed)
    grant = h.runtime.store.require_state(CapabilityAggregate.stream_id(g["grantId"]))
    assert len(grant["reservations"]) == 1


def test_stop_meeting_revokes_and_blocks_new_turns(h: Harness) -> None:
    g = h.grant(_meeting())
    stop = h.run("revoke_capability", {"grantId": g["grantId"], "targetKind": "grant",
                                       "reason": "Capt pressed Stop meeting"})
    assert stop["status"] == "accepted", stop
    assert h.status(g["grantId"])["state"] == "revoked"
    assert h.reserve(g["grantId"], "deepseek", "after-stop")["status"] == "rejected"


def test_expired_grant_refuses_turns_by_server_clock(h: Harness, monkeypatch) -> None:
    g = h.grant(_meeting(expiresInMinutes=1))
    assert h.reserve(g["grantId"], "deepseek", "in-time")["status"] == "accepted"
    later = datetime.now(timezone.utc) + timedelta(minutes=2)
    monkeypatch.setattr(standup_grant, "_clock", lambda: later)
    # Even a command that claims an earlier timestamp is judged by server time.
    rec = h.run("reserve_standup_turn", {
        "grantId": g["grantId"], "seatId": "local-9b", "offerId": "too-late",
        "offerDigest": _digest("too-late")}, ts=_now(-30))
    assert "STANDUP_GRANT_EXPIRED" in _code(rec)
    assert h.status(g["grantId"])["state"] == "expired"


def test_send_now_binds_the_exact_message(h: Harness) -> None:
    text = "Please post today's blocker list."
    g = h.grant(_direct(text))
    assert g["mode"] == "direct" and g["maxTurns"] == 2
    ok = h.reserve(g["grantId"], "deepseek", "d1", textDigest=_digest(text))
    assert ok["status"] == "accepted", ok
    changed = h.reserve(g["grantId"], "local-9b", "d2", textDigest=_digest(text + "!"))
    assert "STANDUP_DIRECT_TEXT_CHANGED" in _code(changed)
    # One turn per seat in a direct send.
    again = h.reserve(g["grantId"], "deepseek", "d3", textDigest=_digest(text))
    assert "STANDUP_TURN_SEAT_BUDGET_SPENT" in _code(again)


@pytest.mark.parametrize("intent, code", [
    (_meeting(mode="broadcast"), "STANDUP_GRANT_MODE_INVALID"),
    (_meeting(participants=[]), "STANDUP_GRANT_PARTICIPANTS_INVALID"),
    (_meeting(participants=["Dot"]), "STANDUP_GRANT_SEAT_INVALID"),
    (_meeting(participants=["a", "a"]), "STANDUP_GRANT_SEAT_DUPLICATE"),
    (_meeting(topic=""), "STANDUP_GRANT_TOPIC_INVALID"),
    (_meeting(topic="x" * 161), "STANDUP_GRANT_TOPIC_INVALID"),
    (_meeting(expiresInMinutes=241), "STANDUP_GRANT_EXPIRY_INVALID"),
    (_meeting(maxTurns=0), "STANDUP_GRANT_MAX_TURNS_INVALID"),
    (_meeting(maxTurnsPerSeat=5), "STANDUP_GRANT_PER_SEAT_INVALID"),
    (_meeting(textDigest=_digest("x")), "STANDUP_MEETING_TEXT_DIGEST_FORBIDDEN"),
    ({**_direct("x"), "maxTurns": 5}, "STANDUP_DIRECT_BUDGET_MISMATCH"),
    ({**_direct("x"), "textDigest": None}, "STANDUP_DIRECT_TEXT_DIGEST_REQUIRED"),
    ({**_direct("x"), "expiresInMinutes": 31}, "STANDUP_GRANT_EXPIRY_INVALID"),
])
def test_bad_intents_are_refused(h: Harness, intent: dict, code: str) -> None:
    assert code in _code(h.run("request_standup_grant", intent))


def test_agent_principal_cannot_request_or_reserve(tmp_path: Path) -> None:
    runtime = create_runtime(str(tmp_path / "runtime.db"))
    relay = runtime.command_service(OPERATOR, SESSION)
    relay.principal_kind = "agent"
    rec = relay.execute(_cmd("request_standup_grant", _meeting(), "agent-1"))
    assert rec["status"] == "rejected"
    assert "STANDUP_GRANT_HUMAN_ONLY" in json.dumps(rec)


def test_tampered_binding_is_refused(h: Harness) -> None:
    g = h.grant(_meeting())
    store = h.runtime.store
    stream = HumanApprovalAggregate.stream_id(g["requestId"])
    state = dict(store.require_state(stream))
    binding = json.loads(state["resource"])
    binding["participants"].append("dot")
    state["resource"] = contracts.canonical_json(binding)
    original = store.require_state

    def forged(sid: str):
        return state if sid == stream else original(sid)

    store.require_state = forged  # type: ignore[method-assign]
    try:
        assert "STANDUP_GRANT_BINDING_TAMPERED" in _code(h.reserve(g["grantId"], "dot", "f"))
    finally:
        store.require_state = original  # type: ignore[method-assign]


def test_binding_expiry_is_derived_from_issue_time() -> None:
    b = freeze_binding(_meeting(expiresInMinutes=90), "2026-12-18T19:00:00Z")
    assert b["expiresAt"] == "2026-12-18T20:30:00Z"
    assert b["textDigest"] is None


def test_replayed_request_returns_the_recorded_boundary(h: Harness, monkeypatch) -> None:
    cmd = _cmd("request_standup_grant", _meeting(), "replay")
    first = h.relay.execute(cmd)
    assert first["status"] == "accepted", first
    later = datetime.now(timezone.utc) + timedelta(minutes=5)
    monkeypatch.setattr(standup_grant, "_clock", lambda: later)
    again = h.relay.execute(dict(cmd))
    assert again["status"] == "accepted", again
    assert again["result"]["replayed"] is True
    assert again["result"]["expiresAt"] == first["result"]["expiresAt"]
    assert again["result"]["bindingDigest"] == first["result"]["bindingDigest"]
    changed = dict(cmd, payload=_meeting(topic="A different topic"))
    assert "STANDUP_GRANT_REPLAY_CONFLICT" in _code(h.relay.execute(changed))


def test_turn_in_flight_at_stop_can_still_be_recorded(h: Harness) -> None:
    g = h.grant(_meeting())
    rid = h.reserve(g["grantId"], "local-9b", "mid-turn")["result"]["reservationId"]
    stop = h.run("revoke_capability", {"grantId": g["grantId"], "targetKind": "grant",
                                       "reason": "Capt pressed Stop meeting"})
    assert stop["status"] == "accepted", stop
    late = h.finalize(g["grantId"], rid, "replied", replyId="r-late")
    assert late["status"] == "accepted", late
    st = h.status(g["grantId"])
    assert st["state"] == "revoked" and st["turnsCounted"] == 1
