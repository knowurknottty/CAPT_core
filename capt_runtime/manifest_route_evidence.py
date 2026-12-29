"""Read-only R0 observations from the authenticated, replayed ledger.

This is not route approval. The event clock is whole-second wall time, and
a durable request observation follows a completed local write. A buffered
response or delayed ledger commit can distort observed intervals. The
rounding-conservative rate adds one second to the observed interval; it
handles clock quantization, not arbitrary buffering or wall-clock shifts. Physical
provider concurrency, actual served precision and exact first-token timing
require independent instrumentation. No network or new ledger event here.
"""
from .aggregates.offline_probe import STREAM, native_record_completion_report, project
from .manifest_execution_contract import _require
from .replay import ReplayState, _apply


def open_together_at_least(observations):
    """Most burst requests that must have been open at one moment.

    A late save may not count. A call was open at the latest from the end of
    the ledger second that recorded its request. It stayed open at least
    until its last bytes, timed from the last durable start: no request of a
    burst is sent before that. Calls without a network time don't count.
    """
    starts = [o["durableStart"]["epoch"] for o in observations if "durableStart" in o]
    edges = []
    for o in observations:
        elapsed = o.get("networkElapsedMilliseconds")
        if elapsed is None or "requestObserved" not in o or "streamTerminalOrClosedObserved" not in o:
            continue
        begin, end = o["requestObserved"]["epoch"] + 1, max(starts) + elapsed / 1000
        if begin <= end:
            edges += [(begin, 0), (end, 1)]
    best = current = 0
    for _, closes in sorted(edges):
        current += -1 if closes else 1
        best = max(best, current)
    return best


