"""Sanitized compiler-attempt failure evidence and session spend accounting (G03).

A failed compiler step must leave inspectable, restart-safe evidence without
persisting provider text, exception strings, URLs or credentials. Everything
recorded here is either an allowlisted code, a bounded integer/float, a stage
or step name from CAPT's own vocabulary, or a digest.

Accounting dispositions for one attempt:

* ``not_dispatched`` - no request of this attempt reached a transport.
* ``reconciled``     - every request that may have reached a provider has its
  usage recorded (or was certainly not processed).
* ``unknown``        - a request may have been processed and its usage is not
  known. A later dispatch requires explicit operator acknowledgement.
"""
from __future__ import annotations

import math
import re
import urllib.error
from typing import Any, Dict, Mapping, Optional

FAILURE_SCHEMA = "capt.compiler-attempt-failure/1"
ACCOUNTING = ("not_dispatched", "reconciled", "unknown")
TRANSPORT = ("not_dispatched", "sent", "completed")
MAX_FAILED_ATTEMPTS = 64

_CODE = re.compile(r"\A[A-Z][A-Z0-9_]{1,63}\Z")
_NAME = re.compile(r"\A[A-Za-z][A-Za-z0-9_-]{0,31}\Z")
_PROVIDER = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._/-]{0,63}\Z")
_PREFIX_CODES = (
    "REQUEST_CEILING_BREACHED", "TOKEN_CEILING_BREACHED", "COST_CEILING_BREACHED",
    "COMPILER_STAGE_CONTEXT_LIMIT", "COMPILER_STAGE_LIMIT",
)
# Rejected before the provider processed anything; no usage can have accrued.
_CERTAIN_UNPROCESSED = re.compile(r"\A(?:NETWORK_UNREACHABLE|HTTP_4(?:0[0-7]|09|1\d|2[0-8]|[3-9]\d))\Z")


def failure_code(exc: BaseException) -> str:
    """Allowlisted classification. Never copies exception text."""
    code = getattr(exc, "code", None)
    if isinstance(code, str) and _CODE.match(code):
        return code
    if isinstance(exc, urllib.error.HTTPError):
        return "HTTP_%d" % int(exc.code)
    if isinstance(exc, TimeoutError):
        return "TIMEOUT"
    if isinstance(exc, urllib.error.URLError):
        return "TIMEOUT" if isinstance(getattr(exc, "reason", None), TimeoutError) else "NETWORK_UNREACHABLE"
    head = str(exc.args[0]).split(":", 1)[0].strip() if exc.args and isinstance(exc.args[0], str) else ""
    if head in _PREFIX_CODES:
        return head
    if type(exc).__name__ == "BudgetCeilingExceeded":
        return "BUDGET_CEILING_BREACHED"
    if isinstance(exc, OSError):
        return "TRANSPORT_UNAVAILABLE"
    if isinstance(exc, ValueError):
        return "STRUCTURED_RESPONSE_INVALID"
    return "UNKNOWN_FAILURE"


def _int(value: Any) -> int:
    return int(value) if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _cost(value: Any) -> Optional[float]:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0:
        return round(float(value), 8)
    return None


def metering_delta(before: Mapping[str, Any], after: Mapping[str, Any]) -> Dict[str, Any]:
    """Usage of the calls that completed inside one failed attempt."""
    out: Dict[str, Any] = {}
    for key in ("providerCalls", "estimatedInputTokens", "estimatedOutputTokens", "reportedInputTokens",
                "reportedOutputTokens", "reportedCalls"):
        out[key] = max(0, _int(after.get(key)) - _int(before.get(key)))
    cb, ca = _cost(before.get("costUsd")), _cost(after.get("costUsd"))
    out["costUsd"] = None if ca is None else round(ca - (cb or 0.0), 8)
    return out


def accounting_for(transport: str, code: str, calls: int, failed_call_usage_known: bool) -> str:
    if transport == "sent":
        if failed_call_usage_known or _CERTAIN_UNPROCESSED.match(code or ""):
            return "reconciled"
        return "unknown"
    if transport == "not_dispatched" and calls == 0:
        return "not_dispatched"
    return "reconciled"


def sanitize_failure(record: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """Keep only allowlisted keys and shapes; anything else is dropped."""
    record = record or {}
    out: Dict[str, Any] = {"schema": FAILURE_SCHEMA}
    code = record.get("code")
    out["code"] = code if isinstance(code, str) and _CODE.match(code) else "UNKNOWN_FAILURE"
    for key in ("stage", "step"):
        value = record.get(key)
        out[key] = value if isinstance(value, str) and _NAME.match(value) else None
    out["passNo"] = _int(record.get("passNo")) or None
    transport = record.get("transport")
    out["transport"] = transport if transport in TRANSPORT else "sent"
    out["failedCallUsageKnown"] = bool(record.get("failedCallUsageKnown", False))
    delta = record.get("attemptMetering") if isinstance(record.get("attemptMetering"), Mapping) else {}
    out["attemptMetering"] = metering_delta({}, delta)
    calls = out["attemptMetering"]["providerCalls"]
    out["accounting"] = accounting_for(out["transport"], out["code"], calls, out["failedCallUsageKnown"])
    providers = record.get("providerCodes")
    if isinstance(providers, (list, tuple)):
        out["providerCodes"] = [p for p in providers[:8] if isinstance(p, str) and len(p) <= 140
                                and re.match(r"\A[A-Za-z0-9._/-]{1,64}: [A-Z][A-Z0-9_]{1,63}\Z", p)]
    return out


def session_spend(session: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """Durable per-session totals: committed calls plus failed attempts, each once."""
    if not isinstance(session, Mapping):
        return {"requests": 0, "tokens": 0, "costUsd": 0.0, "unknownAttempts": 0}
    m = session.get("metering") or {}
    requests = _int(m.get("providerCalls"))
    tokens = _int(m.get("estimatedInputTokens")) + _int(m.get("estimatedOutputTokens"))
    cost = _cost(m.get("costUsd")) or 0.0
    unknown = 0
    for failure in session.get("failedAttempts") or []:
        if not isinstance(failure, Mapping):
            continue
        a = failure.get("attemptMetering") or {}
        requests += _int(a.get("providerCalls"))
        tokens += _int(a.get("estimatedInputTokens")) + _int(a.get("estimatedOutputTokens"))
        cost += _cost(a.get("costUsd")) or 0.0
        if failure.get("transport") == "sent":
            # The failing request itself held a slot even if it never returned.
            requests += 1
        if failure.get("accounting") == "unknown":
            unknown += 1
    return {"requests": requests, "tokens": tokens, "costUsd": round(cost, 8), "unknownAttempts": unknown}
