"""Actual local TLS POST, durable HTTP evidence and conservative closure."""
from contextlib import closing
import threading
import pytest

from capt_runtime.aggregates.manifest_phase import fixture_body, project
from capt_runtime.manifest_execution_contract import ManifestDenied,digest
from capt_runtime.offline_probe_http import OfflineHTTPRequest
from capt_runtime.replay import full_replay
from capt_runtime.store import EventStore
from test_manifest_phase_runner import setup,advance
from test_manifest_phase_runtime import ACTOR
from test_manifest_phase_wire import chunks
from test_manifest_phase_records import response
from test_manifest_https_fixture import contexts

@pytest.mark.parametrize("case",["success","truncated","error","denied","mismatched_id","record_wait","trailing","framing"])
def test_https_dispatch(tmp_path,case):
    client,server,_=contexts(tmp_path)
    with closing(EventStore(":memory:")) as store:
        rt,clock,r,sid=setup(store);advance(r)
        s=store.require_state(sid);m=project(s);i=r.plan().target
        body=fixture_body(s,i)
        t,raw=OfflineHTTPRequest.pair_tls(client)
        seen=[];errors=[]
        def peer():
            try:
                raw.settimeout(5)
                with server.wrap_socket(raw,server_side=True) as sock:
                    with sock.makefile("rb") as rd:
                        first=rd.readline()
                        if not first:return
                        assert first==b"POST /api/v1/chat/completions HTTP/1.1\r\n"
                        hs={}
                        while True:
                            line=rd.readline()
                            if line==b"\r\n":break
                            k,v=line.split(b":",1);hs[k.lower()]=v.strip()
                        assert b"authorization" not in hs
                        assert hs[b"host"]==b"fixture.invalid"
                        seen.append(rd.read(int(hs[b"content-length"])))
                        payload=chunks(m) if case not in {"error","denied","record_wait"} else b'{"error":{"message":"fixture"}}'
                        if case=="trailing":payload+=b"data: unexpected\n\n"
                        status=502 if case in {"error","record_wait"} else 401 if case=="denied" else 200
                        extra=b"X-Generation-Id: gen-mismatch\r\n" if case=="mismatched_id" else b"X-Generation-Id: gen-record-fixture\r\n" if case=="record_wait" else b""
                        if case=="framing":extra+=b"Transfer-Encoding: chunked\r\n"
                        sock.sendall(f"HTTP/1.1 {status} Test\r\nContent-Length: {len(payload)+(3 if case=='truncated' else 0)}\r\n".encode()+extra+b"\r\n"+payload)
            except BaseException as exc:errors.append(exc)
            finally:raw.close()
        thread=threading.Thread(target=peer,daemon=True);thread.start()
        result=r.advance(r.plan(),actor=ACTOR,command_id="https-post",transport=t)
        thread.join(7)
        assert not thread.is_alive() and not errors and seen==[body]
        s=store.require_state(sid)
        if case!="framing":
            receipt=s["httpHeads"][i];assert receipt["requestProof"]["requestDigest"]==digest(body)
            assert receipt["requestProof"]["tlsHost"]=="fixture.invalid"
        else:assert i not in s.get("httpHeads",{})
        assert s["httpClosures"][i]["complete"]==(case not in {"truncated","trailing","framing"})
        if case=="success":assert result["ending"]=="wire_complete"
        else:
            assert result["ending"]=="indeterminate"
            assert s["liability"]=={"tokens":10,"cost_units":100}
        if case in {"denied","mismatched_id"}:assert s["paused"]
        assert full_replay(store).aggregates[sid]==s
        if case=="record_wait":
            assert r.plan().action=="lookup_record"
            advance(r,response(native_tokens_prompt=70))
            s=store.require_state(sid)
            assert s["attempts"][i]["state"]=="refused_zero_proven"
            assert r.plan().target=="c1-R1"
            assert full_replay(store).aggregates[sid]==s

def test_plain_http_not_accepted():
    with closing(EventStore(":memory:")) as store:
        rt,clock,r,sid=setup(store);advance(r)
        t,raw=OfflineHTTPRequest.pair()
        try:
            with pytest.raises(ManifestDenied,match="PIPE_ONLY"):
                r.advance(r.plan(),actor=ACTOR,command_id="plain",transport=t)
        finally:t.close();raw.close()
        assert r.plan().action=="dispatch"
