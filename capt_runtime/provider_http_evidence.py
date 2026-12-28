"""R10-v4 provider HTTP evidence transitions, with no network or authority.

This is the pure evidence layer for the future CAPT-owned HTTP transport.
The trusted transport must supply real status/headers and complete bounded
response bodies, not caller assertions. No function in this module writes a
ledger, grants authority, performs a query, or releases a financial hold.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal, DecimalException
import json
import re

from .manifest_execution_contract import ManifestDenied, _integer, _require, _unique_object, digest
from .offline_probe_sse import SAFE_INT, _cost_units

ERROR_BODY_LIMIT = 131072
RECORD_BODY_LIMIT = 131072
HEADER_COUNT_LIMIT = 100
HEADER_BYTES_LIMIT = 65536
WAIT_SECONDS = 600
GENERATION_ID = re.compile(r"gen-[0-9A-Za-z-]{1,124}\Z")
HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+\Z")
ZERO_TYPES = frozenset({
    "authentication", "permission_denied", "payment_required",
    "rate_limit_exceeded", "provider_overloaded", "not_found",
    "invalid_request", "invalid_prompt", "string_too_long", "payload_too_large",
})
ZERO_STATUSES = frozenset({401, 402, 429, 503})
# Free-form error text is not affirmative proof. A contradictory text marker
# can disqualify an otherwise accepted structured refusal.
TEXT_CONTRADICTION = re.compile(
    r"\b(?:generation|completion|output|reasoning)\s+(?:has\s+|had\s+|was\s+)?"
    r"(?:started|stopped|began|finished|generated|produced|interrupted)\b"
    r"|\b(?:generated|produced|received|emitted|charged|billed)\s+\d+\s+tokens?\b"
    r"|\b\d+\s+(?:generated|output|completion|reasoning)\s+tokens?\b",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class HTTPHead:
    status: int
    observed_epoch: int
    generation_id: str | None
    content_type: str | None


def capture_head(status: int, headers: list[tuple[str, str]], observed_epoch: int) -> HTTPHead:
    """Capture the actual final response head; no dict collapsing duplicates.

    Only relevant response header values survive projection. Full raw headers
    may contain sensitive data; future persistence should retain an approved
    bounded subset. Redirect handling and transport authenticity are separate.
    """
    _integer(status, 200, 599)
    _integer(observed_epoch, 1)
    _require(type(headers) in (tuple, list) and len(headers) <= HEADER_COUNT_LIMIT, "HTTP_HEADER_BOUND")
    used = 0
    selected = {}
    for field in headers:
        _require(type(field) in (tuple, list) and len(field) == 2, "HTTP_HEADER_SHAPE")
        name, value = field
        _require(type(name) is str and HEADER_NAME.fullmatch(name) is not None
                 and type(value) is str and all(32 <= ord(x) <= 126 or x == "\t" for x in value),
                 "HTTP_HEADER_SYNTAX")
        used += len(name) + len(value) + 4
        _require(used <= HEADER_BYTES_LIMIT, "HTTP_HEADER_BOUND")
        name = name.lower()
        if name in {"x-generation-id", "content-type"}:
            _require(name not in selected, "HTTP_HEADER_DUPLICATE")
            selected[name] = value.strip(" \t")
    generation = selected.get("x-generation-id")
    if generation is not None:
        _require(GENERATION_ID.fullmatch(generation) is not None, "HTTP_GENERATION_ID")
    content_type = selected.get("content-type")
    return HTTPHead(status, observed_epoch, generation, content_type)


def _json_body(raw, limit):
    _require(type(raw) is bytes and 0 < len(raw) <= limit, "HTTP_BODY_BOUND")
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object,
                           parse_float=Decimal,
                           parse_constant=lambda _: (_ for _ in ()).throw(ManifestDenied("HTTP_NONFINITE")))
    except (ValueError, UnicodeError, RecursionError, DecimalException) as exc:
        raise ManifestDenied("HTTP_BODY_JSON") from exc
    _require(type(value) is dict, "HTTP_BODY_JSON")
    return value


def _error_type(error):
    """Absent and malformed are distinct; only absent permits status fallback."""
    metadata = error.get("metadata", {})
    if type(metadata) is not dict:
        return False, None
    if "error_type" not in metadata:
        # Other skins/locations are not the approved Chat Completions form.
        return ("error_type" not in error), None
    kind = metadata["error_type"]
    if type(kind) is not str or not kind:
        return False, None
    return ("error_type" not in error), kind


def _zero_body(root, error):
    """Closed structured envelope for zero proof. Unknown claims cannot help.

    Usage, choices, tokens, generation/finish markers, raw nested provider
    bodies, and other extra fields make the zero claim unproved, even if
    some of the extra values claim zero. Preserve the body digest regardless.
    """
    if set(root) != {"error"} or not set(error) <= {"code", "message", "metadata"}:
        return False
    metadata = error.get("metadata", {})
    if type(metadata) is not dict or not set(metadata) <= {"error_type", "provider_name"}:
        return False
    if "provider_name" in metadata and type(metadata["provider_name"]) is not str:
        return False
    if "code" in error and type(error["code"]) is not int:
        return False
    message = error.get("message")
    return (type(message) is str and bool(message.strip())
            and not TEXT_CONTRADICTION.search(message))


LIMIT_SOURCES = frozenset({"openrouter_key_limit", "openrouter_guardrail_budget",
                           "openrouter_workspace_budget"})

def _zero_body_v2(root, error):
    """Allow documented additional error metadata; recursively reject generation evidence.

    Treat an opaque JSON-shaped raw provider body as unproved unless its
    structure can be inspected. Bound nesting and work by the input body cap.
    """
    message = error.get("message")
    if type(message) is not str or not message.strip():
        return False
    metadata = error.get("metadata")
    if metadata is not None and type(metadata) is not dict:
        return False
    if "code" in error and type(error["code"]) is not int:
        return False
    stack = [(root, 0)]
    while stack:
        value, depth = stack.pop()
        if depth > 32:
            return False
        if type(value) is dict:
            for k, v in value.items():
                folded = re.sub(r"[^a-z0-9]", "", k.lower())
                if ("token" in folded or "generation" in folded or "finishreason" in folded
                    or folded in {"usage", "choices", "completion", "reasoning", "output",
                                  "totalcost", "cost", "content", "generated", "started", "stopped"}):
                    return False
                if k == "raw" and type(v) is str and v.lstrip().startswith(("{","[")):
                    try:
                        v = json.loads(v, object_pairs_hook=_unique_object,
                                       parse_float=Decimal,
                                       parse_constant=lambda _: (_ for _ in ()).throw(ManifestDenied("HTTP_NONFINITE")))
                    except (ValueError, RecursionError):
                        return False
                stack.append((v, depth+1))
        elif type(value) is list:
            stack.extend((v, depth+1) for v in value)
        elif type(value) is str and TEXT_CONTRADICTION.search(value):
            return False
    return True


def _stop_scope(kind, status, valid):
    # A typed refusal/content-policy error is call-local even on HTTP 403.
    if not valid:
        return None
    if kind == "authentication" or (kind is None and status == 401):
        return "key_refusal"
    if kind == "payment_required" or (kind is None and status == 402):
        return "balance_refusal"
    if kind in {"permission_denied", "not_found", "invalid_request",
                "invalid_prompt", "string_too_long", "payload_too_large"}:
        return "request_refusal"
    return None


@dataclass(frozen=True, slots=True)
class ErrorWait:
    head: HTTPHead
    generation_id: str | None
    error_epoch: int
    cutoff_epoch: int
    last_epoch: int
    error_digest: str | None
    error_type: str | None
    stop_scope: str | None
    output_observed: bool
    ending: str | None
    ending_reason: str | None
    cost_units: int | None
    record_digest: str | None = None
    native_prompt: int | None = None
    native_completion: int | None = None
    native_reasoning: int | None = None
    normalized_completion: int | None = None
    record_output_positive: bool = False
    record_conflict: bool = False
    late_cost_observed: bool = False

    @property
    def connection_open(self):
        return False

    @property
    def waiting_for_record(self):
        return self.ending is None

    @property
    def cost_settleable(self):
        # This is evidence eligibility, not a ledger command. Do not consume
        # a numeric cost observed during the wait or a conflicting record.
        return (self.ending is not None and self.cost_units is not None and not self.record_conflict
                and (self.ending_reason != "record_wait_expired" or self.late_cost_observed))


def observe_error(head: HTTPHead, raw: bytes, *, observed_epoch: int,
                  body_complete: bool, output_observed: bool,
                  stream_generation_id: str | None = None, policy_v2: bool = False) -> ErrorWait:
    """First error event. Caller must have closed the connection.

    HTTP 4xx/5xx begins at header observation, not when the body finally
    arrives. An SSE error begins at the observed event time. A malformed
    body is evidence of uncertainty, never affirmative zero proof.
    """
    _require(type(head) is HTTPHead, "HTTP_HEAD")
    _integer(observed_epoch, head.observed_epoch)
    _require(type(body_complete) is bool and type(output_observed) is bool, "HTTP_OBSERVATION")
    _require(type(raw) is bytes and len(raw) <= ERROR_BODY_LIMIT, "HTTP_BODY_BOUND")
    if stream_generation_id is not None:
        _require(type(stream_generation_id) is str and GENERATION_ID.fullmatch(stream_generation_id) is not None,
                 "HTTP_GENERATION_ID")
    _require(head.generation_id is None or stream_generation_id is None
             or head.generation_id == stream_generation_id, "HTTP_GENERATION_CONFLICT")
    generation = head.generation_id or stream_generation_id
    error_epoch = head.observed_epoch if 400 <= head.status <= 599 else observed_epoch
    cutoff = error_epoch + WAIT_SECONDS
    kind = None
    # An actual authentication/payment refusal is enough to conservatively
    # stop unsent calls, even when its body is malformed. It is NOT enough
    # to prove zero usage if the body is unavailable or contradictory.
    scope = {401: "key_refusal", 402: "balance_refusal"}.get(head.status)
    zero = False
    if body_complete and raw:
        try:
            root = _json_body(raw, ERROR_BODY_LIMIT)
            error = root.get("error")
            if type(error) is dict:
                candidate = {**error, "metadata": {}} if policy_v2 and error.get("metadata") is None else error
                valid, kind = _error_type(candidate)
                scope = scope or _stop_scope(kind, head.status, valid)
                metadata = candidate.get("metadata")
                if policy_v2 and type(metadata) is dict and type(metadata.get("limit_source")) is str and metadata["limit_source"] in LIMIT_SOURCES:
                    scope = scope or "balance_refusal"
                zero = (valid and 400 <= head.status <= 599 and not output_observed
                        and (_zero_body_v2(root, error) if policy_v2 else _zero_body(root, error))
                        and (kind in ZERO_TYPES or (kind is None and head.status in ZERO_STATUSES)))
        except ManifestDenied:
            pass
    # A body observed too late cannot retroactively establish an ending.
    zero = zero and observed_epoch < cutoff
    expired = observed_epoch >= cutoff
    positive = policy_v2 and output_observed
    return ErrorWait(head, generation, error_epoch, cutoff, observed_epoch,
                     digest(raw) if raw else None, kind, scope, output_observed,
                     "failed" if positive else "reissue_exhausted" if zero else "indeterminate" if expired else None,
                     "stream_output_observed" if positive else "http_pre_stream_zero" if zero else "record_wait_expired" if expired else None,
                     0 if zero else None)


@dataclass(frozen=True, slots=True)
class GenerationRecord:
    evidence_digest: str
    native_prompt: int | None
    native_completion: int | None
    native_reasoning: int | None
    normalized_completion: int | None
    cost_units: int | None
    cost_exact_zero: bool
    output_positive: bool
    zero_proven: bool


def parse_record(status: int, raw: bytes, expected_id: str, *, policy_v2: bool = False) -> GenerationRecord:
    """Parse only a successful, ID-correlated generation metadata response.

    Null/absent counts are unknown; positive fractional cost never becomes
    exact zero by rounding. Native completion and reasoning are both needed
    for affirmative zero; conflicting normalized counts defeat that proof.
    """
    _require(type(status) is int and status == 200, "HTTP_RECORD_STATUS")
    _require(type(expected_id) is str and GENERATION_ID.fullmatch(expected_id) is not None, "HTTP_GENERATION_ID")
    root = _json_body(raw, RECORD_BODY_LIMIT)
    data = root.get("data")
    _require(type(data) is dict and data.get("id") == expected_id, "HTTP_RECORD_ID")
    def count(name):
        value = data.get(name)
        return None if value is None else _integer(value, 0, SAFE_INT)
    prompt = count("native_tokens_prompt")
    completion = count("native_tokens_completion")
    reasoning = count("native_tokens_reasoning")
    normalized = count("tokens_completion")
    # Text-only governed route: evidence of output media is not zero output.
    images = count("native_tokens_completion_images")
    media = count("num_media_completion")
    value = data.get("total_cost")
    cost = None
    exact_zero = False
    if value is not None:
        try:
            cost = _cost_units(value, normalize=policy_v2)
            exact_zero = Decimal(value) == 0
            if policy_v2 and not exact_zero:
                cost = max(1, cost)
        except DecimalException as exc:
            raise ManifestDenied("HTTP_RECORD_COST") from exc
    positive = any(x is not None and x > 0 for x in (completion, reasoning, normalized, images, media))
    zero = (completion == 0 and reasoning == 0 and not positive
            and ("tokens_completion" not in data or normalized == 0)
            and ("native_tokens_completion_images" not in data or images == 0)
            and ("num_media_completion" not in data or media == 0)
            and exact_zero)
    return GenerationRecord(digest(raw), prompt, completion, reasoning, normalized,
                            cost, exact_zero, positive, zero)


def successful_record(status, raw, expected_id, *, stream_usage, stream_cost):
    """Evidence only: native counts are never converted into charter counts.

    A missing normalized count remains unknown. Compare only matched
    dimensions. Independent prompt-count policy is a separate qualification.
    """
    r = parse_record(status, raw, expected_id, policy_v2=True)
    data = _json_body(raw, RECORD_BODY_LIMIT)["data"]
    prompt = data.get("tokens_prompt")
    if prompt is not None:
        prompt = _integer(prompt, 0, SAFE_INT)
    completion = r.normalized_completion
    comparisons = {}
    for name, reported, recorded in (
        ("prompt", stream_usage.get("prompt"), prompt),
        ("completion", stream_usage.get("completion"), completion),
        ("cost", stream_cost, r.cost_units),
    ):
        comparisons[name] = ("unknown" if reported is None or recorded is None
                             else "match" if reported == recorded else "mismatch")
    return {"nativePrompt":r.native_prompt,"nativeCompletion":r.native_completion,
            "nativeReasoning":r.native_reasoning,"normalizedPrompt":prompt,
            "normalizedCompletion":completion,"costUnits":r.cost_units,
            "comparisons":comparisons}


def expire_wait(state: ErrorWait, *, now: int) -> ErrorWait:
    """Call from startup/reconciliation; no inference deadline or grant input."""
    _integer(now, state.last_epoch)
    if state.ending is None and now >= state.cutoff_epoch:
        return replace(state, last_epoch=now, ending="indeterminate", ending_reason="record_wait_expired")
    return replace(state, last_epoch=now)


def observe_record(state: ErrorWait, status: int, raw: bytes, *, now: int, policy_v2: bool = False) -> ErrorWait:
    """A late record can settle cost, not change a frozen scientific ending.

    Conflicting complete cost observations fence future reconciliation rather
    than silently lowering the amount. The durable ledger integration must
    bind this evidence to the actual authenticated lookup and handle its
    separate cost settlement; this module never releases a hold itself.
    """
    _integer(now, state.last_epoch)
    _require(state.generation_id is not None, "HTTP_RECORD_NO_ID")
    # Establish the timeout *before* considering evidence at/after cutoff.
    state = expire_wait(state, now=now)
    record = parse_record(status, raw, state.generation_id, policy_v2=policy_v2)
    contradiction = ((state.output_observed or state.record_output_positive) and record.zero_proven
                     or (state.ending == "reissue_exhausted" and
                         (record.output_positive or (record.cost_units or 0) > 0))
                     or (state.cost_units is not None and record.cost_units is not None
                         and state.cost_units != record.cost_units)
                     or any(old is not None and new is not None and old != new for old, new in (
                         (state.native_prompt, record.native_prompt),
                         (state.native_completion, record.native_completion),
                         (state.native_reasoning, record.native_reasoning),
                         (state.normalized_completion, record.normalized_completion))))
    cost = state.cost_units
    if record.cost_units is not None:
        cost = max(cost or 0, record.cost_units)
    def maximum(old, new):
        return old if new is None else new if old is None else max(old, new)
    state = replace(state, cost_units=cost, record_digest=record.evidence_digest,
                    native_prompt=maximum(state.native_prompt, record.native_prompt),
                    native_completion=maximum(state.native_completion, record.native_completion),
                    native_reasoning=maximum(state.native_reasoning, record.native_reasoning),
                    normalized_completion=maximum(state.normalized_completion, record.normalized_completion),
                    record_output_positive=state.record_output_positive or record.output_positive,
                    record_conflict=state.record_conflict or contradiction,
                    late_cost_observed=state.late_cost_observed or
                    (now >= state.cutoff_epoch and record.cost_units is not None))
    if state.ending is not None:
        return state
    if policy_v2 and (record.output_positive or (record.cost_units or 0) > 0):
        return replace(state, ending="failed", ending_reason="record_positive")
    if state.record_conflict:
        return state
    if record.zero_proven and not state.output_observed:
        return replace(state, ending="reissue_exhausted", ending_reason="record_zero")
    if record.output_positive or (record.cost_units or 0) > 0:
        return replace(state, ending="failed", ending_reason="record_positive")
    return state
