"""Scratch HTTP fixture and ledger replay, no provider or live credentials."""
import json
from contextlib import closing
import socket
import time

import pytest

from capt_runtime.manifest_execution_contract import Liability, ManifestDenied
from capt_runtime.errors import AuthorityViolation
from capt_runtime.offline_probe_http import OfflineHTTPResponse
from capt_runtime.replay import full_replay
from capt_runtime.services import RuntimeService
from capt_runtime.store import EventStore
from capt_runtime.aggregates.offline_probe import STREAM
from test_manifest_probe_runtime import Harness, GOV, EXEC, HUMAN, scratch_key
from test_manifest_probe_authority import COMMIT, EXPIRES


def fixture(h, status=500, body=b'{"error":{"message":"unknown"}}', generation="gen-fixture"):
    h.reserve(1)
    a, b = socket.socketpair()
    with b:
        b.sendall(f"HTTP/1.1 {status} Error\r\nX-Generation-Id: {generation}\r\nContent-Length: {len(body)}\r\n\r\n".encode()+body)
    response = OfflineHTTPResponse(a, deadline=time.monotonic()+5)
    h.runtime.execute_http_error_fixture(h.key, "fixture-1", body=h.body(1), response=response,
                                         actor=EXEC, command_id="fixture-http")
    assert response.closed and a.fileno() == -1
    return attempt(h)


def attempt(h):
    return h.phase()["attempts"]["fixture-1"]


def record(h, *, cost=0, completion=0, reasoning=0, prompt=5, generation="gen-fixture", actor=GOV, command="record"):
    raw=json.dumps({"data":{"id":generation,"native_tokens_prompt":prompt,
                 "native_tokens_completion":completion,"native_tokens_reasoning":reasoning,
                 "total_cost":cost}}).encode()
    return h.runtime.observe_http_record_fixture(h.key,"fixture-1",status=200,raw=raw,actor=actor,command_id=command)


def replay(h):
    assert full_replay(h.store).aggregates[STREAM] == h.state()


@pytest.mark.parametrize("delta,ending",[(599,"reissue_exhausted"),(600,"indeterminate"),(601,"indeterminate")])
def test_cutoff_and_cost(delta, ending):
    with closing(EventStore(":memory:")) as store:
        h=Harness(store)
        a=fixture(h)
        assert a["state"]=="record_wait" and a["receipt"] is None
        assert h.liability()==Liability(3500,7686000)
        assert h.phase()["paused"]
        h.now+=delta
        record(h)
        assert attempt(h)["state"]==ending
        assert h.liability()==Liability(3500,0)
        replay(h)


def test_late_cost_only_and_conflict(tmp_path):
    path=str(tmp_path/"ledger.db")
    store=EventStore(path)
    h=Harness(store)
    fixture(h)
    h.now+=600
    h.runtime.reconcile_http_waits(actor=GOV,command_id="timeout")
    receipt=attempt(h)["receipt"]
    assert receipt["ending"]=="indeterminate"
    assert h.liability()==Liability(3500,7686000)
    store.close()
    h.store=EventStore(path)
    try:
        h.runtime=RuntimeService(h.store).offline_probe_runtime(running_commit=COMMIT,clock=lambda:h.now)
        record(h,cost=0.000001,completion=1)
        assert h.liability().cost_units < 7686000
        assert attempt(h)["receipt"]==receipt
        record(h,cost=0,command="conflict")
        assert h.liability()==Liability(3500,7686000)
        assert h.phase()["overrun"]
        assert attempt(h)["receipt"]==receipt
        replay(h)
    finally:
        h.store.close()


def test_pre_stream_zero_and_wrong_actor():
    with closing(EventStore(":memory:")) as store:
        h=Harness(store)
        a=fixture(h,401)
        assert a["state"]=="reissue_exhausted"
        assert h.liability()==Liability(3500,0)
        assert h.state()["accounts"][h.inputs["account_identity"]]["refusal"]=="key_refusal"
        with pytest.raises(AuthorityViolation,match="may not perform"):
            record(h,actor=EXEC)
        with pytest.raises(ManifestDenied,match="HTTP_RECORD_ID"):
            record(h,generation="gen-other")
        replay(h)


