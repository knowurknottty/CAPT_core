"""J13 independent count-file format and evidence projection.

No tokenizer is run here. An independently pinned source file and tokenizer
policy are required. Native, normalized and local measurements remain distinct;
compare_phase retains the historical descriptive projection. The separate
qualify_success_record function implements the J13 native-record decision rule
used by the provider record-wait reducer.
"""
from dataclasses import asdict, dataclass
import json
from decimal import Decimal
from fractions import Fraction
import math
import re
from types import MappingProxyType
from .contracts import canonical_json
from .manifest_execution_contract import ManifestDenied,_require,_integer,_string,_SHA,_unique_object,digest
from .manifest_route_probe import ProbePlan, UNITS_PER_USD

PLAIN_SHA=re.compile(r"[0-9a-f]{64}\Z")
MAX_COUNT_FILE=4*1024*1024
BILLED_RATE_MARGIN_USD = Decimal("0.000001")
FIELDS=frozenset({"model_key","invocation_id","prompt_sha256","prompt_tokens",
                  "tokenizer_backend","tokenizer_version","tokenizer_asset_sha256","counting_policy"})

@dataclass(frozen=True,slots=True)
class CountPolicy:
    tokenizer_backend: str
    tokenizer_version: str
    tokenizer_asset_sha256: str
    counting_policy: str
    def __post_init__(self):
        for s in (self.tokenizer_backend,self.tokenizer_version,self.counting_policy):
            _require(type(s) is str and 0<len(s)<=255 and s==s.strip(),"J13_COUNT_POLICY")
        _string(self.tokenizer_asset_sha256,PLAIN_SHA)

@dataclass(frozen=True,slots=True)
class CountRecord:
    model_key: str
    invocation_id: str
    prompt_sha256: str
    prompt_tokens: int
    policy: CountPolicy
    route_binding: tuple[str,...]

def _binding(plan,call):
    return (plan.model,plan.endpoint,plan.declared_precision,plan.source_hash,
            plan.prompts_hash,plan.settings_hash,call.request_hash)

def load_counts(raw,*,expected_digest,plans,policies):
    """Validate a complete canonical UTF-8 JSONL file against pinned plans.

    policies come from a separately reviewed manifest, never from raw.
    A synthetic single-model file is permitted for offline unit tests; a real
    three-model study must supply all three exact compiled plans.
    """
    _require(type(raw) is bytes and 0<len(raw)<=MAX_COUNT_FILE and digest(raw)==_string(expected_digest,_SHA)
             and raw.endswith(b"\n"),"J13_COUNT_FILE")
    _require(bool(plans) and set(plans)==set(policies) and all(type(p) is ProbePlan for p in plans.values())
             and all(type(p) is CountPolicy for p in policies.values()),"J13_COUNT_PLANS")
    expected=sorted((model,i) for model,plan in plans.items() for i in plan.calls)
    lines=raw.split(b"\n")[:-1]
    _require(len(lines)==len(expected),"J13_COUNT_COVERAGE")
    result={}
    for line,key in zip(lines,expected):
        try:
            obj=json.loads(line.decode("utf-8"),object_pairs_hook=_unique_object,
                           parse_constant=lambda _: (_ for _ in ()).throw(ManifestDenied("J13_COUNT_JSON")))
            canonical=canonical_json(obj).encode("utf-8")
        except (UnicodeError,ValueError,RecursionError) as exc:
            raise ManifestDenied("J13_COUNT_JSON") from exc
        _require(type(obj) is dict and set(obj)==FIELDS and canonical==line,
                 "J13_COUNT_CANONICAL")
        _require((obj["model_key"],obj["invocation_id"])==key,"J13_COUNT_ORDER")
        model,i=key; call=plans[model].calls[i]
        _require(obj["prompt_sha256"]==call.prompt_hash.removeprefix("sha256:"),"J13_COUNT_PROMPT")
        p=CountPolicy(obj["tokenizer_backend"],obj["tokenizer_version"],obj["tokenizer_asset_sha256"],obj["counting_policy"])
        _require(p==policies[model],"J13_COUNT_POLICY")
        result[key]=CountRecord(model,i,obj["prompt_sha256"],_integer(obj["prompt_tokens"],1,2**53-1),p,_binding(plans[model],call))
    return MappingProxyType(result)

