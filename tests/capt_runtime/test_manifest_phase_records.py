"""Real anonymous-pipe record witnesses, never authenticated provider claims."""
import json
from contextlib import closing
import pytest
from capt_runtime.aggregates.manifest_phase import stream_id,project,record_request
from capt_runtime.manifest_execution_contract import ManifestDenied
from capt_runtime.replay import full_replay
from capt_runtime.store import EventStore
from test_manifest_phase_runtime import provision,issue,attach,ACTOR,GOV
from test_manifest_phase_wire import frame
from test_manifest_probe_stream import Peer

def start(store):
    svc,clock,i,g,opts=provision(store)
    issue(svc,i,g,opts);rt=attach(svc,g,opts);gid=g["grantId"];sid=stream_id(gid)
    rt.reserve(gid,"c1",actor=ACTOR,command_id="reserve")
    m=project(store.require_state(sid))
    p=Peer([frame({"id":"gen-record-fixture","model":m.model,"provider":m.endpoint,
        "choices":[],"error":{"code":502,"message":"synthetic provider error"}})])
    try:rt.execute_offline_fixture(gid,"c1",transport=p.transport,actor=ACTOR,command_id="wire")
    finally:p.close()
    s=store.require_state(sid)
    assert s["attempts"]["c1"]["state"]=="started"
    assert s["liability"]=={"tokens":10,"cost_units":100}
    return rt,clock,gid,sid

def response(**fields):
    return b"200"+json.dumps({"data":{"id":"gen-record-fixture","native_tokens_prompt":0,
        "native_tokens_completion":0,"native_tokens_reasoning":0,"total_cost":0}|fields}).encode()

def lookup(rt,store,gid,sid,raw,cmd):
    p=Peer([raw])
    try:
        rt.lookup_record_offline_fixture(gid,"c1",transport=p.transport,actor=ACTOR,command_id=cmd)
        assert p.received==[record_request(store.require_state(sid),"c1")]
    finally:p.close()

@pytest.mark.parametrize("fields,state,cost",[
    ({},"refused_zero_proven",0),
    ({"native_tokens_reasoning":1},"failed",100),
    ({"total_cost":1e-30},"failed",100),
    ({"total_cost":0.000001},"failed",10000),
    ({"native_tokens_reasoning":None},"started",100),
    ({"native_tokens_prompt":1},"refused_zero_proven",0),
    ({"native_tokens_prompt":70},"refused_zero_proven",0),
    ({"native_tokens_prompt":None},"refused_zero_proven",0),
    ({"id":"gen-other"},"started",100),
])
def test_record_evidence(fields,state,cost):
    with closing(EventStore(":memory:")) as store:
        rt,clock,gid,sid=start(store)
        lookup(rt,store,gid,sid,response(**fields),"lookup")
        s=store.require_state(sid)
        assert s["attempts"]["c1"]["state"]==state
        assert s["liability"]=={"tokens":0 if state=="refused_zero_proven" else 10,"cost_units":cost}
        assert full_replay(store).aggregates[sid]==s

def test_wait_cadence_and_timeout():
    with closing(EventStore(":memory:")) as store:
        rt,clock,gid,sid=start(store)
        with pytest.raises(ManifestDenied,match="RECORD_WAIT_EARLY"):
            rt.expire_record_wait(gid,"c1",actor=ACTOR,command_id="early")
        lookup(rt,store,gid,sid,b"404{}","missing")
        with pytest.raises(ManifestDenied,match="RECORD_LOOKUP_CADENCE"):
            lookup(rt,store,gid,sid,response(),"fast")
        clock[0]+=5
        lookup(rt,store,gid,sid,b"200{","malformed")
        clock[0]+=595
        rt.expire_record_wait(gid,"c1",actor=ACTOR,command_id="expire")
        s=store.require_state(sid)
        assert s["attempts"]["c1"]["state"]=="indeterminate"
        assert s["liability"]=={"tokens":10,"cost_units":100}
        assert full_replay(store).aggregates[sid]==s

def test_recovery_preserves_wait_and_holds():
    with closing(EventStore(":memory:")) as store:
        rt,clock,gid,sid=start(store)
        rt.recover(gid,actor=GOV,command_id="recover")
        s=store.require_state(sid)
        assert s["paused"] and s["attempts"]["c1"]["state"]=="started"
        clock[0]+=600
        rt.expire_record_wait(gid,"c1",actor=ACTOR,command_id="expire")
        s=store.require_state(sid)
        assert s["attempts"]["c1"]["state"]=="indeterminate"
        assert full_replay(store).aggregates[sid]==s