def test_recover_head_only_and_grant_expiry():
    with closing(EventStore(":memory:")) as store:
        h=Harness(store)
        h.now=EXPIRES-10
        h.reserve(1)
        h.runtime.start(h.key,"fixture-1",body=h.body(1),actor=EXEC,command_id="start",stream_mode="offline_http_error_v1")
        h.runtime._http_event(h.key,"fixture-1","head",actor=EXEC,command_id="head",status=503,
                              generationId="gen-fixture",contentType=None,observedEpoch=h.now)
        h.now=EXPIRES+1
        h.runtime.reconcile_startup(actor=GOV,command_id="restart")
        assert attempt(h)["state"]=="record_wait"
        assert attempt(h)["http"]["wait"]["cutoff_epoch"]==EXPIRES-10+600
        record(h)
        assert attempt(h)["state"]=="reissue_exhausted"
        replay(h)


def test_legacy_settle_denied_and_unqualified_head():
    with closing(EventStore(":memory:")) as store:
        h=Harness(store)
        h.reserve(1)
        h.runtime.start(h.key,"fixture-1",body=h.body(1),actor=EXEC,command_id="start",stream_mode="offline_http_error_v1")
        with pytest.raises(ManifestDenied,match="HTTP_LEGACY_SETTLEMENT"):
            h.runtime._settle(h.key,"fixture-1",outcome="passed",tokens=1,cost=1,evidence="sha256:"+"a"*64,
                              reason="complete",actor=EXEC,command_id="forge")
        h.runtime._http_event(h.key,"fixture-1","head",actor=EXEC,command_id="head",status=200,
                              generationId="gen-fixture",contentType=None,observedEpoch=h.now)
        h.runtime.reconcile_startup(actor=GOV,command_id="restart")
        assert attempt(h)["state"]=="indeterminate"
        assert attempt(h)["receipt"]["generationId"]=="gen-fixture"
        assert h.liability()==Liability(3500,7686000)
        replay(h)


def test_wait_restart_before_cutoff_and_no_head_recovery():
    with closing(EventStore(":memory:")) as store:
        h=Harness(store)
        fixture(h)
        h.now+=599
        assert h.runtime.reconcile_startup(actor=GOV,command_id="restart")==()
        assert attempt(h)["state"]=="record_wait"
        with pytest.raises(ManifestDenied, match="HTTP_WAIT_NOT_DUE"):
            h.runtime._http_event(h.key,"fixture-1","expire",actor=GOV,command_id="early")
        h.now+=1
        h.runtime.reconcile_startup(actor=GOV,command_id="restart2")
        assert attempt(h)["state"]=="indeterminate"
        assert h.liability()==Liability(3500,7686000)
        replay(h)


def test_headless_recovery():
    with closing(EventStore(":memory:")) as store:
        h=Harness(store)
        h.reserve(1)
        h.runtime.start(h.key,"fixture-1",body=h.body(1),actor=EXEC,command_id="start",stream_mode="offline_http_error_v1")
        h.runtime.reconcile_startup(actor=GOV,command_id="restart")
        assert attempt(h)["state"]=="indeterminate"
        assert h.liability()==Liability(3500,7686000)
        replay(h)


def test_physical_wait_not_open_and_generation_duplicate():
    with closing(EventStore(":memory:")) as store:
        h=Harness(store,max_open=1)
        h.probes()
        for n in (4,5):
            h.reserve(n)
            h.runtime.start(h.key,f"fixture-{n}",body=h.body(n),actor=EXEC,command_id=f"start-{n}",stream_mode="offline_http_error_v1")
            args=dict(actor=EXEC,command_id=f"http-head-{n}",status=500,
                      generationId="gen-dupe",contentType=None,observedEpoch=h.now)
            if n==5:
                with pytest.raises(ManifestDenied,match="HTTP_GENERATION_DUPLICATE"):
                    h.runtime._http_event(h.key,f"fixture-{n}","head",**args)
            else:
                h.runtime._http_event(h.key,f"fixture-{n}","head",**args)
                h.runtime._http_event(h.key,f"fixture-{n}","error",actor=EXEC,command_id="error4",
                                      dataBase64="",bodyComplete=False)
                assert h.phase()["attempts"]["fixture-4"]["state"]=="record_wait"
        assert not h.phase()["paused"]
        replay(h)


