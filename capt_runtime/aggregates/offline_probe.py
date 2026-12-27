"""Pure offline R0 account/phase/attempt aggregate and liability projection."""
from __future__ import annotations

from copy import deepcopy
import json
from types import MappingProxyType

from ..manifest_execution_contract import Liability, _SHA, _integer, _require, _string
from ..manifest_probe_authority import manifest_bytes
from ..manifest_route_probe import ProbeAttempt, ProbeCall, ProbePlan, probe_eligible
from .. import offline_probe_sse as wire

STREAM = "offline_probe-manhattan-r0"
KIND_STREAM = "offline_manifest_probe"
OPEN = {"reserved", "started"}
EVENTS = frozenset({
    "OfflineProbeAccountOpened", "OfflineProbePhaseAttached", "OfflineProbeReserved",
    "OfflineProbeStarted", "OfflineProbeSettled", "OfflineProbePaused", "OfflineProbeWireChunk",
})
# Fixed codes, not provider exception strings (which may contain credentials).
REASONS = frozenset({
    "complete", "invalid_response", "terminal_error", "deadline", "connection_lost",
    "price_or_route_refusal", "worker_lost", "clock_disagreement", "operator_pause",
    "unknown_usage", "dispatch_fenced", "wire_malformed", "wire_bound",
    "route_mismatch", "cutoff_below_limit", "zero_usage", "price_overrun", "provider_cutoff", "reserved_without_start", "usage_content_conflict", "send_not_attempted",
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
                     MappingProxyType(calls), tuple(m["accepted_model_names"]),
                     tuple(m["accepted_provider_names"]), m["deadline_ceiling_seconds"])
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
        if (a["state"] in OPEN or a["state"] == "indeterminate" or
                (a["state"] == "failed" and a["receipt"]["reason"] in
                 {"terminal_error", "price_or_route_refusal"})):
            tokens = max(c.token_limit, tokens or 0)
            cost = max(c.max_cost_units, cost or 0)
        else:
            tokens = c.token_limit if tokens is None else tokens
            cost = c.max_cost_units if cost is None else cost
        if "wire" in a:
            tokens = max(tokens, a["wire"]["observedTokens"] or 0)
            cost = max(cost, a["wire"]["observedCostUnits"] or 0)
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
    return (a.get("refusal") is not None or total.tokens > a["tokenLimit"] or total.cost_units > a["costLimit"]
            or any(p["overrun"] for p in state["phases"].values() if p["accountId"] == account_id))


def _stop_phase(phase, plan, reason, ending="not_sent_phase_ended"):
    """Never overwrite a first disposition, including a prior probe gate failure."""
    phase["paused"] = True
    phase["pauseReason"] = phase["pauseReason"] or reason
    for j in plan.calls:
        if j not in phase["attempts"]:
            phase["dispositions"].setdefault(j, ending)
        else:
            attempt = phase["attempts"][j]
            if attempt["state"] == "reserved" and attempt["startedEpoch"] is None:
                # In this offline seam no transport can be reached before a
                # durable start. Reserved-only is positive proof of no send
                # within that boundary, not a claim about external providers.
                _require(j not in phase["dispositions"], "R0_DUPLICATE_DISPOSITION")
                attempt.update(state="reissue_exhausted", reportedTokens=0, reportedCostUnits=0,
                               receipt={"attemptId": j, "outcome": "reissue_exhausted",
                                        "ending": "reissue_exhausted", "probePassed": False,
                                        "reportedTokens": 0, "reportedCostUnits": 0,
                                        "reason": "reserved_without_start", "stopReason": reason,
                                        "reservedEpoch": attempt["reservedEpoch"]})
                phase["dispositions"][j] = "reissue_exhausted"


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
        _require(state["accounts"][m["account_identity"]].get("refusal") is None, "R0_ACCOUNT_FENCED")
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
        _require(event["reason"] in {"operator_pause", "grant_expired", "grant_revoked", "worker_fault", "startup_recovery"} and not p["paused"], "R0_PAUSE")
        _stop_phase(p, plan, event["reason"])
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
            if event.get("streamMode") is not None:
                _require(event["streamMode"] in {"offline_pipe_sse", "offline_pipe_sse_v2"}, "WIRE_MODE")
                attempt["wire"] = wire.initial(c.token_limit, normalize_cost=event["streamMode"] == "offline_pipe_sse_v2")
        elif typ == "OfflineProbeWireChunk":
            _require(attempt["state"] == "started" and "wire" in attempt, "WIRE_NOT_STARTED")
            _require(now >= p["lastEpoch"], "R0_CLOCK_BACKWARD")
            attempt["wire"] = wire.ingest(attempt["wire"], wire.decode(event["dataBase64"]), event["sequence"])
            observed = attempt["wire"]
            generation = observed["generationId"]
            if generation is not None and any(
                    other.get("wire", {}).get("generationId") == generation
                    for other_phase in state["phases"].values()
                    for other in other_phase["attempts"].values()
                    if other is not attempt):
                observed["terminal"] = "malformed"
            if (observed["unboundedUsage"] or (observed["observedTokens"] or 0) > c.token_limit
                    or (observed["observedCostUnits"] or 0) > c.max_cost_units):
                p["overrun"] = True
                _stop_phase(p, plan, "overrun", "not_sent_gate_failed" if c.role == "probe" else "not_sent_phase_ended")
            refusal = observed["refusal"]
            if refusal in {"key_refusal", "balance_refusal"}:
                a.setdefault("refusal", refusal)
                for q in state["phases"].values():
                    if q["accountId"] == p["accountId"]:
                        _, other_plan = project(q["manifestRaw"])
                        _stop_phase(q, other_plan, refusal)
            elif refusal == "request_refusal":
                _stop_phase(p, plan, refusal)
            usage = observed["usage"]
            if (usage is not None and usage["cost"] is not None and
                    usage["cost"] > usage["prompt"] * c.prompt_rate_units + usage["completion"] * c.completion_rate_units):
                _stop_phase(p, plan, "price_overrun", "not_sent_gate_failed" if c.role == "probe" else "not_sent_phase_ended")
            if ((observed["model"] is not None and observed["model"] not in m["accepted_model_names"])
                    or (observed["provider"] is not None and observed["provider"] not in m["accepted_provider_names"])):
                _stop_phase(p, plan, "route_mismatch", "not_sent_gate_failed" if c.role == "probe" else "not_sent_phase_ended")
        elif typ == "OfflineProbeSettled":
            outcome = event["outcome"]
            reason = event["reason"]
            _require(reason in REASONS, "R0_REASON")
            _require(attempt["state"] in OPEN, "R0_ALREADY_SETTLED")
            never_started = attempt["state"] == "reserved" and attempt["startedEpoch"] is None
            _require(attempt["state"] == "started" or
                     (never_started and outcome == "reissue_exhausted" and reason == "reserved_without_start"),
                     "R0_NOT_STARTED")
            if reason == "reserved_without_start":
                _require(never_started and outcome == "reissue_exhausted"
                         and event["reportedTokens"] == event["reportedCostUnits"] == 0
                         and event["evidenceDigest"] is None, "R0_RESERVED_PROOF")
            tokens, cost = event["reportedTokens"], event["reportedCostUnits"]
            for value in (tokens, cost):
                if value is not None:
                    _integer(value)
            _require(outcome in {"passed", "failed", "indeterminate", "reissue_exhausted"}, "R0_OUTCOME")
            _require(now >= p["lastEpoch"] or outcome == "indeterminate", "R0_CLOCK_BACKWARD")
            evidence = event["evidenceDigest"]
            if evidence is not None:
                _string(evidence, _SHA)
            if outcome == "passed":
                _require(tokens is not None and cost is not None and evidence is not None
                         and reason == "complete", "R0_PASS_EVIDENCE")
            if outcome == "reissue_exhausted":
                _require((never_started and reason == "reserved_without_start") or
                         ("wire" in attempt and tokens == cost == 0 and
                          (evidence is not None or reason == "send_not_attempted")),
                         "R0_ZERO_PROOF")
            if reason in {"unknown_usage", "invalid_response", "route_mismatch", "cutoff_below_limit",
                          "zero_usage", "price_overrun", "provider_cutoff", "usage_content_conflict"}:
                _require(outcome == "failed" and evidence is not None, "R0_COMPLETION_EVIDENCE")
            if event.get("recovered") is True:
                _require("wire" in attempt and (attempt["wire"]["terminal"] is not None
                         or wire.complete_usage(attempt["wire"])), "WIRE_RECOVERY_MODE")
            if "wire" in attempt:
                faults = {"deadline", "connection_lost", "dispatch_fenced", "clock_disagreement",
                          "worker_lost", "wire_bound", "send_not_attempted"}
                fault = reason if reason in faults else None
                if attempt["wire"]["terminal"] is not None:
                    _require(fault is None or fault in {"worker_lost", "clock_disagreement"},
                             "WIRE_TERMINAL_ALREADY_RECORDED")
                    # Recovery of a terminal stream must reconstruct its actual verdict.
                    _require(fault != "worker_lost", "WIRE_RECOVER_TERMINAL")
                expected = wire.decision(attempt["wire"], m, c, fault)
                _require((outcome, tokens, cost, evidence, reason) == expected, "WIRE_SETTLEMENT_EVIDENCE")
            elif reason == "send_not_attempted":
                _require(False, "WIRE_UNSENT_PROOF")
            elif reason == "unknown_usage":
                _require(tokens != 0 or cost != 0, "R0_UNKNOWN_ZERO_PROOF")
            elif reason == "worker_lost":
                _require(outcome == "indeterminate" and tokens is None and cost is None
                         and evidence is None, "R0_RECOVERY_EVIDENCE")
            if reason in {"deadline", "connection_lost", "clock_disagreement"}:
                _require(tokens is None and cost is None, "R0_UNKNOWN_USAGE_REQUIRED")
            overrun = ((tokens is not None and tokens > c.token_limit) or
                       (cost is not None and cost > c.max_cost_units))
            rate_overrun = tokens is not None and cost is not None and cost * c.token_limit > tokens * c.max_cost_units
            _require(not (overrun or rate_overrun) or outcome != "passed", "R0_OVERRUN_PASS")
            # Legacy outcome is the qualification verdict, not C15's ending.
            # Both are derived on replay; completed responses can fail route checks.
            ending = ("valid" if outcome == "passed" or reason in
                      {"unknown_usage", "invalid_response", "route_mismatch", "zero_usage", "price_overrun", "usage_content_conflict"} else outcome)
            receipt = dict(deepcopy(event), ending=ending, probePassed=outcome == "passed")
            if "wire" in attempt:
                w = attempt["wire"]
                u = w["usage"] or {}
                reasoning = u.get("reasoning")
                receipt.update(generationId=w["generationId"], finishReason=w["finish"], refusal=w["refusal"],
                               inputTokens=u.get("prompt"), completionTokens=u.get("completion"),
                               reasoningTokens=reasoning,
                               outputTokens=(u["completion"] - reasoning if reasoning is not None else None))
            attempt.update(state=outcome, reportedTokens=tokens, reportedCostUnits=cost,
                           receipt=receipt)
            _require(i not in p["dispositions"], "R0_DUPLICATE_DISPOSITION")
            p["dispositions"][i] = ending
            if event.get("grantStateAtSettlement") == "revoked":
                _stop_phase(p, plan, "grant_revoked")
            elif event.get("grantExpiredAtSettlement") is True:
                _stop_phase(p, plan, "grant_expired")
            if c.role == "probe" and outcome != "passed":
                _stop_phase(p, plan, reason, "not_sent_gate_failed")
            if overrun:
                p["overrun"] = True
            if overrun or rate_overrun or reason in {"route_mismatch", "price_or_route_refusal", "worker_lost",
                                     "dispatch_fenced", "clock_disagreement", "reserved_without_start"}:
                _stop_phase(p, plan, reason)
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
