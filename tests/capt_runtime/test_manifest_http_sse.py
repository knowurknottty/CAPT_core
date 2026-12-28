"""Real AF_UNIX response bytes -> replay-derived SSE; no outbound request."""
import base64
from contextlib import closing
import socket
import time

import pytest

from capt_runtime.aggregates.offline_probe import STREAM
from capt_runtime.manifest_execution_contract import Liability, ManifestDenied
from capt_runtime.offline_probe_http import OfflineHTTPResponse
from capt_runtime.replay import full_replay
from capt_runtime.services import RuntimeService
from capt_runtime.store import EventStore
from test_manifest_probe_runtime import Harness, EXEC, GOV, HUMAN, scratch_key
from test_manifest_probe_authority import COMMIT
from test_manifest_probe_stream import frame, stream, Peer


def actual(h, data, *, content_type="text/event-stream", status=200, chunked=False, generation="gen-fixture-001"):
    h.reserve(1)
    a, b = socket.socketpair()
    with b:
        head = f"HTTP/1.1 {status} Test\r\nContent-Type: {content_type}\r\nX-Generation-Id: {generation}\r\n".encode()
        if chunked:
            body = b"".join(f"{len(data[i:i+7]):x}\r\n".encode()+data[i:i+7]+b"\r\n"
                            for i in range(0,len(data),7))+b"0\r\n\r\n"
            raw=head+b"Transfer-Encoding: chunked\r\n\r\n"+body
        else:
            raw=head+f"Content-Length: {len(data)}\r\n\r\n".encode()+data
        b.sendall(raw)
    response=OfflineHTTPResponse(a,deadline=time.monotonic()+5)
    h.runtime.execute_http_error_fixture(h.key,"fixture-1",body=h.body(1),response=response,actor=EXEC,
                                         command_id="http-sse",stream=True)
    assert response.closed and a.fileno()==-1
    assert full_replay(h.store).aggregates[STREAM]==h.state()
    return h.phase()["attempts"]["fixture-1"]


@pytest.mark.parametrize("chunked,done",[(False,True),(True,True),(False,False),(True,False)])
def test_http_200_valid(chunked,done):
    with closing(EventStore(":memory:")) as store:
        h=Harness(store)
        a=actual(h,stream(h,done=done),chunked=chunked)
        assert a["state"]=="passed" and a["receipt"]["ending"]=="valid"
        assert a["receipt"]["generationId"]=="gen-fixture-001"
        assert h.liability()==Liability(100,101)


@pytest.mark.parametrize("kwargs",[
    {"generation":"gen-other"}, {"content_type":"application/json"},
    {"status":302}
])
def test_nonqualifying_response(kwargs):
    with closing(EventStore(":memory:")) as store:
        h=Harness(store)
        a=actual(h,stream(h),**kwargs)
        assert a["state"]=="indeterminate"
        assert h.liability()==Liability(3500,7686000)


@pytest.mark.parametrize("positive",[False,True])
def test_stream_error_wait(positive):
    with closing(EventStore(":memory:")) as store:
        h=Harness(store)
        identity={"id":"gen-fixture-001","model":h.plan.model,"provider":h.plan.endpoint}
        raw=(frame({**identity,"choices":[{"index":0,"delta":{"content":"observed"},"finish_reason":None}]}) if positive else b"")
        raw+=frame({**identity,"error":{"message":"rate limited","code":429}})
        a=actual(h,raw)
        assert a["state"]==("failed" if positive else "record_wait")
        assert a["http"]["wait"]["error_epoch"]==h.now
        assert a["http"]["wait"]["generation_id"]=="gen-fixture-001"
        assert h.liability()==Liability(3500,7686000)
        if positive:
            assert a["receipt"]["ending"]=="failed"
        else:
            h.now+=600
            h.runtime.reconcile_http_waits(actor=GOV,command_id="cutoff")
            assert h.phase()["attempts"]["fixture-1"]["state"]=="indeterminate"
        assert full_replay(store).aggregates[STREAM]==h.state()


