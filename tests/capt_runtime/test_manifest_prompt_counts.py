import json
import pytest
from capt_runtime.contracts import canonical_json
from capt_runtime.manifest_execution_contract import digest,ManifestDenied
from capt_runtime.manifest_prompt_counts import CountPolicy,load_counts,compare_attempt
from capt_runtime.manifest_route_probe import compile_probe_plan
from test_manifest_route_probe import sources

def fixture():
    c,p,s=sources()
    plan=compile_probe_plan(call_bytes=c,prompt_bytes=p,settings_bytes=s,expected_call_hash=digest(c),
        expected_prompt_hash=digest(p),expected_settings_hash=digest(s),model_key="FIX",provider_name="Fixture",expected_precision="fp8")
    policy=CountPolicy("synthetic-counter","1","a"*64,"raw-user-text-v1")
    rows=[dict(model_key="FIX",invocation_id=i,prompt_sha256=plan.calls[i].prompt_hash.removeprefix("sha256:"),
            prompt_tokens=7,tokenizer_backend=policy.tokenizer_backend,tokenizer_version=policy.tokenizer_version,
            tokenizer_asset_sha256=policy.tokenizer_asset_sha256,counting_policy=policy.counting_policy) for i in sorted(plan.calls)]
    return rows,{"FIX":plan},{"FIX":policy}

def raw(rows):return b"".join(canonical_json(x).encode()+b"\n" for x in rows)
def test_exact_file_and_unknown_comparison():
    rows,plans,policies=fixture();data=raw(rows)
    counts=load_counts(data,expected_digest=digest(data),plans=plans,policies=policies)
    assert len(counts)==99
    r=counts[("FIX",rows[0]["invocation_id"])]
    report=compare_attempt(r,{"receipt":{"inputTokens":8},"http":{"lookupAttempts":[{"outcome":"success_record",
                    "evidence":{"normalizedPrompt":8,"nativePrompt":9,"comparisons":{"prompt":"match"}}}]}})
    assert report["streamMinusLocal"]==report["recordNormalizedMinusLocal"]==1
    assert report["recordNativeMinusLocal"]==2 and report["qualification"]=="not_evaluated"
    missing=compare_attempt(r,{})
    assert missing["streamMinusLocal"] is missing["recordNativeMinusLocal"] is None

@pytest.mark.parametrize("mutation",["missing","duplicate","order","prompt","metadata","negative","wrong-digest","noncanonical"])
def test_refusal(mutation):
    rows,plans,policies=fixture()
    if mutation=="missing":rows.pop()
    if mutation=="duplicate":rows[1]=rows[0]
    if mutation=="order":rows[0],rows[1]=rows[1],rows[0]
    if mutation=="prompt":rows[0]["prompt_sha256"]="0"*64
    if mutation=="metadata":rows[0]["tokenizer_version"]="unapproved"
    if mutation=="negative":rows[0]["prompt_tokens"]=-1
    data=raw(rows)
    if mutation=="noncanonical":data=data.replace(b":",b": ",1)
    expected=digest(data if mutation!="wrong-digest" else b"wrong")
    with pytest.raises(ManifestDenied):load_counts(data,expected_digest=expected,plans=plans,policies=policies)
