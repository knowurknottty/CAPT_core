import json

import pytest

from capt_runtime.manifest_execution_contract import ManifestDenied, digest
from capt_runtime.manifest_prompt_counts import load_counts
from capt_runtime.manifest_native_record_wait import (
    start_wait, begin_lookup, observe_lookup, abandon_lookup, expire,
)
from test_manifest_prompt_counts import fixture, raw


@pytest.fixture
def observe():
    rows, plans, policies = fixture()
    counts = load_counts(raw(rows), expected_digest=digest(raw(rows)), plans=plans, policies=policies)
    plan = plans["FIX"]
    record = counts["FIX", "fixture-1"]

    def run(state, *, now, override=None, status=200, body_complete=True, sequence=None):
        data = {"id":"gen-test", "model":plan.model, "provider_name":"Fixture",
                "native_tokens_prompt":10, "native_tokens_completion":20, "total_cost":0}
        data.update(override or {})
        return observe_lookup(state, sequence=state.sequence if sequence is None else sequence,
                              now=now, status=status, raw=json.dumps({"data":data}).encode(),
                              body_complete=body_complete, count_record=record, plan=plan,
                              stream_usage={"prompt":10,"completion":20}, stream_cost=0)
    return run


def test_cadence_incomplete_then_complete(observe):
    state = begin_lookup(start_wait("gen-test", ended_epoch=100), now=100)
    with pytest.raises(ManifestDenied):
        begin_lookup(state, now=105)
    state, evidence = observe(state, now=101, override={"native_tokens_completion":None})
    assert state.outcome == "pending" and not evidence["recordComplete"]
    with pytest.raises(ManifestDenied):
        begin_lookup(state, now=104)
    state = begin_lookup(state, now=105)
    state, evidence = observe(state, now=106)
    assert state.outcome == "passed" and state.sequence == 2 and state.held_tokens == 30
    with pytest.raises(ManifestDenied):
        begin_lookup(state, now=111)


def test_exact_cutoff_no_lookup_or_late_pass(observe):
    state = start_wait("gen-test", ended_epoch=100)
    with pytest.raises(ManifestDenied):
        begin_lookup(state, now=700)
    state = begin_lookup(state, now=699)
    state, result = observe(state, now=700, override={"native_tokens_prompt":12})
    assert result["qualificationPassed"] and state.outcome == "missing"
    assert state.held_tokens == 32
    assert expire(state, now=800).outcome == "missing"
    with pytest.raises(ManifestDenied):
        begin_lookup(state, now=705)


def test_failed_record_gate_preserves_mismatch_and_stop_distinction(observe):
    state = begin_lookup(start_wait("gen-test", ended_epoch=100), now=100)
    bad, result = observe(state, now=101, override={"native_tokens_prompt":508})
    assert bad.outcome == "failed" and not bad.stop_model and not result["overheadPassed"]
    wrong, result = observe(state, now=101, override={"provider_name":"Wrong"})
    assert wrong.outcome == "failed" and wrong.stop_model


def test_abandon_and_invalid_lookup(observe):
    state = begin_lookup(start_wait("gen-test", ended_epoch=100), now=100)
    with pytest.raises(ManifestDenied):
        observe(state, now=101, sequence=2)
    state = abandon_lookup(state, now=101, sequence=1)
    with pytest.raises(ManifestDenied):
        abandon_lookup(state, now=102, sequence=1)
    state = begin_lookup(state, now=105)
    state, evidence = observe(state, now=106, override={"id":"gen-other"})
    assert evidence is None and state.outcome == "pending"
    state = begin_lookup(state, now=110)
    state, evidence = observe(state, now=111, status=404)
    assert evidence is None and state.outcome == "pending"
    assert expire(state, now=700).outcome == "missing"


def test_partial_count_cannot_lower_later_liability(observe):
    state = begin_lookup(start_wait("gen-test", ended_epoch=100), now=100)
    state, _ = observe(state, now=101, override={"native_tokens_prompt":200,
                                                "native_tokens_completion":None})
    assert state.held_tokens == 220 and state.outcome == "pending"
    state = begin_lookup(state, now=105)
    state, _ = observe(state, now=106)
    assert state.held_tokens == 220 and state.outcome == "passed"


def test_partial_wrong_name_stops_post_but_not_record_reconciliation(observe):
    state = begin_lookup(start_wait("gen-test", ended_epoch=100), now=100)
    state, _ = observe(state, now=101, override={"provider_name":"Wrong",
                                                "native_tokens_completion":None})
    assert state.stop_model and state.outcome == "pending"
    state = begin_lookup(state, now=105)
    state, _ = observe(state, now=106)
    assert state.stop_model and state.outcome == "failed"


def test_bad_trusted_binding_is_not_a_missing_record():
    from dataclasses import replace
    rows, plans, policies = fixture()
    body = raw(rows)
    counts = load_counts(body, expected_digest=digest(body), plans=plans, policies=policies)
    bad = replace(counts["FIX","fixture-1"], route_binding=("wrong",))
    state = begin_lookup(start_wait("gen-test", ended_epoch=100), now=100)
    with pytest.raises(ManifestDenied, match="J13_COUNT_PHASE_BINDING"):
        observe_lookup(state, sequence=1, now=101, status=200, raw=b"{}",
                       body_complete=True, count_record=bad, plan=plans["FIX"],
                       stream_usage={}, stream_cost=None)