def test_truncated_body_is_not_zero():
    with closing(EventStore(":memory:")) as store:
        h=Harness(store)
        h.reserve(1)
        a,b=socket.socketpair()
        with b:
            b.sendall(b'HTTP/1.1 429 Error\r\nContent-Length: 1000\r\nX-Generation-Id: gen-fixture\r\n\r\n{"error":{"message":"rate limited"}}')
        response=OfflineHTTPResponse(a,deadline=time.monotonic()+5)
        h.runtime.execute_http_error_fixture(h.key,"fixture-1",body=h.body(1),response=response,
                                              actor=EXEC,command_id="truncated")
        assert response.closed
        assert attempt(h)["state"]=="record_wait"
        assert h.liability()==Liability(3500,7686000)
        replay(h)


def test_partial_record_zero_cost_does_not_release_wait_hold():
    with closing(EventStore(":memory:")) as store:
        h=Harness(store)
        fixture(h)
        raw=b'{"data":{"id":"gen-fixture","total_cost":0}}'
        h.now+=599
        h.runtime.observe_http_record_fixture(h.key,"fixture-1",status=200,raw=raw,actor=GOV,command_id="partial")
        assert attempt(h)["state"]=="record_wait"
        assert h.liability()==Liability(3500,7686000)
        h.now+=1
        h.runtime.reconcile_http_waits(actor=GOV,command_id="timeout")
        assert h.liability()==Liability(3500,7686000)
        assert attempt(h)["receipt"]["ending"]=="indeterminate"
        h.runtime.observe_http_record_fixture(h.key,"fixture-1",status=200,raw=raw,actor=GOV,command_id="late")
        assert h.liability()==Liability(3500,0)
        assert attempt(h)["receipt"]["reportedCostUnits"] is None
        replay(h)


def test_record_positive_before_cutoff_and_overrun():
    with closing(EventStore(":memory:")) as store:
        h=Harness(store)
        fixture(h)
        h.now+=599
        record(h,cost=1,completion=10)
        assert attempt(h)["state"]=="failed"
        assert h.liability().cost_units > 7686000
        assert h.phase()["overrun"]
        replay(h)


def test_error_append_failure_preserves_durable_head_and_fences(monkeypatch):
    with closing(EventStore(":memory:")) as store:
        h=Harness(store)
        h.reserve(1)
        a,b=socket.socketpair()
        with b:
            b.sendall(b'HTTP/1.1 503 Error\r\nX-Generation-Id: gen-fixture\r\nContent-Length: 0\r\n\r\n')
        response=OfflineHTTPResponse(a,deadline=time.monotonic()+5)
        original=h.runtime._apply
        def fail(action,actor,command_id,event):
            if event.get("observation")=="error":
                raise OSError("synthetic append failure")
            return original(action,actor,command_id,event)
        monkeypatch.setattr(h.runtime,"_apply",fail)
        with pytest.raises(OSError,match="synthetic append failure"):
            h.runtime.execute_http_error_fixture(h.key,"fixture-1",body=h.body(1),response=response,
                                                  actor=EXEC,command_id="fault")
        assert response.closed and h.runtime._storage_fenced.is_set()
        assert attempt(h)["state"]=="started"
        assert attempt(h)["http"]["head"]["generation_id"]=="gen-fixture"
        assert h.liability()==Liability(3500,7686000)
        h.runtime=RuntimeService(store).offline_probe_runtime(running_commit=COMMIT,clock=lambda:h.now)
        h.runtime.reconcile_startup(actor=GOV,command_id="restart")
        assert attempt(h)["state"]=="record_wait"
        assert h.liability()==Liability(3500,7686000)
        replay(h)
