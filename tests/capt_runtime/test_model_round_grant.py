"""Model round grants ride CAPT's approval -> grant -> reservation chain.

One human approval covers a frozen list of model calls. These tests drive the
operator command surface, so they cover dispatch wiring and authority checks.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from capt_runtime import model_round_grant
from capt_runtime.aggregates import CapabilityAggregate, HumanApprovalAggregate
from capt_runtime.composition import create_runtime
from capt_runtime.model_round_grant import freeze_binding, grant_status, text_digest

OPERATOR = "captain-test"
SESSION = "session-model-round"


def _now(offset_s: int = 0) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=offset_s)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def _cmd(op: str, payload: dict, n: str) -> dict:
    return {
        "commandId": "cmd-round-" + n, "operatorId": OPERATOR, "sessionId": SESSION,
        "schemaVersion": "1.0.0", "correlationId": "corr-round",
        "idempotencyKey": "idem-round-" + n, "timestamp": _now(), "op": op,
        "payload": payload,
    }


def _call(call_id: str, model: str, objective: str, cost: int = 20_000,
          cohort: str | None = None) -> dict:
    return {"callId": call_id, "provider": "openrouter", "model": model,
            "objectiveDigest": text_digest(objective),
            "cohortSpecDigest": text_digest(cohort) if cohort else None,
            "maxMicroUsd": cost}


def _intent(**over) -> dict:
    intent = {"roundId": "arena-r4",
              "calls": [_call("seat-deepseek", "deepseek/deepseek-v4.1-flash-1214", "A"),
                        _call("seat-kimi", "moonshotai/kimi-k3.2-flash", "A", 60_000),
                        _call("cohort-kimi", "moonshotai/kimi-k3.2-flash", "B", 60_000,
                              cohort="spec")],
              "maxSpendMicroUsd": 200_000, "expiresInMinutes": 120}
    intent.update(over)
    return intent


class Harness:
    def __init__(self, tmp_path: Path) -> None:
        self.runtime = create_runtime(str(tmp_path / "runtime.db"))
        self.relay = self.runtime.command_service(OPERATOR, SESSION)
        self._n = 0

    def run(self, op: str, payload: dict) -> dict:
        self._n += 1
        return self.relay.execute(_cmd(op, payload, str(self._n)))

    def ok(self, op: str, payload: dict) -> dict:
        receipt = self.run(op, payload)
        assert receipt["status"] == "accepted", receipt
        return receipt["result"]

    def grant(self, intent: dict) -> dict:
        req = self.ok("request_model_round_grant", intent)
        self.ok("submit_approval_decision", {
            "requestId": req["requestId"], "decision": "approve",
            "note": "Capt approved the round."})
        act = self.ok("activate_approved_capability", {
            "requestId": req["requestId"],
            "executionContextId": "execctx-" + req["requestId"]})
        return {**req, **act}

    def reserve(self, grant_id: str, call: dict, objective: str, **extra) -> dict:
        payload = {"grantId": grant_id, "callId": call["callId"],
                   "provider": call["provider"], "model": call["model"],
                   "objectiveDigest": text_digest(objective),
                   "cohortSpecDigest": call["cohortSpecDigest"]}
        payload.update(extra)
        return self.run("reserve_model_round_call", payload)

    def finalize(self, grant_id: str, reservation: str, outcome: str, **extra) -> dict:
        return self.run("finalize_model_round_call", {
            "grantId": grant_id, "reservationId": reservation, "outcome": outcome, **extra})

    def status(self, grant_id: str) -> dict:
        return grant_status(self.runtime.store, grant_id)


def _code(receipt: dict) -> str:
    assert receipt["status"] == "rejected", receipt
    return json.dumps(receipt)


@pytest.fixture()
def h(tmp_path: Path) -> Harness:
    return Harness(tmp_path)


def test_one_approval_materializes_a_scoped_round(h: Harness) -> None:
    g = h.grant(_intent())
    grant = h.runtime.store.require_state(CapabilityAggregate.stream_id(g["grantId"]))
    assert grant["capabilityId"] == model_round_grant.CAPABILITY_ID
    assert grant["scope"]["toolIds"] == [
        "model-round-call:seat-deepseek", "model-round-call:seat-kimi",
        "model-round-call:cohort-kimi"]
    s = h.status(g["grantId"])
    assert s["state"] == "active" and s["maxCalls"] == 3 and s["spentMicroUsd"] == 0


def test_call_lifecycle_counts_recorded_spend(h: Harness) -> None:
    intent = _intent()
    g = h.grant(intent)
    call = intent["calls"][0]
    r = h.reserve(g["grantId"], call, "A")
    assert r["status"] == "accepted", r
    rid = r["result"]["reservationId"]
    assert h.status(g["grantId"])["spentMicroUsd"] == 20_000  # worst case while open
    f = h.finalize(g["grantId"], rid, "replied", actualMicroUsd=1_500,
                   driverRunId="dr-model-" + "a" * 24)
    assert f["status"] == "accepted", f
    s = h.status(g["grantId"])
    assert s["spentMicroUsd"] == 1_500 and s["spendKnown"] and s["callsFinished"] == 1


def test_call_outside_manifest_is_refused(h: Harness) -> None:
    g = h.grant(_intent())
    stray = _call("seat-other", "deepseek/deepseek-v4.1-flash-1214", "A")
    assert "MODEL_ROUND_CALL_NOT_IN_GRANT" in _code(h.reserve(g["grantId"], stray, "A"))


@pytest.mark.parametrize("change, code", [
    ({"model": "minimax/minimax-m3.1-flash"}, "MODEL_ROUND_CALL_MODEL_CHANGED"),
    ({"provider": "other"}, "MODEL_ROUND_CALL_MODEL_CHANGED"),
    ({"objectiveDigest": text_digest("edited prompt")}, "MODEL_ROUND_CALL_OBJECTIVE_CHANGED"),
    ({"cohortSpecDigest": text_digest("other spec")}, "MODEL_ROUND_CALL_COHORT_CHANGED"),
])
def test_changed_call_is_refused(h: Harness, change: dict, code: str) -> None:
    intent = _intent()
    g = h.grant(intent)
    assert code in _code(h.reserve(g["grantId"], intent["calls"][0], "A", **change))


def test_each_call_runs_once_and_lost_call_is_not_resent(h: Harness) -> None:
    intent = _intent()
    g = h.grant(intent)
    call = intent["calls"][0]
    rid = h.reserve(g["grantId"], call, "A")["result"]["reservationId"]
    h.ok("finalize_model_round_call", {"grantId": g["grantId"], "reservationId": rid,
                                       "outcome": "lost_after_send"})
    assert "MODEL_ROUND_CALL_ALREADY_USED" in _code(
        h.reserve(g["grantId"], call, "A", attempt=2))
    s = h.status(g["grantId"])
    assert s["spentMicroUsd"] == 20_000 and not s["spendKnown"]


def test_call_never_sent_gets_one_retry(h: Harness) -> None:
    intent = _intent()
    g = h.grant(intent)
    call = intent["calls"][0]
    rid = h.reserve(g["grantId"], call, "A")["result"]["reservationId"]
    h.ok("finalize_model_round_call", {"grantId": g["grantId"], "reservationId": rid,
                                       "outcome": "not_sent"})
    again = h.reserve(g["grantId"], call, "A", attempt=2)
    assert again["status"] == "accepted", again
    rid2 = again["result"]["reservationId"]
    h.ok("finalize_model_round_call", {"grantId": g["grantId"], "reservationId": rid2,
                                       "outcome": "not_sent"})
    assert "MODEL_ROUND_CALL_ATTEMPT_INVALID" in _code(
        h.reserve(g["grantId"], call, "A", attempt=3))


def test_spend_ceiling_counts_open_calls_at_worst_case(h: Harness) -> None:
    intent = _intent(maxSpendMicroUsd=100_000)
    g = h.grant(intent)
    assert h.reserve(g["grantId"], intent["calls"][1], "A")["status"] == "accepted"
    assert h.reserve(g["grantId"], intent["calls"][0], "A")["status"] == "accepted"
    assert "MODEL_ROUND_SPEND_CEILING_REACHED" in _code(
        h.reserve(g["grantId"], intent["calls"][2], "B"))


def test_reserve_and_finalize_replays_are_idempotent(h: Harness) -> None:
    intent = _intent()
    g = h.grant(intent)
    call = intent["calls"][0]
    first = h.reserve(g["grantId"], call, "A")["result"]
    again = h.reserve(g["grantId"], call, "A")["result"]
    assert again["replayed"] and again["reservationId"] == first["reservationId"]
    h.ok("finalize_model_round_call", {"grantId": g["grantId"],
                                       "reservationId": first["reservationId"],
                                       "outcome": "replied", "actualMicroUsd": 900})
    assert "MODEL_ROUND_CALL_ALREADY_FINALIZED" in _code(
        h.finalize(g["grantId"], first["reservationId"], "not_sent"))


def test_success_needs_a_cost_and_failure_takes_none(h: Harness) -> None:
    intent = _intent()
    g = h.grant(intent)
    rid = h.reserve(g["grantId"], intent["calls"][0], "A")["result"]["reservationId"]
    assert "MODEL_ROUND_CALL_COST_REQUIRED" in _code(h.finalize(g["grantId"], rid, "replied"))
    assert "MODEL_ROUND_CALL_COST_UNEXPECTED" in _code(
        h.finalize(g["grantId"], rid, "not_sent", actualMicroUsd=5))


def test_expired_round_refuses_calls_by_server_clock(h: Harness, monkeypatch) -> None:
    intent = _intent(expiresInMinutes=5)
    g = h.grant(intent)
    later = datetime.now(timezone.utc) + timedelta(minutes=6)
    monkeypatch.setattr(model_round_grant, "_clock", lambda: later)
    assert "MODEL_ROUND_GRANT_EXPIRED" in _code(h.reserve(g["grantId"], intent["calls"][0], "A"))


@pytest.mark.parametrize("over, code", [
    ({"roundId": "Bad Round"}, "MODEL_ROUND_ID_INVALID"),
    ({"calls": []}, "MODEL_ROUND_CALLS_INVALID"),
    ({"maxSpendMicroUsd": 10_000}, "MODEL_ROUND_SPEND_CEILING_TOO_LOW"),
    ({"maxSpendMicroUsd": 6_000_000}, "MODEL_ROUND_SPEND_CEILING_INVALID"),
    ({"expiresInMinutes": 1}, "MODEL_ROUND_EXPIRY_INVALID"),
])
def test_bad_intents_are_refused(h: Harness, over: dict, code: str) -> None:
    assert code in _code(h.run("request_model_round_grant", _intent(**over)))


def test_duplicate_call_ids_are_refused() -> None:
    calls = [_call("seat-a", "m/x", "A"), _call("seat-a", "m/x", "A")]
    with pytest.raises(Exception) as exc:
        freeze_binding(_intent(calls=calls), _now())
    assert "MODEL_ROUND_CALL_DUPLICATE" in str(exc.value)


def test_tampered_manifest_is_refused(h: Harness) -> None:
    g = h.grant(_intent())
    approval = h.runtime.store.require_state(
        HumanApprovalAggregate.stream_id(g["requestId"]))
    binding = json.loads(approval["resource"])
    binding["maxSpendMicroUsd"] = 5_000_000
    original = h.runtime.store.require_state

    def forged(stream_id: str):
        state = original(stream_id)
        if stream_id == HumanApprovalAggregate.stream_id(g["requestId"]):
            state = dict(state, resource=json.dumps(binding))
        return state

    h.runtime.store.require_state = forged
    with pytest.raises(Exception) as exc:
        grant_status(h.runtime.store, g["grantId"])
    assert "MODEL_ROUND_GRANT_BINDING_TAMPERED" in str(exc.value)


def test_revoked_round_refuses_new_calls_but_records_open_ones(h: Harness) -> None:
    intent = _intent()
    g = h.grant(intent)
    rid = h.reserve(g["grantId"], intent["calls"][0], "A")["result"]["reservationId"]
    h.ok("revoke_capability", {"grantId": g["grantId"], "targetKind": "grant", "reason": "Capt stopped the round."})
    assert "MODEL_ROUND_GRANT_REVOKED" in _code(h.reserve(g["grantId"], intent["calls"][1], "A"))
    assert h.finalize(g["grantId"], rid, "timeout")["status"] == "accepted"


def test_agent_principal_cannot_request(tmp_path: Path) -> None:
    runtime = create_runtime(str(tmp_path / "runtime.db"))
    meta = {"actor": {"kind": "agent"}, "idempotencyKey": "k", "correlationId": "c",
            "issuedAt": _now()}
    with pytest.raises(Exception) as exc:
        model_round_grant.request_model_round_grant(runtime.service, _intent(), meta)
    assert "MODEL_ROUND_GRANT_HUMAN_ONLY" in str(exc.value)


def test_text_digest_matches_sha256() -> None:
    assert text_digest("A") == "sha256:" + hashlib.sha256(b"A").hexdigest()
