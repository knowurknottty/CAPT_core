"""Actual anonymous-pipe delivery; strict replay-derived SSE evidence."""
from __future__ import annotations
import base64
import json
import os
import threading
import time

import pytest

from capt_runtime import offline_probe_sse as sse
from capt_runtime.manifest_execution_contract import Liability, ManifestDenied
from capt_runtime.manifest_probe_runtime import STREAM
from capt_runtime.offline_probe_pipe import OfflinePipe
from capt_runtime.replay import full_replay
from capt_runtime.store import EventStore
from test_manifest_probe_runtime import Harness, EXEC, GOV


@pytest.fixture(autouse=True)
def scratch_key(monkeypatch):
    monkeypatch.setenv("CAPT_STATE_KEY_B64",base64.b64encode(os.urandom(32)).decode())


def frame(obj):
    return b"data: " + json.dumps(obj,ensure_ascii=False,separators=(",",":")).encode() + b"\r\n\r\n"


def stream(h, *, provider=None, usage=True, done=True, cost=0.00000001001):
    identity={"id":"gen-fixture-001","model":h.plan.model,"provider":provider or h.plan.endpoint}
    raw=b": processing\r\n\r\n"+frame({**identity,"choices":[{"index":0,"delta":{"content":"héllo"},"finish_reason":None}]})
    raw+=frame({**identity,"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]})
    if usage:
        raw+=frame({**identity,"choices":[],"usage":{"prompt_tokens":70,"completion_tokens":30,"total_tokens":100,"cost":cost}})
    if done:
        raw+=b"data: [DONE]\r\n\r\n"
    return raw


class Peer:
    def __init__(self, chunks, *, stall=0, read_request=True):
        request_read, request_write=os.pipe()
        response_read, response_write=os.pipe()
        self.transport=OfflinePipe(request_write,response_read)
        self.received=[]
        self.error=None
        self.done=threading.Event()
        def read_exact(fd,n):
            data=bytearray()
            while len(data)<n:
                got=os.read(fd,n-len(data))
                if not got:
                    raise EOFError()
                data.extend(got)
            return bytes(data)
        def worker():
            try:
                if read_request:
                    size=int.from_bytes(read_exact(request_read,8),"big")
                    self.received.append(read_exact(request_read,size))
                    assert os.read(request_read,1)==b""
                for chunk in chunks:
                    view=memoryview(chunk)
                    while view:
                        view=view[os.write(response_write,view):]
                if stall:
                    self.done.wait(stall)
            except (BrokenPipeError,EOFError):
                pass
            except BaseException as e:
                self.error=e
            finally:
                os.close(request_read)
                os.close(response_write)
        self.thread=threading.Thread(target=worker,daemon=True)
        self.thread.start()
    def close(self):
        self.done.set()
        self.transport.close()
        self.thread.join(3)
        assert not self.thread.is_alive()
        assert self.error is None


def run(h, chunks, *, stall=0, timeout=None, command="wire"):
    peer=Peer(chunks,stall=stall)
    try:
        receipt=h.runtime.execute_stream(h.key,"fixture-1",body=h.body(1),transport=peer.transport,
                                         actor=EXEC,command_id=command,local_timeout=timeout)
        assert peer.received==[h.body(1)]
        return receipt
    finally:
        peer.close()


@pytest.mark.parametrize("split",[1,7,65536])
def test_parser_fragmentation(split):
    store=EventStore(":memory:")
    try:
        h=Harness(store)
        raw=stream(h)
        w=sse.initial()
        for i in range(0,len(raw),split):
            w=sse.ingest(w,raw[i:i+split],w["sequence"]+1)
        assert w["terminal"]=="done" and w["generationId"]=="gen-fixture-001"
        assert w["contentBytes"]==len("héllo".encode())
        assert w["usage"]=={"prompt":70,"completion":30,"total":100,"cost":101}
    finally:
        store.close()


def test_pipe_success_replay_and_no_retry(tmp_path):
    db=str(tmp_path/"ledger.db")
    store=EventStore(db)
    h=Harness(store)
    h.reserve(1)
    raw=stream(h)
    receipt=run(h,[raw[:49],raw[49:]])
    assert receipt["outcome"]=="passed" and receipt["reportedTokens"]==100
    assert receipt["reportedCostUnits"]==101 and h.liability()==Liability(100,101)
    snap=h.state()
    chunks=[e["payload"] for e in store.read_stream(STREAM) if e["eventType"]=="OfflineProbeWireChunk"]
    assert b"".join(sse.decode(e["dataBase64"]) for e in chunks)==raw
    store.close()
    store=EventStore(db)
    try:
        assert full_replay(store).aggregates[STREAM]==snap==store.require_state(STREAM)
        rt=h.svc.__class__(store).offline_probe_runtime(running_commit=h.runtime.running_commit,clock=lambda:h.now)
        peer=Peer([raw])
        try:
            with pytest.raises(ManifestDenied,match="R0_ALREADY_STARTED"):
                rt.execute_stream(h.key,"fixture-1",body=h.body(1),transport=peer.transport,
                                  actor=EXEC,command_id="replay")
            assert peer.received==[]
        finally:
            peer.close()
    finally:
        store.close()


@pytest.mark.parametrize("case,expected,reason",[
    ("eof","indeterminate","connection_lost"),
    ("error","indeterminate","terminal_error"),
    ("missing_usage","failed","unknown_usage"),
    ("wrong_route","failed","route_mismatch"),
    ("malformed","indeterminate","wire_malformed"),
])
def test_failure_modes(case,expected,reason):
    store=EventStore(":memory:")
    try:
        h=Harness(store);h.reserve(1)
        if case=="eof":
            raw=stream(h,done=False,usage=False)
        elif case=="error":
            raw=frame({"error":{"message":"private fixture error"},"choices":[{"finish_reason":"error","delta":{}}]})
        elif case=="missing_usage":
            raw=stream(h,usage=False)
        elif case=="wrong_route":
            raw=stream(h,provider="some-provider")
        else:
            raw=b'data: {"choices":[], "choices":[]}\n\n'
        receipt=run(h,[raw])
        assert (receipt["outcome"],receipt["reason"])==(expected,reason)
        if case!="wrong_route":
            assert h.liability()==Liability(3500,7686000)
        assert full_replay(store).aggregates[STREAM]==h.state()
    finally:
        store.close()


def test_real_monotonic_deadline_stalled_reader():
    store=EventStore(":memory:")
    try:
        h=Harness(store);h.reserve(1)
        before=time.monotonic()
        receipt=run(h,[frame({"choices":[{"delta":{"content":"partial"},"finish_reason":None}]})],
                    stall=3,timeout=0.25)
        assert time.monotonic()-before<1.5
        assert receipt["reason"]=="deadline" and h.liability()==Liability(3500,7686000)
        assert h.phase()["attempts"]["fixture-1"]["wire"]["contentBytes"]==7
    finally:
        store.close()


def test_overrun_retained_even_without_done():
    store=EventStore(":memory:")
    try:
        h=Harness(store);h.reserve(1)
        receipt=run(h,[stream(h,done=False,cost=0.01)])
        assert receipt["reason"]=="price_overrun" and receipt["ending"]=="valid"
        assert h.liability()==Liability(100,100000000)
        assert h.phase()["overrun"]
    finally:
        store.close()


def test_reconstruct_terminal_after_worker_death_before_receipt():
    store=EventStore(":memory:")
    try:
        h=Harness(store);h.reserve(1)
        h.runtime.start(h.key,"fixture-1",body=h.body(1),actor=EXEC,command_id="start-wire",
                        stream_mode="offline_pipe_sse")
        raw=stream(h)
        h.runtime._apply("offline_probe_wire_chunk",EXEC,"chunk-wire",{
            "eventType":"OfflineProbeWireChunk","grantId":h.key,"attemptId":"fixture-1",
            "nowEpoch":h.now,"sequence":1,"dataBase64":sse.encode(raw)})
        assert h.phase()["attempts"]["fixture-1"]["receipt"] is None
        r=h.runtime.recover_abandoned(h.key,"fixture-1",actor=GOV,command_id="recover")
        assert r["outcome"]=="passed" and r["recovered"] is True
        assert h.liability()==Liability(100,101)
        assert full_replay(store).aggregates[STREAM]==h.state()
    finally:
        store.close()


def test_blocked_writer_deadline_and_one_shot():
    from capt_runtime.offline_probe_pipe import PipeDeadline
    req_r, req_w=os.pipe()
    resp_r, resp_w=os.pipe()
    p=OfflinePipe(req_w,resp_r)
    try:
        start=time.monotonic()
        with pytest.raises(PipeDeadline):
            p.send(b"x"*(2*1024*1024),start+0.15)
        assert time.monotonic()-start<1
        with pytest.raises(ManifestDenied,match="WIRE_PIPE_REUSE"):
            p.send(b"again",time.monotonic()+1)
    finally:
        p.close()
        os.close(req_r)
        os.close(resp_w)


def test_conflicting_usage_preserves_maximum_observation():
    store=EventStore(":memory:")
    try:
        h=Harness(store);h.reserve(1)
        raw=stream(h,done=False)+frame({"choices":[],"usage":{"prompt_tokens":100,"completion_tokens":100,
                                                               "total_tokens":200,"cost":0.01}})
        receipt=run(h,[raw])
        assert receipt["outcome"]=="indeterminate"
        assert h.liability()==Liability(3500,100000000)
    finally:
        store.close()


@pytest.mark.parametrize("raw",[
    b'data: {"choices":[], "usage":{"prompt_tokens":10000,"completion_tokens":10000,"total_tokens":1,"cost":0}}\n\n',
    b'data: {"choices":[], "usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2,"cost":1e99999999}}\n\n',
])
def test_malformed_usage_is_bounded(raw):
    w=sse.ingest(sse.initial(),raw,1)
    assert w["terminal"] in {None,"malformed"}
    if b"10000" in raw:
        assert w["observedTokens"]==20000
        assert w["terminal"]=="malformed"


def test_raw_chunk_invalid_sequence_rejected_no_write():
    store=EventStore(":memory:")
    try:
        h=Harness(store);h.reserve(1)
        h.runtime.start(h.key,"fixture-1",body=h.body(1),actor=EXEC,command_id="wire-start",stream_mode="offline_pipe_sse")
        head=store.head_sequence()
        with pytest.raises(ManifestDenied,match="WIRE_BOUND"):
            h.runtime._apply("offline_probe_wire_chunk",EXEC,"bad-sequence",{
                "eventType":"OfflineProbeWireChunk","grantId":h.key,"attemptId":"fixture-1",
                "nowEpoch":h.now,"sequence":2,"dataBase64":sse.encode(b"data: [DONE]\n\n")})
        assert store.head_sequence()==head
    finally:
        store.close()


def test_reused_generation_id_cannot_pass_twice():
    store=EventStore(":memory:")
    try:
        h=Harness(store);h.reserve(1)
        raw=stream(h)
        assert run(h,[raw])["outcome"]=="passed"
        h.reserve(2)
        peer=Peer([raw])
        try:
            receipt=h.runtime.execute_stream(h.key,"fixture-2",body=h.body(2),transport=peer.transport,
                                             actor=EXEC,command_id="wire-2")
            assert peer.received==[h.body(2)]
        finally:
            peer.close()
        assert receipt["outcome"]=="indeterminate"
        assert h.liability()==Liability(3600,7686101)
    finally:
        store.close()


def test_unrepresentable_charge_fences_account():
    store=EventStore(":memory:")
    try:
        h=Harness(store);h.reserve(1)
        raw=stream(h,cost=1000000000000)
        r=run(h,[raw])
        assert r["outcome"]!="passed"
        assert h.phase()["overrun"] and h.phase()["attempts"]["fixture-1"]["wire"]["unboundedUsage"]
    finally:
        store.close()