def compare_phase(record,phase):
    """Project a comparison from a trusted replayed phase, never a loose attempt.

    The caller must obtain phase from the verified EventStore replay. The
    canonical manifest binds the compiled source/route and attempt selection.
    This is descriptive evidence, not a qualification or signature verifier.
    """
    from .aggregates.offline_probe import project
    _require(type(record) is CountRecord and type(phase) is dict,"J13_COUNT_PHASE")
    raw=phase.get("manifestRaw")
    _require(type(raw) is str,"J13_COUNT_PHASE")
    _,plan=project(raw)
    c=plan.calls.get(record.invocation_id)
    _require(c is not None and _binding(plan,c)==record.route_binding
             and c.prompt_hash.removeprefix("sha256:")==record.prompt_sha256,
             "J13_COUNT_PHASE_BINDING")
    attempt=phase["attempts"].get(record.invocation_id,{})
    _require(type(attempt) is dict,"J13_COUNT_ATTEMPT")
    receipt=attempt.get("receipt") or {}
    _require(not receipt or receipt.get("attemptId")==record.invocation_id,"J13_COUNT_ATTEMPT_ID")
    entries=attempt.get("http",{}).get("lookupAttempts",[])
    records=[r for r in entries if r.get("outcome")=="success_record"]
    _require(len(records)<=1,"J13_COUNT_DUPLICATE_RECORD")
    evidence=records[0]["evidence"] if records else {}
    stream=receipt.get("inputTokens")
    normalized=evidence.get("normalizedPrompt")
    native=evidence.get("nativePrompt")
    def delta(x):
        return None if x is None else _integer(x,0,2**53-1)-record.prompt_tokens
    return {"modelKey":record.model_key,"invocationId":record.invocation_id,"promptSha256":record.prompt_sha256,
            "phaseManifestDigest":digest(raw.encode()),"localPrompt":record.prompt_tokens,"streamPrompt":stream,"recordNormalizedPrompt":normalized,
            "recordNativePrompt":native,"streamMinusLocal":delta(stream),
            "recordNormalizedMinusLocal":delta(normalized),"recordNativeMinusLocal":delta(native),
            "streamRecordComparisons":evidence.get("comparisons"),"qualification":"not_evaluated"}


def validate_record_inputs(record, plan, stream_usage, stream_cost):
    """Validate trusted inputs separately from untrusted provider response."""
    from .offline_probe_sse import SAFE_INT
    _require(type(record) is CountRecord and type(plan) is ProbePlan,
             "J13_COUNT_PHASE")
    call = plan.calls.get(record.invocation_id)
    _require(call is not None and _binding(plan, call) == record.route_binding
             and call.prompt_hash.removeprefix("sha256:") == record.prompt_sha256,
             "J13_COUNT_PHASE_BINDING")
    local = _integer(record.prompt_tokens, 1, SAFE_INT)
    _require(type(stream_usage) is dict, "J13_STREAM_USAGE")
    def optional_count(value):
        return None if value is None else _integer(value, 0, SAFE_INT)
    sp = optional_count(stream_usage.get("prompt"))
    sc = optional_count(stream_usage.get("completion"))
    su = optional_count(stream_cost)
    return call, local, sp, sc, su


