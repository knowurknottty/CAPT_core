"""Proposed J13 independent count-file format and evidence projection.

No tokenizer is run here. An independently pinned source file and tokenizer
policy are required. Native, normalized and local measurements remain distinct;
the deltas are descriptive, never a qualification or equivalence judgment.
"""
from dataclasses import dataclass
import json
import re
from types import MappingProxyType
from .contracts import canonical_json
from .manifest_execution_contract import ManifestDenied,_require,_integer,_string,_SHA,_unique_object,digest
from .manifest_route_probe import ProbePlan

PLAIN_SHA=re.compile(r"[0-9a-f]{64}\Z")
MAX_COUNT_FILE=4*1024*1024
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
