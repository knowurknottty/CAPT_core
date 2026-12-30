"""Bounded, replayable Chat Completions SSE collector for the offline pipe seam.

Reported provider is not an independently attested endpoint or quantization.
The strict offline fixture must explicitly echo the full endpoint. No network.
"""
from __future__ import annotations

import re

import base64
from copy import deepcopy
from decimal import Decimal, DecimalException, ROUND_CEILING, ROUND_HALF_EVEN, localcontext
import json

from .manifest_execution_contract import ManifestDenied, _integer, _require, _string, _unique_object, digest

CHUNK_LIMIT = 65536
EVENT_LIMIT = 131072
WIRE_LIMIT = 64 * 1024 * 1024
CHUNK_COUNT_LIMIT = 16384
SAFE_INT = 9007199254740991
MONEY_SCALE = 10_000_000_000


def encode(raw):
    return base64.b64encode(raw).decode("ascii")


def decode(encoded):
    _require(type(encoded) is str and len(encoded) <= 4 * ((EVENT_LIMIT + 2) // 3), "WIRE_BASE64")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (ValueError, TypeError) as exc:
        raise ManifestDenied("WIRE_BASE64") from exc
    _require(encode(raw) == encoded, "WIRE_BASE64")
    return raw


def wire_bounds(token_limit):
    """Deterministic per-call resource envelope, not a provider guarantee.

    Count is for durable batches, not individual reads or SSE events. Byte
    allowance scales with the approved token envelope and remains finite.
    """
    n = _integer(token_limit, 1, SAFE_INT)
    return max(CHUNK_COUNT_LIMIT, 4 * n + 1024), max(WIRE_LIMIT, n * 2048 + EVENT_LIMIT)


def initial(token_limit=None, *, normalize_cost=False, capture_visible=False):
    chunks, size = (CHUNK_COUNT_LIMIT, WIRE_LIMIT) if token_limit is None else wire_bounds(token_limit)
    _require(type(capture_visible) is bool, "WIRE_CAPTURE_MODE")
    capture = {"visible": "", "visibleLimit": min(size, 8 * 1024 * 1024), "observedCompletion": 0, "positiveCost": False} if capture_visible else {}
    return {**capture, **({"costNormalization": "r12"} if normalize_cost else {}), "sequence": 0, "bytes": 0, "chain": digest(b""),
            "chunkLimit": chunks, "byteLimit": size,
            "pending": "", "data": [], "dataBytes": 0,
            "generationId": None, "model": None, "provider": None,
            "finish": None, "contentBytes": 0, "reasoningBytes": 0, "usage": None,
            "refusal": None, "observedTokens": None, "observedCostUnits": None, "unboundedUsage": False, "terminal": None}


def _cost_units(value, *, normalize=False):
    _require(type(value) in (int, Decimal), "WIRE_COST")
    d = Decimal(value)
    _require(d.is_finite() and d >= 0 and d <= Decimal(SAFE_INT) / MONEY_SCALE, "WIRE_COST")
    _require(len(d.as_tuple().digits) <= 1000 and abs(d.as_tuple().exponent) <= 10000, "WIRE_COST_BOUND")
    # Round only upward, with sufficient precision not to erase fractional units.
    with localcontext() as ctx:
        ctx.prec = max(40, len(d.as_tuple().digits) + 12)
        scaled = d * MONEY_SCALE
        if normalize:
            # R12: remove sub-0.0001-unit floating point billing noise,
            # then round upward. A full unit over remains an overrun.
            scaled = scaled.quantize(Decimal("0.0001"), rounding=ROUND_HALF_EVEN)
        units = int(scaled.to_integral_value(rounding=ROUND_CEILING))
    return _integer(units, 0, SAFE_INT)


def _usage(w, usage):
    _require(type(usage) is dict, "WIRE_USAGE")
    # Preserve independently valid observations even when another component
    # is malformed. Never lower a previously observed charge/usage.
    prompt = completion = total = cost = None
    for field in ("prompt_tokens", "completion_tokens", "total_tokens"):
        v = usage.get(field)
        if type(v) is int and v > SAFE_INT:
            w["unboundedUsage"] = True
    v = usage.get("cost")
    if "visible" in w:
        completion_value=usage.get("completion_tokens")
        if type(completion_value) is int and 0<=completion_value<=SAFE_INT:
            w["observedCompletion"]=max(w["observedCompletion"],completion_value)
        if type(v) in (int,Decimal) and Decimal(v).is_finite() and v>0:
            w["positiveCost"]=True
    if type(v) in (int, Decimal) and Decimal(v).is_finite() and Decimal(v) > Decimal(SAFE_INT)/MONEY_SCALE:
        w["unboundedUsage"] = True
    try:
        total = _integer(usage.get("total_tokens"), 0, SAFE_INT)
        w["observedTokens"] = max(w["observedTokens"] or 0, total)
    except ManifestDenied:
        pass
    try:
        cost = _cost_units(usage.get("cost"), normalize=w.get("costNormalization") == "r12")
        if "visible" in w and Decimal(usage["cost"])>0:
            cost=max(1,cost)
        w["observedCostUnits"] = max(w["observedCostUnits"] or 0, cost)
    except (ManifestDenied, DecimalException):
        pass
    prompt = _integer(usage.get("prompt_tokens"), 0, SAFE_INT)
    completion = _integer(usage.get("completion_tokens"), 0, SAFE_INT)
    if prompt + completion > SAFE_INT:
        w["unboundedUsage"] = True
    observed_sum = _integer(prompt + completion, 0, SAFE_INT)
    w["observedTokens"] = max(w["observedTokens"] or 0, observed_sum)
    _require(total is not None and observed_sum == total, "WIRE_TOKEN_SUM")
    record = {"prompt": prompt, "completion": completion, "total": total, "cost": cost}
    details = usage.get("completion_tokens_details")
    if details is not None:
        _require(type(details) is dict, "WIRE_COMPLETION_DETAILS")
        if details.get("reasoning_tokens") is not None:
            record["reasoning"] = _integer(details["reasoning_tokens"], 0, completion)
    _require(w["usage"] is None or w["usage"] == record, "WIRE_CONFLICTING_USAGE")
    w["usage"] = record


def classify_refusal(error):
    """Closed vocabulary from OpenRouter Chat Completions error metadata.

    A generic request rejection is conservatively a phase stop; it does
    not prove an unsupported parameter specifically. Never use message text.
    Code-only fallback is limited to documented HTTP categories.
    """
    if type(error) is not dict:
        return None
    metadata = error.get("metadata")
    kind = metadata.get("error_type") if type(metadata) is dict else None
    code = error.get("code")
    if kind == "authentication" or (kind is None and type(code) is int and code == 401):
        return "key_refusal"
    if kind == "payment_required" or (kind is None and type(code) is int and code == 402):
        return "balance_refusal"
    if kind in ("invalid_request", "not_found", "unprocessable", "permission_denied") or (
            kind is None and type(code) is int and code in (400, 404, 422)):
        return "request_refusal"
    return None


def _event(w, raw):
    if raw == b"[DONE]":
        _require(w["terminal"] is None, "WIRE_DUPLICATE_TERMINAL")
        w["terminal"] = "done"
        return
    payload = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object,
                         parse_float=Decimal,
                         parse_constant=lambda _: (_ for _ in ()).throw(ManifestDenied("WIRE_NONFINITE")))
    _require(type(payload) is dict, "WIRE_JSON")
    had_usage = w["usage"] is not None
    if payload.get("usage") is not None:
        _usage(w, payload["usage"])
    for attr, key in (("generationId", "id"), ("model", "model"), ("provider", "provider")):
        if payload.get(key) is not None:
            val = _string(payload[key], re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/ -]{0,191}\Z")) if key == "provider" else _string(payload[key])
            _require(w[attr] is None or w[attr] == val, "WIRE_IDENTITY_DRIFT")
            w[attr] = val
    has_error = payload.get("error") is not None
    if has_error:
        _require(type(payload["error"]) is dict, "WIRE_ERROR_OBJECT")
        w["refusal"] = classify_refusal(payload["error"])
    choices = payload.get("choices", [])
    _require(type(choices) is list and len(choices) <= 1, "WIRE_CHOICES")
    for choice in choices:
        _require(type(choice) is dict and type(choice.get("index", 0)) is int and choice.get("index", 0) == 0, "WIRE_CHOICE")
        delta = choice.get("delta", {})
        _require(type(delta) is dict, "WIRE_DELTA")
        _require(not delta.get("tool_calls") and not delta.get("function_call"), "WIRE_TOOLS")
        content = delta.get("content")
        if content is not None:
            _require(type(content) is str, "WIRE_CONTENT")
            if content:
                _require(w["finish"] is None and not had_usage, "WIRE_CONTENT")
                w["contentBytes"] += len(content.encode("utf-8"))
                if "visible" in w:
                    _require(w["contentBytes"] <= w["visibleLimit"], "WIRE_VISIBLE_BOUND")
                    w["visible"] += content
        reasoning = delta.get("reasoning")
        reasoning_content = delta.get("reasoning_content")
        details = delta.get("reasoning_details")
        observed_reasoning = 0
        for representation in (reasoning, reasoning_content):
            if representation is not None:
                _require(type(representation) is str, "WIRE_REASONING")
                observed_reasoning = max(observed_reasoning, len(representation.encode("utf-8")))
        if details is not None:
            _require(type(details) is list and all(type(d) is dict for d in details), "WIRE_REASONING_DETAILS")
            detail_bytes = 0
            for detail in details:
                for field in ("text", "summary", "data"):
                    value = detail.get(field)
                    if value is not None:
                        _require(type(value) is str, "WIRE_REASONING_DETAILS")
                        detail_bytes += len(value.encode("utf-8"))
            observed_reasoning = max(observed_reasoning, detail_bytes)
        if observed_reasoning:
            _require(w["finish"] is None and not had_usage, "WIRE_REASONING")
            w["reasoningBytes"] += observed_reasoning
        finish = choice.get("finish_reason")
        if finish == "error":
            w["finish"] = finish
            w["terminal"] = "error"
            return
        if finish is not None:
            _require(type(finish) is str, "WIRE_FINISH")
            # OpenRouter repeats the finish reason in the final usage-only
            # chunk; permit exactly that repeat, never conflicting/extra output.
            if w["finish"] is not None:
                _require(payload.get("usage") is not None and not had_usage
                         and finish == w["finish"] and not content and not observed_reasoning,
                         "WIRE_FINISH")
            w["finish"] = finish
    if has_error:
        w["terminal"] = "error"
        return
    if payload.get("usage") is not None:
        _require(w["finish"] is not None, "WIRE_USAGE_BEFORE_FINISH")


def ingest(previous, raw, sequence):
    """Pure replay transition. Store raw chunk event before any terminal decision."""
    _require(type(raw) is bytes and 0 < len(raw) <= CHUNK_LIMIT, "WIRE_CHUNK")
    w = deepcopy(previous)
    _require(w["terminal"] is None and sequence == w["sequence"] + 1
             and sequence <= w["chunkLimit"] and w["bytes"] + len(raw) <= w["byteLimit"], "WIRE_BOUND")
    w["chain"] = digest(w["chain"].encode("ascii") + raw)
    w["sequence"], w["bytes"] = sequence, w["bytes"] + len(raw)
    buf = decode(w["pending"]) + raw
    try:
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            line = line.removesuffix(b"\r")
            _require(len(line) <= EVENT_LIMIT and b"\r" not in line, "WIRE_LINE")
            if not line:
                if w["data"]:
                    _require(w["terminal"] is None, "WIRE_AFTER_TERMINAL")
                    event = b"\n".join(decode(x) for x in w["data"])
                    w["data"], w["dataBytes"] = [], 0
                    _event(w, event)
                    if w["terminal"] == "error":
                        if "errorEvent" in w:
                            w["errorEvent"] = encode(event)
                        buf = b""
                        break
            elif line.startswith(b":"):
                continue
            else:
                field, _, value = line.partition(b":")
                if field == b"data":
                    _require(w["terminal"] is None, "WIRE_AFTER_TERMINAL")
                    value = value.removeprefix(b" ")
                    w["dataBytes"] += len(value) + 1
                    _require(w["dataBytes"] <= EVENT_LIMIT and len(w["data"]) < 1024, "WIRE_EVENT_BOUND")
                    w["data"].append(encode(value))
        _require(len(buf) <= EVENT_LIMIT and (w["terminal"] is None or not buf), "WIRE_PENDING")
        w["pending"] = encode(buf)
    except (ManifestDenied, ValueError, TypeError, UnicodeError, RecursionError, OverflowError, DecimalException):
        w["terminal"] = "malformed"
        w["pending"], w["data"], w["dataBytes"] = "", [], 0
    return w


def complete_usage(w):
    return (w["terminal"] in {None, "done"} and w["finish"] not in {None, "error"}
            and w["usage"] is not None and w["usage"]["cost"] is not None)


def _reported_charge(w):
    """Streamed tokens and cost that may replace the full hold, else None.

    A cut-off call ends as failed and gets no native record lookup, so an
    untrustworthy report would stay in the account for good. Zero input,
    counters that contradict received output, and zero cost prove nothing.
    """
    u = w["usage"]
    if (u is None or u["prompt"] == 0
            or (w["contentBytes"] or w["reasoningBytes"]) and u["completion"] == 0
            or w["contentBytes"] and u.get("reasoning") == u["completion"]):
        return None, None
    return u["total"], u["cost"] or None


def decision(w, manifest, call, fault=None):
    """Derive scores and accounting from persisted parser state, not callback claims."""
    evidence = w["chain"] if w["sequence"] else None
    if fault == "send_not_attempted":
        _require(w.get("costNormalization") == "r12" and w["sequence"] == 0
                 and w["bytes"] == 0, "WIRE_UNSENT_PROOF")
        return "reissue_exhausted", 0, 0, None, fault
    if complete_usage(w) and fault in {"connection_lost", "deadline", "worker_lost"}:
        # The full durable response arrived before the subsequent fault.
        fault = None
    if fault is not None:
        _require(fault in {"deadline", "connection_lost", "dispatch_fenced", "clock_disagreement",
                           "worker_lost", "wire_bound"}, "WIRE_FAULT")
        return ("failed" if fault == "deadline" else "indeterminate", None, None, evidence, fault)
    if w["terminal"] == "error":
        positive = (w["contentBytes"] or w["reasoningBytes"] or
                    (w["observedTokens"] or 0) or (w["observedCostUnits"] or 0))
        # R10 v4: a stream's own reported zeros never establish zero usage.
        reason = "price_or_route_refusal" if w["refusal"] is not None else "terminal_error"
        return ("failed" if positive else "indeterminate"), None, None, evidence, reason
    if w["terminal"] != "done" and not complete_usage(w):
        return "indeterminate", None, None, evidence, "wire_malformed"
    u = w["usage"]
    tokens, cost = _reported_charge(w)
    if w["finish"] not in {"stop", "length"}:
        positive = (w["contentBytes"] or w["reasoningBytes"] or
                    (w["observedTokens"] or 0) or (w["observedCostUnits"] or 0))
        if w["finish"] is not None:
            return "failed", tokens if positive else None, cost if positive else None, evidence, "provider_cutoff"
        return "indeterminate", None, None, evidence, "wire_malformed"
    if w["finish"] == "length" and u is not None and u["completion"] < call.generated_tokens:
        return "failed", tokens, cost, evidence, "cutoff_below_limit"
    if ((w["model"] is not None and w["model"] not in manifest["accepted_model_names"])
            or (w["provider"] is not None and w["provider"] not in manifest["accepted_provider_names"])):
        return "failed", tokens, cost, evidence, "route_mismatch"
    if u is None or u["cost"] is None:
        return "failed", u["total"] if u else None, None, evidence, "unknown_usage"
    if u["prompt"] == 0:
        # Reported zero input on a complete, nonempty approved prompt is not
        # trustworthy billing proof. Keep full hold, preserve raw observation.
        return "failed", None, None, evidence, "zero_usage"
    if ((w["contentBytes"] or w["reasoningBytes"]) and u["completion"] == 0
            or w["contentBytes"] and u.get("reasoning") == u["completion"]):
        # Nonempty visible text cannot have zero visible tokens. Avoid a
        # byte-to-token heuristic: actual local tokenizer reconciliation is
        # a separate gate. Keep liability until trustworthy usage arrives.
        return "failed", None, None, evidence, "usage_content_conflict"
    if (manifest.get("native_count_binding") is None and
            u["cost"] > u["prompt"] * call.prompt_rate_units + u["completion"] * call.completion_rate_units):
        return "failed", u["total"], u["cost"], evidence, "price_overrun"
    valid = (w["generationId"] is not None and w["model"] in manifest["accepted_model_names"]
             and w["provider"] in manifest["accepted_provider_names"]  # approved names, no real precision proof
             and w["finish"] in {"stop", "length"}
             and u["prompt"] <= call.input_tokens + call.overhead_tokens
             and u["completion"] <= call.generated_tokens
             and u["total"] <= call.token_limit and u["cost"] <= call.max_cost_units)
    return ("passed" if valid else "failed", u["total"], u["cost"], evidence,
            "complete" if valid else "invalid_response")
