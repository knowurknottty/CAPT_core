"""Effect-free route qualification plan compiler and admission predicates.

Source bytes are verified against trusted commitments before compilation. No
grant, transport or runtime authority is created here. The caller must bind the
result and request bytes in the authenticated, transactional send path.
"""
from __future__ import annotations

import csv
import io
import json
import re
from dataclasses import dataclass
from decimal import Decimal
from types import MappingProxyType
from typing import Mapping, AbstractSet

from .manifest_execution_contract import (
    _require, _integer, _string, _unique_object, _SHA, digest, ManifestDenied, Liability,
)

_COLUMNS = ("call_sequence invocation_id phase model_key model_id provider precision "
            "allow_fallbacks dispatch_wave start_condition calls_in_wave call_role "
            "max_input_tokens overhead_reserve max_generated_tokens call_token_limit "
            "deadline_seconds reissue_ids prompt_sha256 route_hash dispatchable").split()
UNITS_PER_USD = 10_000_000_000


@dataclass(frozen=True, slots=True)
class ProbeCall:
    invocation_id: str
    sequence: int
    wave: int
    role: str
    input_tokens: int
    overhead_tokens: int
    generated_tokens: int
    execution_seconds: int
    token_limit: int
    max_cost_units: int
    prompt_hash: str
    request_hash: str
    request_bytes: bytes | None  # None only for digest-bound ledger projection
    prompt_rate_units: int
    completion_rate_units: int


@dataclass(frozen=True, slots=True)
class ProbePlan:
    model: str
    endpoint: str
    declared_precision: str
    source_hash: str
    prompts_hash: str
    settings_hash: str
    calls: Mapping[str, ProbeCall]
    accepted_model_names: tuple[str, ...] = ()
    accepted_provider_names: tuple[str, ...] = ()
    deadline_ceiling_seconds: int = 10800

    @property
    def token_ceiling(self) -> int:
        return sum(c.token_limit for c in self.calls.values())

    @property
    def cost_ceiling_units(self) -> int:
        return sum(c.max_cost_units for c in self.calls.values())


def _json(raw):
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object,
                          parse_float=Decimal,
                          parse_constant=lambda x: (_ for _ in ()).throw(ManifestDenied("PROBE_NONFINITE")))
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise ManifestDenied("PROBE_JSON") from exc


def _positive_decimal(v):
    _require(type(v) in (Decimal, int), "PROBE_PRICE_TYPE")
    d = Decimal(v)
    _require(d.is_finite() and d > 0, "PROBE_PRICE")
    return d


