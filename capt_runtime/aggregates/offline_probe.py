"""Pure offline R0 account/phase/attempt aggregate and liability projection."""
from __future__ import annotations

from copy import deepcopy
import json
from types import MappingProxyType

from ..manifest_execution_contract import Liability, _SHA, _integer, _require, _string
from ..manifest_probe_authority import manifest_bytes
from ..manifest_route_probe import ProbeAttempt, ProbeCall, ProbePlan, probe_eligible

STREAM = "offline_probe-manhattan-r0"
KIND_STREAM = "offline_manifest_probe"
OPEN = {"reserved", "started"}
EVENTS = frozenset({
    "OfflineProbeAccountOpened", "OfflineProbePhaseAttached", "OfflineProbeReserved",
    "OfflineProbeStarted", "OfflineProbeSettled", "OfflineProbePaused",
})
# Fixed codes, not provider exception strings (which may contain credentials).
REASONS = frozenset({
    "complete", "invalid_response", "terminal_error", "deadline", "connection_lost",
    "price_or_route_refusal", "worker_lost", "clock_disagreement", "operator_pause",
    "unknown_usage", "dispatch_fenced",
})


def project(raw: str) -> tuple[dict, ProbePlan]:
    """Reconstruct only the digest-bound admission metadata, not request bodies."""
    m = json.loads(raw)
    calls = {}
    for c in m["calls"]:
        call = ProbeCall(**c, request_bytes=None)
        _require(call.invocation_id not in calls, "R0_DUPLICATE_CALL")
        calls[call.invocation_id] = call
    plan = ProbePlan(m["model"], m["endpoint"], m["declared_precision"],
                     m["call_source"], m["prompt_source"], m["settings_source"],
                     MappingProxyType(calls))
    expected = manifest_bytes(
        plan, manifest_id=m["manifest_id"], code_commit=m["code_commit"],
        credential_identity=m["credential_identity"], account_identity=m["account_identity"],
        expires_at_epoch=m["expires_at_epoch"], max_open=m["max_open"],
    )
    _require(expected == raw.encode() and len(calls) == 99, "R0_LEDGER_MANIFEST")
    return m, plan


def _history(phase):
    return {i: ProbeAttempt(a["state"], a["reportedTokens"], a["reportedCostUnits"])
            for i, a in phase["attempts"].items()}


def phase_liability(phase) -> Liability:
    _, plan = project(phase["manifestRaw"])
    t = u = 0
    for i, a in phase["attempts"].items():
        c = plan.calls[i]
        tokens, cost = a["reportedTokens"], a["reportedCostUnits"]
        if a["state"] in OPEN or a["state"] == "indeterminate":
            tokens = max(c.token_limit, tokens or 0)
            cost = max(c.max_cost_units, cost or 0)
        else:
            tokens = c.token_limit if tokens is None else tokens
            cost = c.max_cost_units if cost is None else cost
        t += tokens
        u += cost
    return Liability(t, u)


def account_liability(state, account_id) -> Liability:
    totals = [phase_liability(p) for p in state["phases"].values()
              if p["accountId"] == account_id]
    return Liability(sum(x.tokens for x in totals), sum(x.cost_units for x in totals))


def _account_fenced(state, account_id):
    a = state["accounts"][account_id]
    total = account_liability(state, account_id)
    return (total.tokens > a["tokenLimit"] or total.cost_units > a["costLimit"]
            or any(p["overrun"] for p in state["phases"].values() if p["accountId"] == account_id))