def test_late_inflight_record_keeps_ending_indeterminate_and_overrun(monkeypatch):
    from capt_runtime.offline_probe_pipe import OfflinePipe
    with closing(EventStore(":memory:")) as store:
        rt,clock,gid,sid=start(store)
        clock[0]+=599
        old=OfflinePipe.send
        def cross_cutoff(self,body,deadline):
            old(self,body,deadline)
            clock[0]+=1
        monkeypatch.setattr(OfflinePipe,"send",cross_cutoff)
        lookup(rt,store,gid,sid,response(total_cost=0.000001),"late")
        s=store.require_state(sid)
        assert s["attempts"]["c1"]["state"]=="indeterminate"
        assert s["recordWaits"]["c1"]["observations"][-1]["status"]=="late"
        assert s["liability"]=={"tokens":10,"cost_units":10000}
        assert s["paused"]
        assert full_replay(store).aggregates[sid]==s

def test_cannot_forge_lookup_observation():
    with closing(EventStore(":memory:")) as store:
        rt,clock,gid,sid=start(store)
        head=store.head_sequence()
        with pytest.raises(ManifestDenied,match="VALIDATION_OWNER"):
            rt._apply({"eventType":"ManifestPhaseRecordLookupObserved","grantId":gid,
                "attemptId":"c1","responseBase64":"","complete":True,"lastStart":clock[0]},ACTOR,"forge")
        assert store.head_sequence()==head

@pytest.mark.parametrize("first,second,ending",[
    (None,1,"wire_complete"),(1,None,"wire_complete"),(1,0,"indeterminate"),
])
def test_usage_optional_reasoning_metadata(first,second,ending):
    with closing(EventStore(":memory:")) as store:
        svc,clock,i,g,opts=provision(store)
        issue(svc,i,g,opts);rt=attach(svc,g,opts);gid=g["grantId"];sid=stream_id(gid)
        rt.reserve(gid,"c1",actor=ACTOR,command_id="reserve")
        m=project(store.require_state(sid))
        identity={"id":"gen-usage-details","model":m.model,"provider":m.endpoint}
        raw=frame({**identity,"choices":[{"delta":{"content":"x"},"finish_reason":None}]})
        raw+=frame({**identity,"choices":[{"delta":{},"finish_reason":"stop"}]})
        for detail in (first,second):
            usage={"prompt_tokens":2,"completion_tokens":2,"total_tokens":4,"cost":0}
            if detail is not None:usage["completion_tokens_details"]={"reasoning_tokens":detail}
            raw+=frame({**identity,"choices":[],"usage":usage})
        raw+=b"data: [DONE]\n\n"
        peer=Peer([raw])
        try:result=rt.execute_offline_fixture(gid,"c1",transport=peer.transport,actor=ACTOR,command_id="wire")
        finally:peer.close()
        assert result["ending"]==ending
        s=store.require_state(sid)
        assert s["liability"]=={"tokens":10,"cost_units":100}
        assert full_replay(store).aggregates[sid]==s

@pytest.mark.parametrize("fields,cost,status",[
    ({"total_cost":0},100,"parsed"),
    ({"total_cost":0.000001},10000,"parsed"),
    ({"id":"gen-wrong","total_cost":0.000001},100,"unknown"),
    ({"total_cost":None},100,"parsed"),
])
def test_post_close_late_record_is_cost_only_and_bounded(fields,cost,status):
    with closing(EventStore(":memory:")) as store:
        rt,clock,gid,sid=start(store)
        clock[0]+=600
        rt.expire_record_wait(gid,"c1",actor=ACTOR,command_id="expire")
        rt.pause(gid,actor=GOV,command_id="pause")
        rt.close_phase(gid,actor=GOV,command_id="close")
        before=store.require_state(sid)
        peer=Peer([response(**fields)])
        try:rt.lookup_record_offline_fixture(gid,"c1",transport=peer.transport,actor=ACTOR,command_id="late",late=True)
        finally:peer.close()
        after=store.require_state(sid)
        assert after["closed"]==before["closed"]
        for key in ("state","settled_at_epoch","evidence_hash","reported_tokens"):
            assert after["attempts"]["c1"][key]==before["attempts"]["c1"][key]
        assert after["liability"]=={"tokens":10,"cost_units":cost}
        assert after["lateRecordLookups"]["c1"]["status"]==status
        head=store.head_sequence()
        peer=Peer([response()])
        try:
            with pytest.raises(ManifestDenied,match="LATE_RECORD_ONCE"):
                rt.lookup_record_offline_fixture(gid,"c1",transport=peer.transport,actor=ACTOR,command_id="late-repeat",late=True)
            assert not peer.transport.started and store.head_sequence()==head
        finally:peer.close()
        assert full_replay(store).aggregates[sid]==after

