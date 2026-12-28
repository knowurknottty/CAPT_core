import json
from dataclasses import replace
from decimal import Decimal

import pytest

from capt_runtime.manifest_execution_contract import digest, ManifestDenied
from capt_runtime.manifest_prompt_counts import load_counts, qualify_success_record
from test_manifest_prompt_counts import fixture, raw


@pytest.fixture
def evaluate():
    rows, plans, policies = fixture()
    body = raw(rows)
    counts = load_counts(body, expected_digest=digest(body), plans=plans, policies=policies)
    plan = plans["FIX"]
    record = counts["FIX", "fixture-1"]
    call = plan.calls[record.invocation_id]

    def run(*, stream_prompt=10, stream_completion=20, stream_cost=1,
            record_override=None, local_record=record, accepted_names=None):
        data = {"id": "gen-test", "model": plan.model, "provider_name": "Fixture",
                "native_tokens_prompt": 12, "native_tokens_completion": 19,
                "native_tokens_reasoning": 15, "tokens_prompt": 9000,
                "tokens_completion": 9000, "total_cost": 0}
        data.update(record_override or {})
        # Preserve the exact decimal lexeme rather than converting to float.
        exact = data.get("total_cost")
        if isinstance(exact, Decimal):
            data["total_cost"] = "EXACT_COST"
        encoded = json.dumps({"data": data})
        if isinstance(exact, Decimal):
            encoded = encoded.replace('"EXACT_COST"', str(exact))
        chosen = plan if accepted_names is None else replace(plan, accepted_model_names=accepted_names)
        return qualify_success_record(local_record, chosen, status=200,
            raw=encoded.encode(), generation_id="gen-test",
            stream_usage={"prompt": stream_prompt, "completion": stream_completion},
            stream_cost=stream_cost)
    return run, call


def test_native_not_normalized_and_mismatch_is_report_only(evaluate):
    run, _ = evaluate
    result = run()
    assert result["qualificationPassed"] and not result["stopModel"]
    assert result["comparisons"] == {"prompt": "mismatch", "completion": "mismatch", "cost": "mismatch"}
    assert result["heldTokens"] == 32
    assert result["normalizedPrompt"] == result["normalizedCompletion"] == 9000
    assert result["heldCostUnits"] == 1


@pytest.mark.parametrize("value,passed", [(6, False), (7, True), (507, True), (508, False)])
@pytest.mark.parametrize("source", ["stream", "native"])
def test_both_overhead_sources(evaluate, value, passed, source):
    run, _ = evaluate
    kwargs = {"stream_prompt": value} if source == "stream" else {
        "record_override": {"native_tokens_prompt": value}}
    result = run(**kwargs)
    assert result["qualificationPassed"] is passed
    assert not result["stopModel"]


@pytest.mark.parametrize("field", ["native_tokens_prompt", "native_tokens_completion", "total_cost"])
def test_partial_record_is_not_complete(evaluate, field):
    run, _ = evaluate
    result = run(record_override={field: None})
    assert not result["recordComplete"] and not result["qualificationPassed"]
    assert not result["stopModel"]


@pytest.mark.parametrize("field", ["model", "provider_name"])
@pytest.mark.parametrize("value,stop", [(None, False), ("wrong", True), (" Fixture ", True)])
def test_route_names(evaluate, field, value, stop):
    run, _ = evaluate
    result = run(record_override={field: value})
    assert not result["qualificationPassed"] and result["stopModel"] is stop


def test_rate_uses_record_not_held_counts(evaluate):
    run, call = evaluate
    limit = 12 * call.prompt_rate_units + 19 * call.completion_rate_units
    result = run(stream_prompt=100, stream_completion=200, record_override={"total_cost": Decimal(limit + 10001) / 10**10})
    assert result["billedRateCeilingUnits"] == limit
    assert result["rateOverrun"] and result["stopModel"]
    equal = run(record_override={"total_cost": limit / 10**10})
    assert equal["qualificationPassed"] and not equal["rateOverrun"]


@pytest.mark.parametrize("extra,stop", [
    ("0", False), ("0.0000000001", False), ("0.000001", False),
    ("0.00000100000000000000000000000000000001", True)])
def test_exact_rounding_margin(evaluate, extra, stop):
    run, call = evaluate
    limit = 12 * call.prompt_rate_units + 19 * call.completion_rate_units
    from decimal import localcontext
    with localcontext() as ctx:
        ctx.prec = 80
        total = Decimal(limit) / 10**10 + Decimal(extra)
    out = run(record_override={"total_cost": total})
    assert out["rateOverrun"] is stop
    assert out["stopModel"] is stop
    assert Decimal(out["rawBilledCostUSD"]) == total
    assert Decimal(out["heldCostUnits"]) / 10**10 >= total