def reduce_event(current, event):
    """Pure event reducer. Counters are reconstructed from attempt records."""
    typ = event["eventType"]
    _require(typ in EVENTS, "R0_EVENT")
    state = deepcopy(current) if current is not None else {"accounts": {}, "phases": {}}
    if typ == "OfflineProbeAccountOpened":
        key = _string(event["accountId"])
        _require(key not in state["accounts"], "R0_ACCOUNT_EXISTS")
        state["accounts"][key] = {
            "tokenLimit": _integer(event["tokenLimit"], 1),
            "costLimit": _integer(event["costLimit"], 1),
        }
        return state
    key = _string(event["grantId"])
    now = _integer(event["nowEpoch"], 1)
    if typ == "OfflineProbePhaseAttached":
        m, _ = project(event["manifestRaw"])
        _require(key not in state["phases"], "R0_PHASE_EXISTS")
        _require(m["account_identity"] in state["accounts"], "R0_ACCOUNT_MISSING")
        _require(now < m["expires_at_epoch"], "R0_EXPIRED")
        state["phases"][key] = {
            "manifestRaw": event["manifestRaw"], "accountId": m["account_identity"],
            "actorId": _string(event["actorId"]), "attempts": {}, "dispositions": {}, "paused": False,
            "overrun": False, "lastEpoch": now, "pauseReason": None,
        }
        return state
    _require(key in state["phases"], "R0_PHASE_MISSING")
    p = state["phases"][key]
    m, plan = project(p["manifestRaw"])
    if typ == "OfflineProbePaused":
        _require(event["reason"] == "operator_pause" and not p["paused"], "R0_PAUSE")
        p["paused"], p["pauseReason"] = True, event["reason"]
        p["lastEpoch"] = max(now, p["lastEpoch"])
        return state
    i = _string(event["attemptId"])
    _require(i in plan.calls, "R0_CALL")
    c = plan.calls[i]
    a = state["accounts"][p["accountId"]]
    if typ in {"OfflineProbeReserved", "OfflineProbeStarted"}:
        _require(now >= p["lastEpoch"], "R0_CLOCK_BACKWARD")
        _require(not p["paused"], "PROBE_STOPPED")
        _require(now < m["expires_at_epoch"], "PROBE_EXPIRED")
        _require(not _account_fenced(state, p["accountId"]), "R0_ACCOUNT_FENCED")
    if typ == "OfflineProbeReserved":
        previous = {j for g, q in state["phases"].items() if g != key for j in q["attempts"]}
        probe_eligible(
            plan, attempt_id=i, history=_history(p), now_epoch=now,
            expires_at_epoch=m["expires_at_epoch"], stopped=p["paused"],
            max_open=m["max_open"], phase_liability=phase_liability(p),
            account_liability=account_liability(state, p["accountId"]),
            account_limit=Liability(a["tokenLimit"], a["costLimit"]),
            prior_grant_attempt_ids=previous,
        )
        p["attempts"][i] = {
            "state": "reserved", "reservedEpoch": now, "startedEpoch": None,
            "reportedTokens": None, "reportedCostUnits": None, "receipt": None,
        }
    else:
        _require(i in p["attempts"], "R0_RESERVATION_MISSING")
        attempt = p["attempts"][i]
        if typ == "OfflineProbeStarted":
            _require(attempt["state"] == "reserved", "R0_ALREADY_STARTED")
            _require(event["requestDigest"] == c.request_hash, "R0_REQUEST_DIGEST")
            _require(all(p["attempts"].get(x.invocation_id, {}).get("startedEpoch") is not None
                         for x in plan.calls.values() if x.wave == c.wave and x.sequence < c.sequence),
                     "R0_SEND_ORDER")
            attempt.update(state="started", startedEpoch=now)
        elif typ == "OfflineProbeSettled":
            outcome = event["outcome"]
            reason = event["reason"]
            _require(reason in REASONS, "R0_REASON")
            _require(attempt["state"] in OPEN, "R0_ALREADY_SETTLED")
            _require(attempt["state"] == "started" or (outcome == "indeterminate" and reason == "worker_lost"),
                     "R0_NOT_STARTED")
            tokens, cost = event["reportedTokens"], event["reportedCostUnits"]
            for value in (tokens, cost):
                if value is not None:
                    _integer(value)
            _require(outcome in {"passed", "failed", "indeterminate"}, "R0_OUTCOME")
            _require(now >= p["lastEpoch"] or outcome == "indeterminate", "R0_CLOCK_BACKWARD")
            evidence = event["evidenceDigest"]
            if evidence is not None:
                _string(evidence, _SHA)
            if outcome == "passed":
                _require(tokens is not None and cost is not None and evidence is not None
                         and reason == "complete", "R0_PASS_EVIDENCE")
            if reason == "worker_lost":
                _require(outcome == "indeterminate" and tokens is None and cost is None
                         and evidence is None, "R0_RECOVERY_EVIDENCE")
            if reason in {"terminal_error", "deadline", "connection_lost", "clock_disagreement"}:
                _require(tokens is None and cost is None, "R0_UNKNOWN_USAGE_REQUIRED")
            overrun = ((tokens is not None and tokens > c.token_limit) or
                       (cost is not None and cost > c.max_cost_units))
            _require(not overrun or outcome != "passed", "R0_OVERRUN_PASS")
            attempt.update(state=outcome, reportedTokens=tokens, reportedCostUnits=cost,
                           receipt=deepcopy(event))
            _require(i not in p["dispositions"], "R0_DUPLICATE_DISPOSITION")
            p["dispositions"][i] = "valid" if outcome == "passed" else outcome
            if c.role == "probe" and outcome != "passed":
                for j in plan.calls:
                    if j not in p["attempts"]:
                        p["dispositions"][j] = "not_sent_gate_failed"
            if overrun:
                p["overrun"] = True
            if outcome != "passed":
                p["paused"] = True
                p["pauseReason"] = p["pauseReason"] or reason
    p["lastEpoch"] = max(now, p["lastEpoch"])
    return state


def unresolved_ids(state):
    return sorted("offline-probe-" + i for p in state["phases"].values()
                  for i, a in p["attempts"].items()
                  if a["state"] in {"reserved", "started", "indeterminate"}
                  or a["reportedTokens"] is None or a["reportedCostUnits"] is None)


class OfflineProbeAggregate:
    """Exclusive ownership of offline-only account budgets and R0 attempt state."""
    KIND = KIND_STREAM
    OWNED_FIELDS = frozenset({"offline_probe.accounts", "offline_probe.phases"})
    REFERENCE_FIELDS = frozenset({"grantId", "accountId", "actorId"})
    reduce = staticmethod(reduce_event)