def compile_probe_plan(*, call_bytes: bytes, prompt_bytes: bytes, settings_bytes: bytes,
                       expected_call_hash: str, expected_prompt_hash: str,
                       expected_settings_hash: str, model_key: str,
                       provider_name: str, expected_precision: str,
                       accepted_model_names: tuple[str, ...] | None = None,
                       deadline_ceiling_seconds: int = 10800) -> ProbePlan:
    """Derive all R0 request bytes directly from three pinned source artifacts."""
    for raw, expected in ((call_bytes, expected_call_hash), (prompt_bytes, expected_prompt_hash),
                          (settings_bytes, expected_settings_hash)):
        _require(isinstance(raw, bytes) and digest(raw) == _string(expected, _SHA), "PROBE_SOURCE_HASH")
    settings = _json(settings_bytes)
    _require(type(settings) is dict and set(settings) == {"shared", "models"}, "PROBE_SETTINGS")
    shared = settings["shared"]
    _require(shared == {
        "messages": "one user message holding the assembled prompt; no system message, tools or response_format",
        "max_tokens": "the call's max_generated_tokens (reasoning and visible output together)",
        "reasoning": {"effort": "high"}, "stream": True, "seed": "not sent",
        "provider": {"allow_fallbacks": False, "require_parameters": True},
        "client_retries": 0, "follow_redirects": False,
    }, "PROBE_SHARED_SETTINGS")
    _require(type(settings["models"]) is dict and model_key in settings["models"], "PROBE_MODEL_KEY")
    model = settings["models"][model_key]
    required = {"model", "provider_order", "max_price_usd_per_million", "temperature", "top_p"}
    _require(type(model) is dict and required <= model.keys() <= required | {"top_k"}, "PROBE_MODEL_SETTINGS")
    model_id = _string(model["model"])
    names = (model_id,) if accepted_model_names is None else accepted_model_names
    _require(type(names) is tuple and 1 <= len(names) <= 2 and names[0] == model_id
             and all(type(n) is str and 0 < len(n) <= 255 for n in names)
             and len(set(names)) == len(names), "PROBE_ACCEPTED_MODELS")
    _integer(deadline_ceiling_seconds, 7208, 86400)
    _require(type(provider_name) is str and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/ -]{0,191}", provider_name) is not None
             and provider_name == provider_name.strip(), "PROBE_PROVIDER_NAME")
    endpoints = model["provider_order"]
    _require(type(endpoints) is list and len(endpoints) == 1, "PROBE_ROUTE")
    endpoint = _string(endpoints[0])
    _require(endpoint.endswith("/" + expected_precision), "PROBE_PRECISION")
    prices = model["max_price_usd_per_million"]
    _require(type(prices) is dict and set(prices) == {"prompt", "completion"}, "PROBE_PRICES")
    prompt_price, output_price = (_positive_decimal(prices[k]) for k in ("prompt", "completion"))
    _require(output_price >= prompt_price, "PROBE_OUTPUT_RATE")
    per_token = output_price * UNITS_PER_USD / 1_000_000
    _require(per_token == per_token.to_integral_value(), "PROBE_MONEY_UNIT")
    rate = _integer(int(per_token), 1)
    input_per_token = prompt_price * UNITS_PER_USD / 1_000_000
    _require(input_per_token == input_per_token.to_integral_value(), "PROBE_MONEY_UNIT")
    input_rate = _integer(int(input_per_token), 1)
    sampling = {}
    for key, max_value in (("temperature", 2), ("top_p", 1)):
        v = model[key]
        _require(type(v) in (Decimal, int) and 0 <= v <= max_value, "PROBE_SAMPLING")
        sampling[key] = float(v)
    if "top_k" in model:
        sampling["top_k"] = _integer(model["top_k"], 1)
    prompts = {}
    for line in prompt_bytes.splitlines():
        p = _json(line)
        _require(type(p) is dict and set(p) == {"invocation_id", "prompt"}
                 and type(p["prompt"]) is str, "PROBE_PROMPT")
        i = _string(p["invocation_id"])
        _require(i not in prompts, "PROBE_DUPLICATE_PROMPT")
        prompts[i] = p["prompt"]
    reader = csv.DictReader(io.StringIO(call_bytes.decode("utf-8"), newline=""))
    _require(reader.fieldnames == _COLUMNS, "PROBE_COLUMNS")
    calls = {}
    for sequence, row in enumerate(reader, 1):
        _require(set(row) == set(_COLUMNS) and all(type(x) is str for x in row.values()), "PROBE_ROW")
        _require(sequence <= 99 and row["call_sequence"] == str(sequence), "PROBE_SEQUENCE")
        i = _string(row["invocation_id"])
        _require(i not in calls and i in prompts, "PROBE_ID")
        wave = min(sequence, 4)
        gen = 1000 if sequence <= 3 else 90100 if sequence == 4 else 7500
        role = "probe" if sequence <= 3 else "burst-long" if sequence == 4 else "burst-normal"
        # All numerical values and structural rules must agree with source.
        # The study's current route-witness shape has 3 serial probes and 96 parallel calls.
        expected = dict(phase="R0", model_key=model_key, model_id=model_id,
                        provider=provider_name, precision=expected_precision,
                        allow_fallbacks="false", dispatch_wave=str(wave),
                        start_condition="none" if sequence == 1 else "all_earlier_probes_passed",
                        calls_in_wave="1" if sequence <= 3 else "96", call_role=role,
                        max_input_tokens="2000", overhead_reserve="500",
                        max_generated_tokens=str(gen), call_token_limit=str(2500+gen),
                        deadline_seconds=str((gen*2+24)//25), reissue_ids="",
                        route_hash="UNSET", dispatchable="NO")
        _require(all(row[k] == v for k,v in expected.items()), "PROBE_SOURCE_EQUIVALENCE")
        prompt = prompts[i]
        prompt_hash = digest(prompt.encode("utf-8"))
        _require(row["prompt_sha256"] == prompt_hash.removeprefix("sha256:"), "PROBE_PROMPT_HASH")
        body = {
            "model": model_id, "messages": [{"role": "user", "content": prompt}],
            "max_tokens": gen, "reasoning": {"effort": "high"}, "stream": True,
            "provider": {"order": [endpoint], "only": [endpoint], "allow_fallbacks": False,
                         "require_parameters": True,
                         "max_price": {"prompt": float(prompt_price), "completion": float(output_price)}},
            **sampling,
        }
        request = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                             allow_nan=False).encode("utf-8")
        calls[i] = ProbeCall(i, sequence, wave, role, 2000, 500, gen, (gen*2+24)//25,
                             2500+gen, (2500+gen)*rate, prompt_hash, digest(request), request, input_rate, rate)
    _require(len(calls) == 99 and set(calls) == set(prompts), "PROBE_INVENTORY")
    return ProbePlan(model_id, endpoint, expected_precision, expected_call_hash,
                     expected_prompt_hash, expected_settings_hash, MappingProxyType(calls), names,
                     tuple(dict.fromkeys((provider_name, endpoint))), deadline_ceiling_seconds)


