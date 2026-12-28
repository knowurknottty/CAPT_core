"""Pure offline R0 account/phase/attempt aggregate and liability projection."""
from __future__ import annotations

from copy import deepcopy
import json
import base64
import binascii
from dataclasses import asdict
from .. import provider_http_evidence as http
from .. import manifest_native_record_wait as native_wait
from types import MappingProxyType

from ..manifest_execution_contract import ManifestDenied, Liability, _SHA, _integer, _require, _string, digest
from ..manifest_probe_authority import manifest_bytes
from ..manifest_route_probe import ProbeAttempt, ProbeCall, ProbePlan, probe_eligible
from .. import offline_probe_sse as wire
from ..offline_probe_http import request_header, REQUEST_LIMIT, lookup_frame

STREAM = "offline_probe-manhattan-r0"
KIND_STREAM = "offline_manifest_probe"
OPEN = {"reserved", "started"}
EVENTS = frozenset({
    "OfflineProbeAccountOpened", "OfflineProbeAccountReopened", "OfflineProbePhaseAttached", "OfflineProbeReserved",
    "OfflineProbeStarted", "OfflineProbeSettled", "OfflineProbePaused", "OfflineProbeWireChunk", "OfflineProbeHTTPObservation",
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
    from ..manifest_provider_authority import KIND as PROVIDER_KIND, NATIVE_KIND, provider_manifest_bytes
    build = provider_manifest_bytes if m.get("schema") in {PROVIDER_KIND,NATIVE_KIND} else manifest_bytes
    extras = {"approval_key_digest": m["approval_key_digest"]} if build is provider_manifest_bytes else {}
    if m.get("schema")==NATIVE_KIND:
        extras["count_binding"]=m["native_count_binding"]
    expected = build(
        plan, manifest_id=m["manifest_id"], code_commit=m["code_commit"],
        credential_identity=m["credential_identity"], account_identity=m["account_identity"],
        expires_at_epoch=m["expires_at_epoch"], max_open=m["max_open"], **extras,
    )
    _require(expected == raw.encode() and len(calls) == 99, "R0_LEDGER_MANIFEST")
    return m, plan


def provider_receipt(phase, invocation_id):
    """Project one receipt from verified replay; C15 ending is not J13 completion."""
    a = phase["attempts"].get(invocation_id)
    disposition = phase["dispositions"].get(invocation_id)
    n = a.get("http", {}).get("nativeRecordWait") if a else None
    waiting = bool(n and n["outcome"] == "pending")
    return {"status": "recorded" if disposition is not None and not waiting else "pending",
            "receipt": deepcopy(a["receipt"]) if a else None, "disposition": disposition}


def native_record_completion_report(phase):
    """Read-only record evidence census; accepts verified replay, not raw client data.

    A complete census is not route qualification, execution authority, or
    proof of precision, latency, throughput, or concurrent in-flight timing.
    """
    m, plan = project(phase["manifestRaw"])
    _require(m.get("native_count_binding") is not None, "J13_COUNT_BINDING")
    _require(set(phase["attempts"]) <= set(plan.calls)
             and set(phase["dispositions"]) <= set(plan.calls), "J13_COUNT_COVERAGE")
    rows = []
    for i, c in sorted(plan.calls.items(), key=lambda pair: pair[1].sequence):
        a = phase["attempts"].get(i)
        ending = phase["dispositions"].get(i)
        h = a.get("http", {}) if a else {}
        n = h.get("nativeRecordWait")
        receipt = (a.get("receipt") or {}) if a else {}
        if n:
            outcome = n["outcome"]
            _require(outcome in {"pending", "passed", "failed", "missing"}, "J13_RECORD_STATE")
            if outcome == "passed" and (receipt.get("probePassed") is not True or ending != "valid"):
                outcome = "failed"
        elif h.get("nativeRecordUnavailable"):
            outcome = "missing"
        elif ending is not None:
            outcome = "not_qualified"
        else:
            outcome = "pending"
        rows.append({"invocationId": i, "role": c.role, "ending": ending,
                     "recordOutcome": outcome})
    counts = {key: sum(row["recordOutcome"] == key for row in rows)
              for key in ("pending", "passed", "failed", "missing", "not_qualified")}
    return {"phaseManifestDigest": digest(phase["manifestRaw"].encode()),
            "expectedCalls": len(plan.calls), "counts": counts, "rows": rows,
            "allNativeRecordChecksPassed": counts["passed"] == len(plan.calls)
                                           and not phase["overrun"],
            "overrun": phase["overrun"]}


def _http_wait(a):
    raw = a.get("http", {}).get("wait")
    return http.ErrorWait(**dict(raw, head=http.HTTPHead(**raw["head"]))) if raw else None


def _native_wait(attempt):
    raw = attempt.get("http", {}).get("nativeRecordWait")
    return native_wait.NativeRecordWait(**raw) if raw else None


def _history(phase):
    result = {}
    for i, a in phase["attempts"].items():
        w = _http_wait(a)
        n = _native_wait(a)
        state = a["state"]
        if n and state == "passed" and n.outcome != "passed":
            state = "record_wait" if n.outcome == "pending" else "failed"
        if a.get("http",{}).get("nativeRecordUnavailable") and state=="passed":
            state="failed"
        result[i] = ProbeAttempt(state, a["reportedTokens"],
                                 w.cost_units if w and w.cost_settleable else a["reportedCostUnits"],
                                 bool(w and w.cost_settleable))
    return result


def phase_liability(phase) -> Liability:
    _, plan = project(phase["manifestRaw"])
    t = u = 0
    for i, a in phase["attempts"].items():
        c = plan.calls[i]
        tokens, cost = a["reportedTokens"], a["reportedCostUnits"]
        if "http" in a and (not a["http"].get("stream") or a["http"].get("wait") is not None):
            w = _http_wait(a)
            # Native counts are not an established charter-token conversion.
            # Keep the full token hold, never discard observed native usage.
            proven_zero = (a["http"].get("stream") and w and w.ending == "reissue_exhausted"
                           and not w.record_conflict and not w.output_observed
                           and not (a.get("wire", {}).get("observedTokens") or 0))
            t += 0 if proven_zero else max(c.token_limit, a.get("wire", {}).get("observedTokens") or 0,
                    ((w.native_prompt or 0) + (w.native_completion or 0) + (w.native_reasoning or 0)) if w else 0)
            u += max(w.cost_units, a.get("wire", {}).get("observedCostUnits") or 0) if w and w.cost_settleable else max(c.max_cost_units, (w.cost_units or 0) if w else 0, a.get("wire", {}).get("observedCostUnits") or 0)
            continue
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
        n = _native_wait(a)
        if a.get("http",{}).get("nativeRecordUnavailable"):
            tokens=max(tokens,c.token_limit)
            cost=max(cost,c.max_cost_units)
        if n:
            # Pending or missing record leaves the full hold. Complete
            # observations can never shrink below prior observed maxima.
            if n.outcome in {"pending", "missing"}:
                tokens=max(tokens,c.token_limit)
                cost=max(cost,c.max_cost_units)
            tokens=max(tokens,n.held_tokens or 0)
            cost=max(cost,n.held_cost or 0)
            t+=tokens
            u+=cost
            continue
        for record in a.get("http",{}).get("lookupAttempts",[]):
            evidence=record.get("evidence")
            if evidence:
                cost=max(cost,evidence["costUnits"] or 0)
                tokens=max(tokens,(evidence["normalizedPrompt"] or 0)+(evidence["normalizedCompletion"] or 0))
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
        if event.get("providerBound") is True:
            state["accounts"][key]["providerBound"] = True
        return state
    if typ=="OfflineProbeAccountReopened":
        from ..manifest_account_reopen import check_reopening_state,verify_reopening
        statement=event["statement"]
        now=_integer(event["nowEpoch"],1)
        phase=check_reopening_state(state,statement,now)
        public=base64.b64decode(phase["providerApprovalPublicKey"],validate=True)
        message_digest=verify_reopening(statement,signature_b64=event["signature"],public_key=public,now=now)
        account=state["accounts"][statement["accountId"]]
        account.setdefault("reopenHistory",[]).append({"messageDigest":message_digest,
            "refusalDigest":account["refusalDigest"],"oldCredentialIdentity":statement["oldCredentialIdentity"],
            "newCredentialIdentity":statement["newCredentialIdentity"],"ledgerSequence":statement["ledgerSequence"]})
        account["credentialIdentity"]=statement["newCredentialIdentity"]
        del account["refusal"],account["refusalDigest"],account["refusalGrantId"]
        return state
    key = _string(event["grantId"])
    now = _integer(event["nowEpoch"], 1)
    if typ == "OfflineProbePhaseAttached":
        m, _ = project(event["manifestRaw"])
        _require(key not in state["phases"], "R0_PHASE_EXISTS")
        _require(m["account_identity"] in state["accounts"], "R0_ACCOUNT_MISSING")
        _require(state["accounts"][m["account_identity"]].get("refusal") is None, "R0_ACCOUNT_FENCED")
        _require(now < m["expires_at_epoch"], "R0_EXPIRED")
        provider_mode = m.get("mode") == "provider-only"
        _require(provider_mode == state["accounts"][m["account_identity"]].get("providerBound", False),
                 "R0_ACCOUNT_MODE")
        proof_fields = {"providerApprovalSignature", "providerApprovalPublicKey"}
        _require(proof_fields <= event.keys() if provider_mode else not proof_fields.intersection(event),
                 "R0_PROVIDER_ATTACH_PROOF")
        state["phases"][key] = {
            "manifestRaw": event["manifestRaw"], "accountId": m["account_identity"],
            "actorId": _string(event["actorId"]), "attempts": {}, "dispositions": {}, "paused": False,
            "overrun": False, "lastEpoch": now, "pauseReason": None,
        }
        if provider_mode:
            account=state["accounts"][m["account_identity"]]
            _require(account.setdefault("credentialIdentity",m["credential_identity"])==m["credential_identity"],
                     "R0_ACCOUNT_CREDENTIAL")
            state["phases"][key].update({field:event[field] for field in proof_fields})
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
            provider_mode = m.get("mode") == "provider-only"
            _require(provider_mode == (event.get("streamMode")=="provider_https_v1"),
                     "R0_PROVIDER_STREAM_MODE")
            _require(attempt["state"] == "reserved", "R0_ALREADY_STARTED")
            _require(event["requestDigest"] == c.request_hash, "R0_REQUEST_DIGEST")
            _require(all(p["attempts"].get(x.invocation_id, {}).get("startedEpoch") is not None
                         for x in plan.calls.values() if x.wave == c.wave and x.sequence < c.sequence),
                     "R0_SEND_ORDER")
            attempt.update(state="started", startedEpoch=now)
            if event.get("streamMode") is not None:
                _require(event["streamMode"] in {"offline_pipe_sse", "offline_pipe_sse_v2", "offline_http_error_v1", "offline_http_sse_v1", "offline_http_request_v1", "offline_https_request_v1", "offline_https_request_v2", "offline_https_request_v3", "provider_https_v1"}, "WIRE_MODE")
                if event["streamMode"] == "offline_http_error_v1":
                    attempt["http"] = {"head": None, "wait": None}
                elif event["streamMode"] in {"offline_http_sse_v1", "offline_http_request_v1", "offline_https_request_v1", "offline_https_request_v2", "offline_https_request_v3", "provider_https_v1"}:
                    attempt["http"] = {"head": None, "wait": None, "stream": True,
                                       "framingValid": False, "streamErrorEpoch": None}
                    attempt["wire"] = wire.initial(c.token_limit, normalize_cost=True)
                    attempt["wire"]["errorEvent"] = None
                    if event["streamMode"] in {"offline_http_request_v1", "offline_https_request_v1", "offline_https_request_v2", "offline_https_request_v3", "provider_https_v1"}:
                        attempt["http"].update(requestRequired=True, request=None)
                        if event["streamMode"] in {"offline_https_request_v1", "offline_https_request_v2", "offline_https_request_v3", "provider_https_v1"}:
                            attempt["http"]["tlsRequired"] = True
                        if event["streamMode"] in {"offline_https_request_v2", "offline_https_request_v3", "provider_https_v1"}:
                            attempt["http"].update(lookupRequired=True, lookupAttempts=[])
                        if event["streamMode"] in {"offline_https_request_v3","provider_https_v1"}:
                            attempt["http"]["ordinaryAbandonNoStop"] = True
                        if event["streamMode"] == "provider_https_v1":
                            attempt["http"]["providerTransport"] = True
                else:
                    attempt["wire"] = wire.initial(c.token_limit, normalize_cost=event["streamMode"] == "offline_pipe_sse_v2")
        elif typ == "OfflineProbeHTTPObservation":
            _http_observation(state, p, plan, c, attempt, event, now)
        elif typ == "OfflineProbeWireChunk":
            _require(attempt["state"] == "started" and "wire" in attempt, "WIRE_NOT_STARTED")
            _require(now >= p["lastEpoch"], "R0_CLOCK_BACKWARD")
            if "http" in attempt:
                _require(_http_sse_ready(attempt), "HTTP_SSE_HEAD_REQUIRED")
            attempt["wire"] = wire.ingest(attempt["wire"], wire.decode(event["dataBase64"]), event["sequence"])
            observed = attempt["wire"]
            generation = observed["generationId"]
            if generation is not None and any(
                    (other.get("wire", {}).get("generationId") == generation or
                     (other.get("http", {}).get("head") or {}).get("generation_id") == generation)
                    for other_phase in state["phases"].values()
                    for other in other_phase["attempts"].values()
                    if other is not attempt):
                observed["terminal"] = "malformed"
            if "http" in attempt and observed["terminal"] == "error":
                attempt["http"]["streamErrorEpoch"] = now
            if (observed["unboundedUsage"] or (observed["observedTokens"] or 0) > c.token_limit
                    or (observed["observedCostUnits"] or 0) > c.max_cost_units):
                p["overrun"] = True
                _stop_phase(p, plan, "overrun", "not_sent_gate_failed" if c.role == "probe" else "not_sent_phase_ended")
            refusal = observed["refusal"]
            if refusal in {"key_refusal", "balance_refusal"}:
                if a.get("refusal") is None:
                    a["refusal"]=refusal
                    if attempt.get("http",{}).get("providerTransport"):
                        from ..contracts import digest as payload_digest
                        a["refusalDigest"]=payload_digest(event)
                        a["refusalGrantId"]=event["grantId"]
                for q in state["phases"].values():
                    if q["accountId"] == p["accountId"]:
                        _, other_plan = project(q["manifestRaw"])
                        _stop_phase(q, other_plan, refusal)
            elif refusal == "request_refusal":
                _stop_phase(p, plan, refusal)
            usage = observed["usage"]
            if (m.get("native_count_binding") is None and usage is not None and usage["cost"] is not None and
                    usage["cost"] > usage["prompt"] * c.prompt_rate_units + usage["completion"] * c.completion_rate_units):
                _stop_phase(p, plan, "price_overrun", "not_sent_gate_failed" if c.role == "probe" else "not_sent_phase_ended")
            if ((observed["model"] is not None and observed["model"] not in m["accepted_model_names"])
                    or (observed["provider"] is not None and observed["provider"] not in m["accepted_provider_names"])):
                _stop_phase(p, plan, "route_mismatch", "not_sent_gate_failed" if c.role == "probe" else "not_sent_phase_ended")
        elif typ == "OfflineProbeSettled":
            _require("http" not in attempt or (_http_sse_ready(attempt) and
                     attempt["wire"]["terminal"] != "error" and attempt["http"]["wait"] is None
                     and event["reason"] != "send_not_attempted"), "HTTP_LEGACY_SETTLEMENT")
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
            rate_overrun = (m.get("native_count_binding") is None and tokens is not None and cost is not None
                            and cost * c.token_limit > tokens * c.max_cost_units)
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
            if (m.get("native_count_binding") is not None and ending=="valid"
                    and attempt.get("http",{}).get("providerTransport")):
                generation=receipt.get("generationId")
                if type(generation) is str and http.GENERATION_ID.fullmatch(generation):
                    attempt["http"]["nativeRecordWait"]=asdict(native_wait.start_wait(generation,ended_epoch=now))
                else:
                    # A valid stream without a usable record ID cannot
                    # qualify or release its full prospective liability.
                    attempt["http"]["nativeRecordUnavailable"]=True
                    if c.role=="probe":
                        _stop_phase(p,plan,"native_record_missing_id","not_sent_gate_failed")
                receipt["probePassed"]=False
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


def _http_bytes(value):
    _require(type(value) is str and len(value) <= 174764, "HTTP_BODY_BOUND")
    try:
        raw = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error) as exc:
        from ..manifest_execution_contract import ManifestDenied
        raise ManifestDenied("HTTP_BODY_BASE64") from exc
    _require(len(raw) <= http.ERROR_BODY_LIMIT and base64.b64encode(raw).decode() == value,
             "HTTP_BODY_BOUND")
    return raw


def _http_sse_ready(attempt):
    h = attempt.get("http", {})
    head = h.get("head") or {}
    content = head.get("content_type") or ""
    return bool(h.get("stream") and h.get("framingValid") and head.get("status") == 200
                and content.split(";", 1)[0].strip().lower() == "text/event-stream")


def _successful_lookup_id(attempt):
    h=attempt.get("http",{})
    receipt=attempt.get("receipt") or {}
    if h.get("providerTransport") and not h.get("wait") and receipt.get("ending")=="valid":
        return receipt.get("generationId")
    return None


def _native_observation(p,plan,c,attempt,n):
    attempt["http"]["nativeRecordWait"]=asdict(n)
    attempt["receipt"]["probePassed"]=(attempt["state"]=="passed" and n.outcome=="passed")
    if n.stop_model or (c.role=="probe" and n.outcome in {"failed","missing"}):
        _stop_phase(p,plan,"native_record_"+n.outcome,
                    "not_sent_gate_failed" if c.role=="probe" else "not_sent_phase_ended")
    if ((n.held_tokens is not None and n.held_tokens>c.token_limit)
            or (n.held_cost is not None and n.held_cost>c.max_cost_units)):
        p["overrun"]=True


def _http_observation(state, p, plan, c, attempt, event, now):
    """Versioned scratch-only observations; endings and cost derived on replay."""
    _require("http" in attempt and now >= p["lastEpoch"], "HTTP_LEDGER_STATE")
    h = attempt["http"]
    kind = event["observation"]
    fields = {"head": {"status", "generationId", "contentType", "observedEpoch"},
              "error": {"dataBase64", "bodyComplete"},
              "record": {"status", "dataBase64"}, "expire": set(), "abandon": set()}
    if h.get("requestRequired"):
        fields["request"] = {"requestDigest", "requestBytes", "headerDigest", "frameDigest"}
        fields["unsent"] = set()
        if h.get("providerTransport"):
            fields["request"] = {"requestDigest","requestBytes","publicHeaderDigest",
                                 "accountIdentity","credentialIdentity"}
            if "connectedToSendMs" in event:
                _integer(event["connectedToSendMs"],0,2**53-1)
                fields["request"].add("connectedToSendMs")
        if h.get("tlsRequired"):
            fields["request"] |= {"tlsPeerDigest", "tlsVersion", "tlsHost"}
    if h.get("lookupRequired"):
        del fields["record"]
        fields["lookup_start"] = {"lookupSequence", "lookupRequestDigest", "tlsPeerDigest"}
        fields["lookup_result"] = {"lookupSequence", "lookupStatus", "dataBase64", "bodyComplete"}
        fields["lookup_abandon"] = {"lookupSequence"}
        if h.get("providerTransport"):
            fields["lookup_start"] |= {"publicHeaderDigest","accountIdentity","credentialIdentity",
                                       "tlsHost","tlsVersion"}
    if h.get("stream"):
        fields["head"] = fields["head"] | {"framingValid"}
        fields["stream_error"] = set()
    _require(kind in fields and set(event) == fields[kind] |
             {"eventType", "grantId", "attemptId", "nowEpoch", "observation"}, "HTTP_EVENT_FIELDS")
    w = _http_wait(attempt)
    prior_stop=w.stop_scope if w else None
    n = _native_wait(attempt)
    if kind == "expire" and n is not None:
        _require(n is not None and n.outcome=="pending" and now>=n.cutoff_epoch,
                 "J13_RECORD_WAIT_NOT_DUE")
        _native_observation(p,plan,c,attempt,native_wait.expire(n,now=now))
        return
    if kind == "lookup_start":
        success_id=_successful_lookup_id(attempt)
        generation=w.generation_id if w else success_id
        _require(generation is not None and h["request"] is not None,"HTTP_LOOKUP_STATE")
        entries = h["lookupAttempts"]
        _require(n is not None or not success_id or not entries,"HTTP_LOOKUP_CADENCE")
        if n is not None:
            n=native_wait.begin_lookup(n,now=now)
            _require(n.sequence==event["lookupSequence"],"J13_RECORD_LOOKUP_SEQUENCE")
        _require(len(entries) < 256 and event["lookupSequence"] == len(entries)+1
                 and (not entries or (entries[-1]["outcome"] is not None and now >= entries[-1]["epoch"]+5)),
                 "HTTP_LOOKUP_CADENCE")
        entry={"sequence": event["lookupSequence"], "epoch": now,
               "requestDigest": event["lookupRequestDigest"], "peerDigest": event["tlsPeerDigest"],
               "outcome": None}
        if h.get("providerTransport"):
            from ..manifest_provider_transport import provider_lookup_header
            _require(event["lookupRequestDigest"]==digest(generation.encode())
                     and event["publicHeaderDigest"]==digest(provider_lookup_header(generation))
                     and event["accountIdentity"]==h["request"]["accountIdentity"]
                     and event["credentialIdentity"]==h["request"]["credentialIdentity"]
                     and event["tlsHost"]=="openrouter.ai"
                     and event["tlsVersion"] in {"TLSv1.2","TLSv1.3"},"HTTP_LOOKUP_IDENTITY")
            _string(event["tlsPeerDigest"],_SHA)
            entry.update({k:event[k] for k in ("publicHeaderDigest","accountIdentity","credentialIdentity","tlsHost","tlsVersion")})
        else:
            _require(event["lookupRequestDigest"] == digest(lookup_frame(w.generation_id))
                     and event["tlsPeerDigest"] == h["request"]["tlsPeerDigest"], "HTTP_LOOKUP_IDENTITY")
        entries.append(entry)
        if n is not None:
            attempt["http"]["nativeRecordWait"]=asdict(n)
        return
    if kind in {"lookup_result","lookup_abandon"} and n is not None:
        entries=h["lookupAttempts"]
        _require(bool(entries) and entries[-1]["sequence"]==event["lookupSequence"]
                 and entries[-1]["outcome"] is None,"HTTP_LOOKUP_STATE")
        entry=entries[-1]
        if kind=="lookup_abandon":
            n=native_wait.abandon_lookup(n,now=now,sequence=event["lookupSequence"])
            entry.update(outcome="abandoned",resultEpoch=now)
        else:
            raw=_http_bytes(event["dataBase64"])
            from ..manifest_prompt_counts import project_count_binding
            m,_=project(p["manifestRaw"])
            counts=project_count_binding(m["native_count_binding"],plan)
            n,evidence=native_wait.observe_lookup(n,sequence=event["lookupSequence"],now=now,
                status=event["lookupStatus"],raw=raw,body_complete=event["bodyComplete"],
                count_record=counts[c.invocation_id],plan=plan,
                stream_usage=attempt["wire"]["usage"] or {},stream_cost=attempt["reportedCostUnits"])
            entry.update(status=event["lookupStatus"],bodyComplete=event["bodyComplete"],
                         responseDigest=digest(raw),resultEpoch=now,
                         outcome=("success_record" if evidence and evidence["recordComplete"] else
                                  "partial_record" if evidence else "unqualified"))
            if evidence is not None:
                entry["evidence"]=evidence
        _native_observation(p,plan,c,attempt,n)
        return
    if kind in {"lookup_result","lookup_abandon"} and _successful_lookup_id(attempt):
        entries=h["lookupAttempts"]
        _require(len(entries)==1 and entries[0]["sequence"]==event["lookupSequence"]
                 and entries[0]["outcome"] is None,"HTTP_LOOKUP_STATE")
        entry=entries[0]
        if kind=="lookup_abandon":
            entry.update(outcome="abandoned",resultEpoch=now)
            return
        status=event["lookupStatus"]
        if status is not None:_integer(status,200,599)
        _require(type(event["bodyComplete"]) is bool and
                 (status is not None or not event["bodyComplete"]),"HTTP_LOOKUP_STATE")
        raw=_http_bytes(event["dataBase64"])
        entry.update(status=status,bodyComplete=event["bodyComplete"],responseDigest=digest(raw),
                     resultEpoch=now,outcome="unqualified")
        if status==200 and event["bodyComplete"]:
            try:
                evidence=http.successful_record(status,raw,_successful_lookup_id(attempt),
                    stream_usage=attempt["wire"]["usage"] or {},stream_cost=attempt["reportedCostUnits"])
            except ManifestDenied:
                return
            entry.update(outcome="success_record",evidence=evidence)
            if "mismatch" in evidence["comparisons"].values():
                _stop_phase(p,plan,"generation_record_mismatch",
                            "not_sent_gate_failed" if c.role=="probe" else "not_sent_phase_ended")
            normalized_total=((evidence["normalizedPrompt"] or 0)+(evidence["normalizedCompletion"] or 0))
            if normalized_total>c.token_limit or (evidence["costUnits"] or 0)>c.max_cost_units:
                p["overrun"]=True
                _stop_phase(p,plan,"generation_record_overrun")
        return
    if kind == "request":
        _require(attempt["state"] == "started" and h["request"] is None and h["head"] is None
                 and w is None, "HTTP_REQUEST_STATE")
        _require(event["requestDigest"] == c.request_hash, "R0_REQUEST_DIGEST")
        size = _integer(event["requestBytes"], 1, REQUEST_LIMIT)
        if h.get("providerTransport"):
            from ..manifest_provider_transport import provider_request_header
            m,_=project(p["manifestRaw"])
            _require(c.role=="probe" or all(p["attempts"].get(row.invocation_id,{}).get("startedEpoch") is not None
                     for row in plan.calls.values() if row.role!="probe"),"R0_BURST_PRESTART_REQUIRED")
            _require(event["publicHeaderDigest"]==digest(provider_request_header(size))
                     and event["accountIdentity"]==m["account_identity"]
                     and event["credentialIdentity"]==m["credential_identity"],"HTTP_PROVIDER_REQUEST_BINDING")
        else:
            _require(event["headerDigest"] == digest(request_header(size)), "HTTP_REQUEST_HEADER")
            _string(event["frameDigest"], _SHA)
        if h.get("tlsRequired"):
            _require(event["tlsHost"] == ("openrouter.ai" if h.get("providerTransport") else "fixture.invalid") and event["tlsVersion"] in {"TLSv1.2", "TLSv1.3"},
                     "HTTP_TLS_PEER")
            _string(event["tlsPeerDigest"], _SHA)
        h["request"] = {k: event[k] for k in fields["request"]}
        return
    if kind == "unsent":
        _require(attempt["state"] == "started" and h["request"] is None and h["head"] is None
                 and w is None and attempt["wire"]["sequence"] == 0, "HTTP_UNSENT_PROOF")
        attempt.update(state="reissue_exhausted", reportedTokens=0, reportedCostUnits=0,
                       receipt={"attemptId": c.invocation_id, "ending": "reissue_exhausted",
                                "outcome": "reissue_exhausted", "reason": "send_not_attempted",
                                "probePassed": False, "reportedTokens": 0, "reportedCostUnits": 0,
                                "endingEpoch": now})
        _require(c.invocation_id not in p["dispositions"], "R0_DUPLICATE_DISPOSITION")
        p["dispositions"][c.invocation_id] = "reissue_exhausted"
        _stop_phase(p, plan, "dispatch_fenced")
        return
    if kind == "head":
        _require(not h.get("requestRequired") or h["request"] is not None, "HTTP_REQUEST_PROOF_REQUIRED")
        _require(attempt["state"] == "started" and h["head"] is None, "HTTP_HEAD_STATE")
        headers = [(name, event[field]) for name, field in
                   (("x-generation-id", "generationId"), ("content-type", "contentType"))
                   if event[field] is not None]
        _require(attempt["startedEpoch"] <= event["observedEpoch"] <= now, "HTTP_HEAD_TIME")
        head = http.capture_head(event["status"], headers, event["observedEpoch"])
        g = head.generation_id
        _require(g is None or not any(
            (other.get("http", {}).get("head") or {}).get("generation_id") == g
            or other.get("wire", {}).get("generationId") == g
            for q in state["phases"].values() for other in q["attempts"].values()
            if other is not attempt), "HTTP_GENERATION_DUPLICATE")
        h["head"] = asdict(head)
        if h.get("stream"):
            _require(type(event["framingValid"]) is bool, "HTTP_FRAMING_OBSERVATION")
            h["framingValid"] = event["framingValid"]
            if _http_sse_ready(attempt):
                attempt["wire"]["generationId"] = head.generation_id
        if 400 <= head.status <= 599 and c.role == "probe":
            _stop_phase(p, plan, "http_probe_error", "not_sent_gate_failed")
        scope = {401: "key_refusal", 402: "balance_refusal"}.get(head.status)
        if scope:
            account=state["accounts"][p["accountId"]]
            if account.get("refusal") is None:
                account["refusal"]=scope
                if h.get("providerTransport"):
                    from ..contracts import digest as payload_digest
                    account["refusalDigest"]=payload_digest(event)
                    account["refusalGrantId"]=event["grantId"]
            for q in state["phases"].values():
                if q["accountId"] == p["accountId"]:
                    _stop_phase(q, project(q["manifestRaw"])[1], scope)
        return
    if kind == "stream_error" or (kind == "abandon" and _http_sse_ready(attempt)
                                  and attempt["wire"]["terminal"] == "error"):
        _require(attempt["state"] == "started" and w is None and _http_sse_ready(attempt)
                 and attempt["wire"]["terminal"] == "error", "HTTP_STREAM_ERROR_STATE")
        sw = attempt["wire"]
        head = http.HTTPHead(**h["head"])
        raw = wire.decode(sw["errorEvent"]) if sw["errorEvent"] else b""
        # An over-bound error never constitutes affirmative zero evidence.
        raw = raw[:http.ERROR_BODY_LIMIT]
        positive = bool(sw["contentBytes"] or sw["reasoningBytes"] or (sw["observedCostUnits"] or 0)
                        or ((sw["usage"] or {}).get("completion") or 0))
        generation = sw["generationId"]
        # The SSE parser admits broader legacy IDs. Only valid generation IDs
        # may be used for record lookup; the original wire identity is retained.
        if generation is not None and not http.GENERATION_ID.fullmatch(generation):
            generation = None
        w = http.observe_error(head, raw, observed_epoch=h["streamErrorEpoch"],
                               body_complete=bool(raw), output_observed=positive,
                               stream_generation_id=generation, policy_v2=True)
        w = http.expire_wait(w, now=now)
    elif kind in {"error", "abandon"}:
        _require(attempt["state"] == "started" and w is None, "HTTP_ERROR_STATE")
        head = http.HTTPHead(**h["head"]) if h["head"] else None
        if kind == "error":
            _require(not h.get("stream") or h["framingValid"] or not event["bodyComplete"], "HTTP_FRAMING_PROOF")
            _require(head is not None and 400 <= head.status <= 599, "HTTP_ERROR_STATUS")
            w = http.observe_error(head, _http_bytes(event["dataBase64"]), observed_epoch=now,
                                   body_complete=event["bodyComplete"], output_observed=False, policy_v2=bool(h.get("stream")))
        elif head is not None and 400 <= head.status <= 599:
            w = http.observe_error(head, b"", observed_epoch=now, body_complete=False, output_observed=False, policy_v2=bool(h.get("stream")))
        else:
            _require(not _http_sse_ready(attempt) or not wire.complete_usage(attempt["wire"]),
                     "HTTP_COMPLETE_STREAM_RECOVERY")
            # No trustworthy first-error time; no new wait or affirmative proof.
            attempt.update(state="indeterminate", receipt={"attemptId": c.invocation_id,
                           "ending": "indeterminate", "outcome": "indeterminate",
                           "reason": "http_unqualified_response", "probePassed": False,
                           "generationId": head.generation_id if head else None})
            p["dispositions"][c.invocation_id] = "indeterminate"
            # R0 route test: ordinary loss during a burst preserves the
            # reservation but must not stop other rows. Preserve historical
            # replay, and retain conservative phase stop for a response whose
            # head was observed but did not qualify.
            if c.role == "probe":
                _stop_phase(p, plan, "http_unqualified_response",
                            "not_sent_gate_failed" if h.get("ordinaryAbandonNoStop") else "not_sent_phase_ended")
            elif not h.get("ordinaryAbandonNoStop") or head is not None:
                _stop_phase(p, plan, "http_unqualified_response")
            return
    else:
        _require(w is not None, "HTTP_WAIT_MISSING")
        if kind in {"lookup_result", "lookup_abandon"}:
            entries = h["lookupAttempts"]
            _require(bool(entries) and entries[-1]["sequence"] == event["lookupSequence"]
                     and entries[-1]["outcome"] is None, "HTTP_LOOKUP_STATE")
            entry = entries[-1]
            if kind == "lookup_abandon":
                entry.update(outcome="abandoned", resultEpoch=now)
                w = http.expire_wait(w, now=now)
            else:
                status = event["lookupStatus"]
                if status is not None:
                    _integer(status, 200, 599)
                _require(type(event["bodyComplete"]) is bool and (status is not None or not event["bodyComplete"]), "HTTP_LOOKUP_STATE")
                raw = _http_bytes(event["dataBase64"])
                entry.update(status=status, bodyComplete=event["bodyComplete"], responseDigest=digest(raw),
                             resultEpoch=now, outcome="unqualified")
                if status == 200 and event["bodyComplete"]:
                    try:
                        w = http.observe_record(w, status, raw, now=now, policy_v2=True)
                        entry["outcome"] = "record"
                    except ManifestDenied:
                        w = http.expire_wait(w, now=now)
                else:
                    w = http.expire_wait(w, now=now)
        elif kind == "record":
            w = http.observe_record(w, event["status"], _http_bytes(event["dataBase64"]), now=now, policy_v2=bool(h.get("stream")))
        else:
            _require(w.waiting_for_record and now >= w.cutoff_epoch, "HTTP_WAIT_NOT_DUE")
            w = http.expire_wait(w, now=now)
    h["wait"] = asdict(w)
    if attempt["receipt"] is None:
        attempt["state"] = w.ending or "record_wait"
        if w.ending:
            _require(c.invocation_id not in p["dispositions"], "R0_DUPLICATE_DISPOSITION")
            attempt["reportedCostUnits"] = w.cost_units if w.cost_settleable else None
            if h.get("stream") and w.ending == "reissue_exhausted" and not w.record_conflict and not w.output_observed and not (attempt.get("wire", {}).get("observedTokens") or 0):
                attempt["reportedTokens"] = 0
            attempt["receipt"] = {"attemptId": c.invocation_id, "ending": w.ending,
                                  "outcome": w.ending, "reason": w.ending_reason,
                                  "probePassed": False, "generationId": w.generation_id,
                                  "reportedTokens": attempt["reportedTokens"], "reportedCostUnits": attempt["reportedCostUnits"],
                                  "errorDigest": w.error_digest, "recordDigest": w.record_digest,
                                  "cutoffEpoch": w.cutoff_epoch, "endingEpoch": now}
            p["dispositions"][c.invocation_id] = w.ending
    if c.role == "probe":
        _stop_phase(p, plan, "http_probe_error", "not_sent_gate_failed")
    if w.stop_scope in {"key_refusal", "balance_refusal"} and not (
            h.get("providerTransport") and prior_stop==w.stop_scope):
        account=state["accounts"][p["accountId"]]
        if account.get("refusal") is None:
            account["refusal"]=w.stop_scope
            if h.get("providerTransport"):
                from ..contracts import digest as payload_digest
                account["refusalDigest"]=payload_digest(event)
                account["refusalGrantId"]=event["grantId"]
        for q in state["phases"].values():
            if q["accountId"] == p["accountId"]:
                _stop_phase(q, project(q["manifestRaw"])[1], w.stop_scope)
    elif w.stop_scope == "request_refusal":
        _stop_phase(p, plan, w.stop_scope)
    if w.record_conflict or (w.cost_units or 0) > c.max_cost_units or (
        (w.native_prompt or 0) + (w.native_completion or 0) + (w.native_reasoning or 0) > c.token_limit
    ):
        p["overrun"] = True
        _stop_phase(p, plan, "http_evidence_conflict_or_overrun")



def unresolved_ids(state):
    return sorted("offline-probe-" + i for p in state["phases"].values()
                  for i, a in p["attempts"].items()
                  if a["state"] in {"reserved", "started", "indeterminate", "record_wait"}
                  or a["reportedTokens"] is None or a["reportedCostUnits"] is None)


class OfflineProbeAggregate:
    """Exclusive ownership of offline-only account budgets and R0 attempt state."""
    KIND = KIND_STREAM
    OWNED_FIELDS = frozenset({"offline_probe.accounts", "offline_probe.phases"})
    REFERENCE_FIELDS = frozenset({"grantId", "accountId", "actorId"})
    reduce = staticmethod(reduce_event)