def test_no_wire_before_qualified_head():
    with closing(EventStore(":memory:")) as store:
        h=Harness(store)
        h.reserve(1)
        h.runtime.start(h.key,"fixture-1",body=h.body(1),actor=EXEC,command_id="s",stream_mode="offline_http_sse_v1")
        with pytest.raises(ManifestDenied,match="HTTP_SSE_HEAD_REQUIRED"):
            h.runtime._apply("offline_probe_wire_chunk",EXEC,"wire",{
              "eventType":"OfflineProbeWireChunk","grantId":h.key,"attemptId":"fixture-1","nowEpoch":h.now,
              "sequence":1,"dataBase64":base64.b64encode(stream(h)).decode()})
        h.runtime._http_event(h.key,"fixture-1","head",actor=EXEC,command_id="h",status=200,generationId="gen-fixture-001",
                              contentType="text/event-stream",observedEpoch=h.now,framingValid=False)
        with pytest.raises(ManifestDenied,match="HTTP_SSE_HEAD_REQUIRED"):
            h.runtime._apply("offline_probe_wire_chunk",EXEC,"wire2",{
              "eventType":"OfflineProbeWireChunk","grantId":h.key,"attemptId":"fixture-1","nowEpoch":h.now,
              "sequence":1,"dataBase64":base64.b64encode(stream(h)).decode()})


def test_recover_complete_durable_http_sse(tmp_path):
    path=str(tmp_path/"ledger.db")
    store=EventStore(path)
    h=Harness(store)
    h.reserve(1)
    h.runtime.start(h.key,"fixture-1",body=h.body(1),actor=EXEC,command_id="s",stream_mode="offline_http_sse_v1")
    h.runtime._http_event(h.key,"fixture-1","head",actor=EXEC,command_id="h",status=200,generationId="gen-fixture-001",
                          contentType="text/event-stream",observedEpoch=h.now,framingValid=True)
    h.runtime._apply("offline_probe_wire_chunk",EXEC,"wire",{
        "eventType":"OfflineProbeWireChunk","grantId":h.key,"attemptId":"fixture-1","nowEpoch":h.now,
        "sequence":1,"dataBase64":base64.b64encode(stream(h)).decode()})
    store.close()
    with closing(EventStore(path)) as reopened:
        h.store=reopened
        h.runtime=RuntimeService(reopened).offline_probe_runtime(running_commit=COMMIT,clock=lambda:h.now)
        h.runtime.reconcile_startup(actor=GOV,command_id="startup")
        assert h.phase()["attempts"]["fixture-1"]["state"]=="passed"
        assert h.liability()==Liability(100,101)
        assert full_replay(reopened).aggregates[STREAM]==h.state()


def test_j15_pause_after_start_before_send():
    with closing(EventStore(":memory:")) as store:
        h=Harness(store)
        h.reserve(1)
        original=h.runtime.start
        def start(*a,**k):
            result=original(*a,**k)
            h.runtime.pause(h.key,actor=HUMAN,command_id="pause")
            return result
        h.runtime.start=start
        peer=Peer([stream(h)])
        try:
            receipt=h.runtime.execute_stream(h.key,"fixture-1",body=h.body(1),transport=peer.transport,
                                             actor=EXEC,command_id="wire")
            assert receipt["ending"]=="reissue_exhausted" and receipt["reason"]=="send_not_attempted"
            assert peer.received==[] and h.liability()==Liability(0,0)
        finally:
            peer.close()
        assert full_replay(store).aggregates[STREAM]==h.state()

@pytest.mark.parametrize("body,status",[
    (b'{"error":{"message":"rate limited","metadata":{"error_type":"rate_limit_exceeded","provider_code":"busy"}}}',429),
    (b'{"error":{"message":"rate limited","metadata":{"limit_source":"openrouter_new_account"}}}',429),
    (b'{"error":{"message":"rate limited","metadata":{"raw":"upstream busy","provider_name":"fixture"}}}',429),
    (b'{"error":{"message":"no credits"},"user_id":"fixture"}',402),
    (b'{"error":{"message":"authentication failure","metadata":null}}',401),
])
def test_v2_refusal_releases_both_holds(body,status):
    with closing(EventStore(":memory:")) as store:
        h=Harness(store)
        a=actual(h,body,status=status,content_type="application/json")
        assert a["state"]=="reissue_exhausted" and a["receipt"]["reportedTokens"]==0
        assert h.liability()==Liability(0,0)


