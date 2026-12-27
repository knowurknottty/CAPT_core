"""C15 second correction: actual RuntimeService/EventStore, offline peers only."""
import pytest
from capt_runtime.manifest_execution_contract import Liability, ManifestDenied
from capt_runtime.manifest_probe_runtime import SyntheticResult, STREAM
from capt_runtime.replay import full_replay
from capt_runtime.store import EventStore
from test_manifest_probe_runtime import Harness, EXEC, HUMAN, GOV, add_phase, scratch_key
from test_manifest_probe_stream import frame, stream, run

@pytest.mark.parametrize("case", ["reasoning", "missing_usage", "wrong_route", "overhead", "cutoff"])
def test_complete_ending_is_distinct_from_route_pass(case):
    with_store = EventStore(":memory:")
    try:
        h = Harness(with_store)
        h.reserve(1)
        identity = {"id":"c15-gen", "model": h.plan.model, "provider": h.plan.endpoint}
        if case == "wrong_route":
            identity["provider"] = "wrong"
        completion = 999 if case == "cutoff" else 1000
        prompt = 2600 if case == "overhead" else 2000
        raw = frame({**identity, "choices":[{"delta":{"reasoning":"thinking"},"finish_reason":None}]})
        raw += frame({**identity,"choices":[{"delta":{},"finish_reason":"length"}]})
        if case != "missing_usage":
            raw += frame({**identity,"choices":[],"usage":{"prompt_tokens":prompt,"completion_tokens":completion,
                "total_tokens":prompt+completion,"cost":0.00000001,
                "completion_tokens_details":{"reasoning_tokens":completion}}})
        raw += b"data: [DONE]\n\n"
        r = run(h,[raw])
        assert r["ending"] == ("failed" if case == "cutoff" else "valid")
        assert r["probePassed"] is (case == "reasoning")
        assert r["generationId"] == "c15-gen" and r["finishReason"] == "length"
        assert r["reasoningTokens"] == (None if case == "missing_usage" else completion)
        assert r["outputTokens"] == (None if case == "missing_usage" else 0)
        assert h.phase()["dispositions"]["fixture-1"] == r["ending"]
        assert h.phase()["paused"] is (case != "reasoning")
        assert full_replay(with_store).aggregates[STREAM] == h.state()
    finally:
        with_store.close()

@pytest.mark.parametrize("proof,expected", [(True,"reissue_exhausted"),(False,"indeterminate")])
def test_error_zero_proof_not_default(proof,expected):
    store=EventStore(":memory:")
    try:
        h=Harness(store);h.reserve(1)
        error={"error":{"code":429}}
        if proof:
            error.update(id="unique-zero",model=h.plan.model,provider=h.plan.endpoint,
                         usage={"prompt_tokens":0,"completion_tokens":0,"total_tokens":0,"cost":0})
        r=run(h,[frame(error)])
        assert r["ending"] == expected and not r["probePassed"]
        assert h.liability() == (Liability(0,0) if proof else Liability(3500,7686000))
        assert len(h.phase()["dispositions"]) == 99
        assert full_replay(store).aggregates[STREAM] == h.state()
    finally:
        store.close()

@pytest.mark.parametrize("outcome",["connection_lost","terminal_error"])
def test_deadline_precedes_event_recorded_later(outcome):
    store=EventStore(":memory:")
    try:
        h=Harness(store);h.reserve(1)
        r=h.run(1,outcome=outcome,tokens=None,cost=None,duration=81)
        assert (r["ending"],r["reason"]) == ("failed","deadline")
    finally:
        store.close()

def test_ordinary_failed_burst_does_not_stop_unsent_calls():
    store=EventStore(":memory:")
    try:
        h=Harness(store);h.probes()
        h.reserve(4)
        r=h.run(4,outcome="terminal_error",tokens=None,cost=None)
        assert r["ending"] == "indeterminate" and not h.phase()["paused"]
        for n in range(5,100):
            h.reserve(n)
            assert h.run(n)["ending"]=="valid"
        assert len(h.phase()["dispositions"])==99
        assert sum(h.count.values())==99 and max(h.count.values())==1
        assert full_replay(store).aggregates[STREAM]==h.state()
    finally:
        store.close()

def test_pause_finishes_unreserved_calls_not_open_attempt():
    store=EventStore(":memory:")
    try:
        h=Harness(store);h.probes();h.reserve(4)
        h.runtime.start(h.key,"fixture-4",body=h.body(4),actor=EXEC,command_id="manual-start")
        h.runtime.pause(h.key,actor=HUMAN,command_id="pause-c15")
        dispositions=h.phase()["dispositions"]
        assert len(dispositions)==98 and "fixture-4" not in dispositions
        assert all(dispositions[f"fixture-{n}"]=="not_sent_phase_ended" for n in range(5,100))
        h.runtime.recover_abandoned(h.key,"fixture-4",actor=GOV,command_id="recover-c15")
        assert h.phase()["dispositions"]["fixture-4"]=="indeterminate"
        assert len(h.phase()["dispositions"])==99
    finally:
        store.close()

def test_post_start_pause_fences_callback(monkeypatch):
    store=EventStore(":memory:")
    try:
        h=Harness(store);h.reserve(1)
        start=h.runtime.start
        def start_then_pause(*args,**kwargs):
            start(*args,**kwargs)
            h.runtime.pause(h.key,actor=HUMAN,command_id="pause-after-start")
        monkeypatch.setattr(h.runtime,"start",start_then_pause)
        r=h.run(1)
        assert r["reason"]=="dispatch_fenced" and h.count=={}
        assert h.phase()["dispositions"]["fixture-2"]=="not_sent_phase_ended"
    finally:
        store.close()

def test_account_overrun_fences_another_grant():
    store=EventStore(":memory:")
    try:
        h=Harness(store,token_limit=4_000_000,cost_limit=8_000_000_000)
        other=add_phase(h,namespace="-two")
        h.reserve(1);h.run(1,tokens=4000,cost=8000000)
        with pytest.raises(ManifestDenied,match="R0_ACCOUNT_FENCED"):
            h.runtime.reserve(other,"other-1",actor=EXEC,command_id="fence-other")
    finally:
        store.close()

@pytest.mark.parametrize("repeat",["stop","length"])
def test_usage_chunk_repeated_finish_reason(repeat):
    store=EventStore(":memory:")
    try:
        h=Harness(store);h.reserve(1)
        identity={"id":"usage-finish","model":h.plan.model,"provider":h.plan.endpoint}
        raw=frame({**identity,"choices":[{"delta":{"content":"text"},"finish_reason":"stop"}]})
        raw+=frame({**identity,"choices":[{"delta":{"content":""},"finish_reason":repeat}],
                   "usage":{"prompt_tokens":70,"completion_tokens":30,"total_tokens":100,"cost":0.00000001}})
        raw+=b"data: [DONE]\n\n"
        r=run(h,[raw])
        assert r["ending"]==("valid" if repeat=="stop" else "indeterminate")
        assert r["probePassed"] is (repeat=="stop")
    finally:
        store.close()