def route_observation_report(store, grant_id):
    """Read a single coherent verified prefix; caller must own isolated state.

    For an independently reproducible final report the service and its
    workers must be quiescent and exclusive state ownership established.
    """
    with store.authority_section():
        store.verify_chain()
        head = store.head_sequence()
        chain = store.head_chain()
        replay = ReplayState()
        observations = {}
        outstanding = set()
        peak = 0
        plan = None
        for envelope in store.read_events():
            _apply(replay, envelope)
            if envelope["streamId"] != STREAM:
                continue
            e = envelope["payload"]
            if e.get("grantId") != grant_id:
                continue
            p = replay.aggregates[STREAM]["phases"].get(grant_id)
            if p is None:
                continue
            if plan is None:
                m, plan = project(p["manifestRaw"])
                _require(m.get("native_count_binding") is not None, "J13_COUNT_BINDING")
            i = e.get("attemptId")
            if i not in plan.calls or i not in p["attempts"]:
                continue
            a = p["attempts"][i]
            h = a.get("http", {})
            w = a.get("wire", {})
            o = observations.setdefault(i, {})
            seq = envelope["globalSequence"]
            stamp = {"epoch": e["nowEpoch"], "sequence": seq}
            if e["eventType"] == "OfflineProbeStarted":
                o["durableStart"] = stamp
            if e.get("observation") == "request":
                o["requestObserved"] = stamp
                if plan.calls[i].role != "probe":
                    outstanding.add(i)
                    peak = max(peak, len(outstanding))
            if e.get("observation") == "head":
                o["responseHeadObserved"] = {"epoch": e["observedEpoch"], "sequence": seq}
            if e["eventType"] == "OfflineProbeWireChunk" and (
                    w.get("contentBytes", 0) or w.get("reasoningBytes", 0)):
                o.setdefault("firstContentOrReasoningObserved", stamp)
            if e["eventType"] == "OfflineProbeWireChunk":
                o["networkElapsedMilliseconds"] = e.get("receivedMs")
            if (w.get("terminal") is not None or a["state"] != "started") and "requestObserved" in o:
                if a["state"] != "reserved":
                    o.setdefault("streamTerminalOrClosedObserved", stamp)
                    outstanding.discard(i)
        _require(store.head_sequence() == head and store.head_chain() == chain,
                 "R0_REPORT_LEDGER_CHANGED")
        actual = {i: v for i, _, v in store.all_aggregates()}
        _require(actual == replay.versions and all(store.require_state(i) == state
                 for i, state in replay.aggregates.items()), "R0_REPORT_REPLAY_MISMATCH")
        _require(plan is not None, "R0_PHASE_MISSING")
        p = replay.aggregates[STREAM]["phases"][grant_id]
        census = native_record_completion_report(p)
        rows = []
        for row in census["rows"]:
            i = row["invocationId"]
            a = p["attempts"].get(i, {})
            receipt = a.get("receipt") or {}
            h = a.get("http", {})
            native = next((entry["evidence"] for entry in reversed(h.get("lookupAttempts", []))
                           if entry.get("outcome") == "success_record" and "evidence" in entry), {})
            o = observations.get(i, {})
            start = o.get("requestObserved")
            end = o.get("streamTerminalOrClosedObserved")
            elapsed = (end["epoch"] - start["epoch"] if start and end
                       and end["epoch"] >= start["epoch"] else None)
            # CAPT's ledger may lag behind the network during a burst. Prefer
            # the arrival time of the answer's last bytes over ledger times.
            network = o.get("networkElapsedMilliseconds") is not None
            if network:
                elapsed = o["networkElapsedMilliseconds"] / 1000
            generated = receipt.get("completionTokens")
            # Never divide by zero or claim throughput from a failed/partial
            # observation. Coarse end-to-end estimate, not decoding speed.
            observed_rate = (generated / elapsed if row["ending"] == "valid" and
                             row["recordOutcome"] == "passed" and type(generated) is int
                             and elapsed is not None and elapsed > 0 else None)
            conservative_rate = (generated / (elapsed + 1) if row["ending"] == "valid" and
                                 row["recordOutcome"] == "passed" and type(generated) is int
                                 and elapsed is not None else None)
            rows.append({**row, "observations": o,
                         "streamPromptTokens": receipt.get("inputTokens"),
                         "streamCompletionTokens": generated,
                         "streamReasoningTokens": receipt.get("reasoningTokens"),
                         "streamOutputTokens": receipt.get("outputTokens"),
                         "nativePromptTokens": native.get("nativePrompt"),
                         "nativeCompletionTokens": native.get("nativeCompletion"),
                         "nativeReasoningTokens": native.get("nativeReasoning"),
                         "normalizedPromptTokens": native.get("normalizedPrompt"),
                         "normalizedCompletionTokens": native.get("normalizedCompletion"),
                         "streamCostUnits": (a.get("wire", {}).get("usage") or {}).get("cost"),
                         "nativeCostUnits": native.get("costUnits"),
                         "rawBilledCostUSD": native.get("rawBilledCostUSD"),
                         "billedRateMarginUSD": native.get("billedRateMarginUSD"),
                         "overhead": native.get("overhead"),
                         "comparisons": native.get("comparisons"),
                         "nameChecks": native.get("nameChecks"),
                         "finishReason": receipt.get("finishReason"),
                         "refusal": receipt.get("refusal"),
                         "observedElapsedSeconds": elapsed,
                         "elapsedClock": "network" if network else "ledger",
                         "approxEndToEndCompletionTokensPerSecond": observed_rate,
                         "roundingConservativeEndToEndCompletionTokensPerSecond": conservative_rate})
        long_call = next(r for r in rows if r["role"] == "burst-long")
        stream_long = long_call["streamCompletionTokens"]
        native_long = long_call["nativeCompletionTokens"]
        long_observed = (stream_long is not None and native_long is not None
                         and min(stream_long, native_long) > 90000
                         and long_call["recordOutcome"] == "passed" and long_call["ending"] == "valid")
        rates = [r["approxEndToEndCompletionTokensPerSecond"] for r in rows if r["role"] != "probe"]
        conservative_rates = [r["roundingConservativeEndToEndCompletionTokensPerSecond"]
                              for r in rows if r["role"] != "probe"]
        return {"schema": "manhattan.r0.route-observations.v1",
                "ledgerSequence": head, "ledgerChainDigest": chain,
                "manifestDigest": census["phaseManifestDigest"], "rows": rows,
                "nativeRecordCounts": census["counts"],
                "allNativeRecordChecksPassed": census["allNativeRecordChecksPassed"],
                "streamRecordMismatchCallCount": sum(
                    "mismatch" in (r["comparisons"] or {}).values() for r in rows),
                "streamRecordMismatchFieldCount": sum(
                    v == "mismatch" for r in rows for v in (r["comparisons"] or {}).values()),
                "highestDurablyObservedOutstandingBurstRequests": peak,
                "burstRequestsOpenTogetherAtLeast": open_together_at_least(
                    [observations.get(r["invocationId"], {}) for r in rows if r["role"] != "probe"]),
                "physicalProviderConcurrency": None,
                "longGenerationAbove90000ObservedInBothCounts": long_observed,
                "slowestApproxEndToEndCompletionTokensPerSecond":
                    min(rates) if all(rate is not None for rate in rates) else None,
                "slowestRoundingConservativeEndToEndCompletionTokensPerSecond":
                    min(conservative_rates) if all(rate is not None for rate in conservative_rates) else None,
                "precisionRequested": plan.declared_precision,
                "precisionDeclaredBefore": None, "precisionDeclaredAfter": None,
                "precisionActuallyServed": None, "routeQualification": "not_evaluated"}