def test_late_record_crash_abandonment_without_new_send(monkeypatch):
    from capt_runtime.offline_probe_pipe import OfflinePipe
    from capt_runtime.services import RuntimeService
    with closing(EventStore(":memory:")) as store:
        rt,clock,gid,sid=start(store)
        clock[0]+=600
        rt.expire_record_wait(gid,"c1",actor=ACTOR,command_id="expire")
        def crash(*args,**kwargs):raise RuntimeError("fixture death")
        monkeypatch.setattr(OfflinePipe,"send",crash)
        peer=Peer([])
        try:
            with pytest.raises(RuntimeError,match="fixture death"):
                rt.lookup_record_offline_fixture(gid,"c1",transport=peer.transport,actor=ACTOR,command_id="crash",late=True)
        finally:peer.close()
        survivor=RuntimeService(store,manifest_phase_verifier=rt.verifier,manifest_phase_commit=rt.commit,
                                 manifest_phase_clock=lambda:clock[0]).manifest_phase_runtime()
        survivor.abandon_late_record(gid,"c1",actor=GOV,command_id="abandon")
        state=store.require_state(sid)
        assert state["lateRecordLookups"]["c1"]["status"]=="abandoned"
        assert state["attempts"]["c1"]["state"]=="indeterminate"
        assert state["liability"]=={"tokens":10,"cost_units":100}
        assert full_replay(store).aggregates[sid]==state

@pytest.mark.parametrize("mode,expected",[
    ("ok","refused_zero_proven"),("truncated","started"),("ambiguous","started"),("wrong-id","started"),
])
def test_real_local_tls_generation_get(tmp_path,mode,expected):
    import threading
    from capt_runtime.offline_probe_http import OfflineGenerationLookup,lookup_frame
    from capt_runtime.manifest_execution_contract import digest
    from test_manifest_https_fixture import contexts
    client,server,_=contexts(tmp_path)
    with closing(EventStore(":memory:")) as store:
        rt,clock,gid,sid=start(store)
        transport,raw=OfflineGenerationLookup.pair_tls(client)
        received=[];errors=[]
        body=response(native_tokens_prompt=5)[3:]
        if mode=="wrong-id":body=body.replace(b"gen-record-fixture",b"gen-other")
        length=len(body)+(10 if mode=="truncated" else 0)
        headers=f"HTTP/1.1 200 OK\r\nContent-Length: {length}\r\n".encode()
        if mode=="ambiguous":headers+=b"Transfer-Encoding: chunked\r\n"
        def peer():
            try:
                raw.settimeout(5)
                with server.wrap_socket(raw,server_side=True) as sock:
                    with sock.makefile("rb") as rd:
                        lines=[]
                        while True:
                            line=rd.readline(1024)
                            assert line
                            lines.append(line)
                            if line==b"\r\n":break
                        received.append(b"".join(lines))
                        sock.sendall(headers+b"\r\n"+body)
            except BaseException as exc:errors.append(exc)
            finally:raw.close()
        thread=threading.Thread(target=peer,daemon=True);thread.start()
        try:rt.lookup_record_offline_fixture(gid,"c1",transport=transport,actor=ACTOR,command_id="tls")
        finally:thread.join(8)
        assert not thread.is_alive() and not errors
        assert received==[lookup_frame("gen-record-fixture")]
        assert b"Authorization:" not in received[0]
        s=store.require_state(sid)
        assert s["attempts"]["c1"]["state"]==expected
        obs=s["recordWaits"]["c1"]["observations"][-1]
        assert obs["transportKind"]=="local_tls" and obs["tlsPeerDigest"].startswith("sha256:")
        assert s["liability"]==({"tokens":0,"cost_units":0} if expected=="refused_zero_proven" else {"tokens":10,"cost_units":100})
        env=[e for e in store.read_stream(sid) if e["eventType"]=="ManifestPhaseRecordLookupStarted"][-1]
        assert env["payload"]["requestDigest"]==digest(received[0])
        assert full_replay(store).aggregates[sid]==s
