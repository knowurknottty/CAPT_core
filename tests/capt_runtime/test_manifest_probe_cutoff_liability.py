"""A cut-off answer never releases its hold on a report that proves nothing (attack finding F1 on R61)."""
import pytest

from capt_runtime.manifest_execution_contract import Liability
from capt_runtime.manifest_probe_runtime import STREAM
from capt_runtime.replay import full_replay
from capt_runtime.store import EventStore
from test_manifest_probe_runtime import Harness
from test_manifest_probe_stream import frame, run, scratch_key  # noqa: F401

HOLD = Liability(3500, 7686000)


def answer(h, finish, usage, *, provider=None, content="x", reasoning=None):
    ident = {"id": "gen-fixture-001", "model": h.plan.model, "provider": provider or h.plan.endpoint}
    delta = {k: v for k, v in (("content", content), ("reasoning", reasoning)) if v}
    prompt, completion, cost, thought = usage
    report = {"prompt_tokens": prompt, "completion_tokens": completion,
              "total_tokens": prompt + completion, "cost": cost}
    if thought is not None:
        report["completion_tokens_details"] = {"reasoning_tokens": thought}
    raw = b""
    if delta:
        raw += frame({**ident, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]})
    raw += frame({**ident, "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]})
    return raw + frame({**ident, "choices": [], "usage": report}) + b"data: [DONE]\r\n\r\n"


def settle(finish, usage, **kw):
    store = EventStore(":memory:")
    try:
        h = Harness(store)
        h.reserve(1)
        receipt = run(h, [answer(h, finish, usage, **kw)])
        assert full_replay(store).aggregates[STREAM] == h.state()
        return receipt, h.liability()
    finally:
        store.close()


@pytest.mark.parametrize("finish,reason", [("length", "cutoff_below_limit"), ("content_filter", "provider_cutoff")])
@pytest.mark.parametrize("usage,kw", [
    ((0, 0, 0, None), {}),
    ((0, 0, 0, None), {"content": None, "reasoning": "thinking"}),
    ((0, 30, 1.001e-8, None), {}),
    ((70, 0, 1.001e-8, None), {}),
    ((70, 30, 1.001e-8, 30), {}),
])
def test_untrustworthy_report_keeps_the_full_hold(finish, reason, usage, kw):
    receipt, liability = settle(finish, usage, **kw)
    assert (receipt["ending"], receipt["reason"]) == ("failed", reason)
    assert liability == HOLD


@pytest.mark.parametrize("finish", ["length", "content_filter"])
def test_no_output_at_all_and_zero_report_keeps_the_full_hold(finish):
    receipt, liability = settle(finish, (0, 0, 0, None), content=None)
    assert receipt["ending"] == "failed" and liability == HOLD


@pytest.mark.parametrize("finish", ["length", "content_filter"])
def test_zero_cost_keeps_the_cost_hold(finish):
    _, liability = settle(finish, (70, 30, 0, None))
    assert liability == Liability(100, HOLD.cost_units)


def test_wrong_route_with_zero_report_keeps_the_full_hold():
    receipt, liability = settle("stop", (0, 0, 0, None), provider="other/route")
    assert receipt["reason"] == "route_mismatch" and liability == HOLD


@pytest.mark.parametrize("finish", ["length", "content_filter"])
def test_honest_report_still_settles(finish):
    _, liability = settle(finish, (70, 30, 1.001e-8, None))
    assert liability == Liability(100, 101)