def qualify_success_record(record, plan, *, status, raw, generation_id,
                           stream_usage, stream_cost):
    """Evaluate J13's native-count/price rule without changing a call ending.

    Inputs must originate from a verified count-file load, pinned plan and
    authenticated wire observation. The result is a deterministic policy
    projection, not permission to dispatch or release a reservation.
    """
    from .provider_http_evidence import parse_record, _json_body, RECORD_BODY_LIMIT
    from .offline_probe_sse import SAFE_INT

    call, local, sp, sc, su = validate_record_inputs(record, plan, stream_usage, stream_cost)
    def optional_count(value):
        return None if value is None else _integer(value, 0, SAFE_INT)
    parsed = parse_record(status, raw, generation_id, policy_v2=True)
    data = _json_body(raw, RECORD_BODY_LIMIT)["data"]
    np, nc, cost = parsed.native_prompt, parsed.native_completion, parsed.cost_units
    normalized_prompt = optional_count(data.get("tokens_prompt"))
    names = {"model": data.get("model"), "provider": data.get("provider_name")}
    def name_status(value, accepted):
        return ("missing" if value is None else
                "match" if type(value) is str and value in accepted else "wrong")
    name_checks = {"model": name_status(names["model"], plan.accepted_model_names),
                   "provider": name_status(names["provider"], plan.accepted_provider_names)}
    def comparison(a, b):
        return "unknown" if a is None or b is None else "match" if a == b else "mismatch"
    def maximum(a, b):
        return b if a is None else a if b is None else max(a, b)
    def delta(value):
        return None if value is None else value - local
    overhead = {"stream": delta(sp), "native": delta(np)}
    overhead_pass = all(v is not None and 0 <= v <= call.overhead_tokens
                        for v in overhead.values())
    complete = all(v is not None for v in (np, nc, cost))
    stream_complete = all(v is not None for v in (sp, sc, su))
    # Compare the raw decimal exactly before ledger normalization. Never
    # apply the rate margin to the separately reserved cost or budget.
    rate_ceiling = None if np is None or nc is None else (
        np * call.prompt_rate_units + nc * call.completion_rate_units)
    raw_cost = None if cost is None else Decimal(data["total_cost"])
    raw_units = None if raw_cost is None else Fraction(raw_cost) * UNITS_PER_USD
    margin_units = Fraction(BILLED_RATE_MARGIN_USD) * UNITS_PER_USD
    rate_overrun = (raw_units is not None and rate_ceiling is not None
                    and raw_units > rate_ceiling + margin_units)
    # Hold the full native charge, rounded only upward to the ledger unit.
    held_cost = maximum(su, None if raw_units is None else math.ceil(raw_units))
    hp, hc = maximum(sp, np), maximum(sc, nc)
    held_tokens = None if hp is None or hc is None else hp + hc
    cost_overrun = held_cost is not None and held_cost > call.max_cost_units
    token_overrun = held_tokens is not None and held_tokens > call.token_limit
    wrong_route = "wrong" in name_checks.values()
    reasons = []
    if not complete: reasons.append("record_incomplete")
    if not stream_complete: reasons.append("stream_usage_incomplete")
    if any(v != "match" for v in name_checks.values()): reasons.append("route_name")
    if not overhead_pass: reasons.append("overhead")
    if rate_overrun: reasons.append("billed_rate")
    if cost_overrun: reasons.append("reserved_cost")
    if token_overrun: reasons.append("reserved_tokens")
    return {
        "recordDigest": parsed.evidence_digest,
        "recordComplete": complete, "streamComplete": stream_complete,
        "nativePrompt": np, "nativeCompletion": nc, "nativeReasoning": parsed.native_reasoning,
        "normalizedPrompt": normalized_prompt, "normalizedCompletion": parsed.normalized_completion,
        "costUnits": cost, "nameChecks": name_checks,
        "comparisons": {"prompt": comparison(sp, np), "completion": comparison(sc, nc),
                        "cost": comparison(su, cost)},
        "overhead": overhead, "overheadPassed": overhead_pass,
        "billedRateCeilingUnits": rate_ceiling, "rateOverrun": rate_overrun,
        "rawBilledCostUSD": None if raw_cost is None else str(raw_cost),
        "billedRateMarginUSD": str(BILLED_RATE_MARGIN_USD),
        "heldPrompt": hp, "heldCompletion": hc, "heldTokens": held_tokens,
        "heldCostUnits": held_cost, "costOverrun": cost_overrun, "tokenOverrun": token_overrun,
        "qualificationPassed": not reasons, "reasons": reasons,
        "stopModel": wrong_route or rate_overrun or cost_overrun or token_overrun,
    }


def build_count_binding(raw, *, expected_digest, plans, policies, model_key):
    """Build a deterministic per-model binding from the complete count file.

    Only the selected model's counts enter the binding; the digest commits
    to the entire independently approved file. This does not sign or attach
    a provider manifest.
    """
    counts = load_counts(raw, expected_digest=expected_digest, plans=plans, policies=policies)
    _require(model_key in plans, "J13_COUNT_MODEL")
    plan = plans[model_key]
    return {
        "schema": "manhattan.r0.native-count-binding.v1",
        "countFileDigest": expected_digest,
        "modelKey": model_key,
        "policy": asdict(policies[model_key]),
        "counts": [
            {"invocationId": i, "promptSha256": counts[model_key, i].prompt_sha256,
             "promptTokens": counts[model_key, i].prompt_tokens}
            for i in sorted(plan.calls)
        ],
    }


def project_count_binding(binding, plan):
    """Reconstruct count records from a separately authenticated binding.

    This is structural validation only. A manifest issuer must compare the
    entire binding to build_count_binding using the externally approved
    bytes and policy before signing. Never trust a self-declared file digest.
    """
    _require(type(binding) is dict and set(binding) == {
        "schema", "countFileDigest", "modelKey", "policy", "counts"}
        and binding["schema"] == "manhattan.r0.native-count-binding.v1"
        and type(plan) is ProbePlan, "J13_COUNT_BINDING")
    _string(binding["countFileDigest"], _SHA)
    model = _string(binding["modelKey"])
    obj = binding["policy"]
    _require(type(obj) is dict and set(obj) == {
        "tokenizer_backend", "tokenizer_version", "tokenizer_asset_sha256",
        "counting_policy"}, "J13_COUNT_POLICY")
    policy = CountPolicy(**obj)
    rows = binding["counts"]
    _require(type(rows) is list and len(rows) == len(plan.calls), "J13_COUNT_COVERAGE")
    result = {}
    for row, i in zip(rows, sorted(plan.calls)):
        _require(type(row) is dict and set(row) == {"invocationId", "promptSha256", "promptTokens"}
                 and row["invocationId"] == i, "J13_COUNT_ORDER")
        call = plan.calls[i]
        _require(row["promptSha256"] == call.prompt_hash.removeprefix("sha256:"),
                 "J13_COUNT_PROMPT")
        result[i] = CountRecord(model, i, row["promptSha256"],
                                _integer(row["promptTokens"], 1, 2**53-1),
                                policy, _binding(plan, call))
    return MappingProxyType(result)