def test_dated_alias_native_record(evaluate):
    run, _ = evaluate
    result = run(record_override={"model": "fixture/model-20261214"},
                 accepted_names=("fixture/model", "fixture/model-20261214"))
    assert result["qualificationPassed"] and result["nameChecks"]["model"] == "match"


def test_binding_missing_usage_and_overrun(evaluate):
    run, call = evaluate
    incomplete = run(stream_completion=None)
    assert not incomplete["qualificationPassed"] and not incomplete["streamComplete"]
    assert incomplete["comparisons"]["completion"] == "unknown"
    assert run(stream_completion=call.token_limit)["tokenOverrun"]
    assert run(stream_cost=call.max_cost_units + 1)["costOverrun"]
    with pytest.raises(ManifestDenied, match="J13_COUNT_PHASE_BINDING"):
        run(local_record=replace(load_counts_for_test(), route_binding=("wrong",)))


def load_counts_for_test():
    rows, plans, policies = fixture()
    body = raw(rows)
    return load_counts(body, expected_digest=digest(body), plans=plans, policies=policies)["FIX", "fixture-1"]


def test_count_binding_roundtrip_and_structural_refusals():
    from copy import deepcopy
    from capt_runtime.manifest_prompt_counts import build_count_binding, project_count_binding
    rows, plans, policies = fixture()
    body = raw(rows)
    expected = digest(body)
    binding = build_count_binding(body, expected_digest=expected, plans=plans,
                                  policies=policies, model_key="FIX")
    projected = project_count_binding(binding, plans["FIX"])
    original = load_counts(body, expected_digest=expected, plans=plans, policies=policies)
    assert len(projected) == 99
    assert {("FIX", i): c for i, c in projected.items()} == original
    for change in (
        lambda b: b["counts"].pop(),
        lambda b: b["counts"].reverse(),
        lambda b: b["counts"][0].update(promptSha256="0" * 64),
        lambda b: b["counts"][0].update(promptTokens=-1),
        lambda b: b.update(countFileDigest="unbound"),
        lambda b: b["policy"].update(extra="unexpected"),
    ):
        mutated = deepcopy(binding)
        change(mutated)
        with pytest.raises(ManifestDenied):
            project_count_binding(mutated, plans["FIX"])
    # A well-formed numerical change cannot be detected by pure structural
    # replay alone. The issuance-time exact reconstruction must detect it.
    mutated = deepcopy(binding)
    mutated["counts"][0]["promptTokens"] += 1
    assert project_count_binding(mutated, plans["FIX"]) != projected
    assert mutated != build_count_binding(body, expected_digest=expected, plans=plans,
                                         policies=policies, model_key="FIX")


@pytest.mark.parametrize("requested,dated", [
    ("deepseek/deepseek-v4.1-flash-1214", "deepseek/deepseek-v4.1-flash-20261214"),
    ("z-ai/glm-5.3-flash", "z-ai/glm-5.3-flash-20260826"),
    ("qwen/qwen4-35b-a3b", "qwen/qwen4-35b-a3b-20261203")])
def test_study_model_aliases_required_at_manifest_issuance(requested, dated):
    from capt_runtime.manifest_provider_authority import require_study_model_names, provider_manifest_bytes
    _, plans, _ = fixture()
    base = replace(plans["FIX"], model=requested)
    for names in ((requested,), (requested, "wrong"), (dated, requested)):
        with pytest.raises(ManifestDenied, match="R0_STUDY_MODEL_NAMES"):
            provider_manifest_bytes(replace(base, accepted_model_names=names),
                                    approval_key_digest="sha256:" + "a"*64)
    plan = replace(base, accepted_model_names=(requested, dated))
    require_study_model_names(plan)
    with pytest.raises(ManifestDenied, match="R0_STUDY_NATIVE_MANIFEST_REQUIRED"):
        provider_manifest_bytes(plan, approval_key_digest="sha256:" + "a"*64)


def test_rate_margin_never_waives_reserved_cost(evaluate):
    run, call = evaluate
    total = Decimal(call.max_cost_units) / 10**10 + Decimal("0.0000000000000000001")
    result = run(record_override={"total_cost": total})
    assert result["costOverrun"] and result["stopModel"]
    assert result["heldCostUnits"] == call.max_cost_units + 1