def test_v2_recursive_contradiction_and_limit_scope():
    with closing(EventStore(":memory:")) as store:
        h=Harness(store)
        a=actual(h,b'{"error":{"message":"limit","metadata":{"raw":"{\\"usage\\":{\\"completion_tokens\\":3}}"}}}',status=429)
        assert a["state"]=="record_wait"
        assert h.liability()==Liability(3500,7686000)
    with closing(EventStore(":memory:")) as store:
        h=Harness(store)
        a=actual(h,b'{"error":{"message":"limit","metadata":{"limit_source":"openrouter_key_limit"}}}',status=403)
        assert a["state"]=="record_wait" and h.phase()["paused"]
        assert h.state()["accounts"][h.inputs["account_identity"]]["refusal"]=="balance_refusal"


def test_v2_record_zero_prompt_and_conflict():
    with closing(EventStore(":memory:")) as store:
        h=Harness(store)
        actual(h,b'{"error":{"message":"unknown"}}',status=502)
        zero=b'{"data":{"id":"gen-fixture-001","native_tokens_prompt":5,"native_tokens_completion":0,"native_tokens_reasoning":0,"total_cost":0}}'
        h.runtime.observe_http_record_fixture(h.key,"fixture-1",status=200,raw=zero,actor=GOV,command_id="zero")
        a=h.phase()["attempts"]["fixture-1"]
        assert a["receipt"]["ending"]=="reissue_exhausted"
        assert a["http"]["wait"]["native_prompt"]==5
        assert h.liability()==Liability(0,0)
        h.runtime.observe_http_record_fixture(h.key,"fixture-1",status=200,
            raw=zero.replace(b'"native_tokens_completion":0',b'"native_tokens_completion":1'),actor=GOV,command_id="contradict")
        assert h.phase()["attempts"]["fixture-1"]["receipt"]==a["receipt"]
        assert h.liability()==Liability(3500,7686000)
        assert h.phase()["overrun"]
        assert full_replay(store).aggregates[STREAM]==h.state()


def test_v2_partial_then_positive_fails_and_fences():
    with closing(EventStore(":memory:")) as store:
        h=Harness(store)
        actual(h,b'{"error":{"message":"unknown"}}',status=502)
        h.runtime.observe_http_record_fixture(h.key,"fixture-1",status=200,
            raw=b'{"data":{"id":"gen-fixture-001","native_tokens_completion":null,"total_cost":0}}',actor=GOV,command_id="partial")
        assert h.phase()["attempts"]["fixture-1"]["state"]=="record_wait"
        h.runtime.observe_http_record_fixture(h.key,"fixture-1",status=200,
            raw=b'{"data":{"id":"gen-fixture-001","native_tokens_completion":5,"native_tokens_reasoning":0,"total_cost":0.0001}}',actor=GOV,command_id="full")
        assert h.phase()["attempts"]["fixture-1"]["receipt"]["ending"]=="failed"
        assert h.phase()["overrun"]
        assert h.liability()==Liability(3500,7686000)
        assert full_replay(store).aggregates[STREAM]==h.state()


def test_v2_record_rounding():
    from capt_runtime.provider_http_evidence import parse_record
    r=parse_record(200,b'{"data":{"id":"gen-fixture-001","total_cost":0.00075000000000000002}}',
                   "gen-fixture-001",policy_v2=True)
    assert r.cost_units==7500000
    r=parse_record(200,b'{"data":{"id":"gen-fixture-001","total_cost":1e-30,"native_tokens_completion":0,"native_tokens_reasoning":0}}',
                   "gen-fixture-001",policy_v2=True)
    assert r.cost_units==1 and not r.zero_proven