@dataclass(frozen=True, slots=True)
class ProbeAttempt:
    """Projection of one authoritative R0 attempt, not provider evidence itself."""
    state: str
    reported_tokens: int | None = None
    reported_cost_units: int | None = None

    cost_reconciled: bool = False

    def __post_init__(self):
        _require(type(self.cost_reconciled) is bool and (not self.cost_reconciled or self.reported_cost_units is not None), "PROBE_COST_RECONCILIATION")
        _require(self.state in {"reserved", "started", "passed", "failed", "indeterminate", "reissue_exhausted", "record_wait"},
                 "PROBE_HISTORY")
        for value in (self.reported_tokens, self.reported_cost_units):
            if value is not None:
                _integer(value)
        if self.state in {"reserved", "started"}:
            _require(self.reported_tokens is None and self.reported_cost_units is None,
                     "PROBE_OPEN_USAGE")
        if self.state == "passed":
            _require(self.reported_tokens is not None and self.reported_cost_units is not None,
                     "PROBE_PASS_UNKNOWN")


@dataclass(frozen=True, slots=True)
class ProbeAdmission:
    call: ProbeCall
    phase_liability: Liability
    account_liability: Liability


def probe_eligible(plan: ProbePlan, *, attempt_id: str, history: Mapping[str, ProbeAttempt],
                   now_epoch: int, expires_at_epoch: int, stopped: bool,
                   max_open: int, phase_liability: Liability,
                   account_liability: Liability, account_limit: Liability,
                   prior_grant_attempt_ids: AbstractSet[str]) -> ProbeAdmission:
    """Pure sequencing and conservative budget checks, not a dispatch permit.

    All projections, time, stop state, prior IDs and account ceilings must be
    obtained from authoritative RuntimeService state within the reservation
    transaction. Account liability includes this phase and every other grant,
    including settled and unresolved usage within the account budget epoch.
    This function cannot attest to projection completeness or reserve durably.
    A paused R0 is terminal for this grant; there are no retries.
    """
    _require(type(stopped) is bool and not stopped, "PROBE_STOPPED")
    _require(_integer(now_epoch, 1) < _integer(expires_at_epoch, 1), "PROBE_EXPIRED")
    _require(attempt_id in plan.calls and attempt_id not in history
             and attempt_id not in prior_grant_attempt_ids, "PROBE_ATTEMPT")
    _require(set(history) <= plan.calls.keys() and
             all(isinstance(a, ProbeAttempt) for a in history.values()), "PROBE_HISTORY")
    call = plan.calls[attempt_id]
    _require(all(c.invocation_id in history and history[c.invocation_id].state == "passed"
                 for c in plan.calls.values() if c.role == "probe" and c.sequence < call.sequence),
             "PROBE_GATE")
    _require(all(c.invocation_id in history for c in plan.calls.values()
                 if c.wave == call.wave and c.sequence < call.sequence), "PROBE_ORDER")
    _require(sum(a.state in {"reserved", "started"} for a in history.values()) <
             _integer(max_open, 1, 96), "PROBE_CONCURRENCY")
    _require(all(isinstance(x, Liability) for x in (phase_liability, account_liability, account_limit)),
             "PROBE_LIABILITY_TYPE")
    tokens = cost = 0
    for i, attempt in history.items():
        c = plan.calls[i]
        t = c.token_limit if attempt.reported_tokens is None else attempt.reported_tokens
        u = c.max_cost_units if attempt.reported_cost_units is None else attempt.reported_cost_units
        if attempt.state == "indeterminate":
            t = max(t, c.token_limit)
            if not attempt.cost_reconciled:
                u = max(u, c.max_cost_units)
        tokens += t
        cost += u
        # The affected R0 phase is fenced on any individual measured overrun.
        _require(t <= c.token_limit and u <= c.max_cost_units, "PROBE_PRIOR_OVERRUN")
    _require(phase_liability.tokens >= tokens and phase_liability.cost_units >= cost,
             "PROBE_PHASE_LIABILITY_UNDERSTATED")
    _require(account_liability.tokens >= phase_liability.tokens and
             account_liability.cost_units >= phase_liability.cost_units,
             "PROBE_ACCOUNT_LIABILITY_UNDERSTATED")
    phase = phase_liability.reserve(call, token_ceiling=plan.token_ceiling,
                                    cost_ceiling=plan.cost_ceiling_units)
    account = account_liability.reserve(call, token_ceiling=account_limit.tokens,
                                        cost_ceiling=account_limit.cost_units)
    return ProbeAdmission(call, phase, account)
