"""Actual local TLS POST, durable HTTP evidence and conservative closure."""
from contextlib import closing
import threading
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from capt_runtime.aggregates.manifest_phase import fixture_body, project
from capt_runtime.manifest_execution_contract import ManifestDenied,digest
from capt_runtime.offline_probe_http import OfflineHTTPRequest,OfflineGenerationLookup,lookup_frame
from capt_runtime.replay import full_replay
from capt_runtime.store import EventStore
from test_manifest_phase_runner import setup,advance
from test_manifest_phase_runtime import ACTOR,GOV,provision,issue,attach
from test_manifest_phase_wire import chunks
from test_manifest_phase_records import response
from test_manifest_https_fixture import contexts
from test_manifest_probe_stream import Peer

def lookup(rt,gid,client,server,record,cmd,*,late=False,no_send=False,terminal=False,runner=None,generation="gen-record-fixture"):
    transport,raw=OfflineGenerationLookup.pair_tls(client)
    got=[];errors=[];lines=[]
    def peer():
        try:
            raw.settimeout(5)
            with server.wrap_socket(raw,server_side=True) as sock:
                with sock.makefile("rb") as rd:
                    while True:
                        line=rd.readline(1024)
                        if not line and no_send:return
                        assert line
                        lines.append(line)
                        if line==b"\r\n":break
                    got.append(b"".join(lines))
                    body=record[3:]
                    sock.sendall(f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\n\r\n".encode()+body)
        except OSError as exc:
            if not no_send or lines:errors.append(exc)
        except BaseException as exc:errors.append(exc)
        finally:raw.close()
    t=threading.Thread(target=peer,daemon=True);t.start()
    try:
        if runner is not None:
            assert runner.plan().action in {"reconcile_cost","reconcile_expired"}
            runner.advance(runner.plan(),transport=transport,actor=ACTOR,command_id=cmd)
        else:rt.lookup_record_offline_fixture(gid,"c1",transport=transport,actor=ACTOR,command_id=cmd,late=late,terminal=terminal)
    finally:t.join(7)
    assert not t.is_alive() and not errors and got==([] if no_send else [lookup_frame(generation)])
    if no_send:assert lines==[]


@pytest.mark.parametrize("case",["success","truncated","error","denied","mismatched_id","record_wait","trailing","framing","interrupted","record_positive","record_late","record_conflict","wrong_peer","terminal_positive","terminal_mismatch","terminal_prompt_mismatch","terminal_unknown","terminal_after_close","terminal_abandon","terminal_header_only","record_late_runner"])
def test_https_dispatch(tmp_path,case,monkeypatch):
    client,server,_=contexts(tmp_path)
    with closing(EventStore(":memory:")) as store:
        key=Ed25519PrivateKey.generate()
        rt,clock,r,sid=setup(store,key=key,pool_tokens=40,pool_cost=310);advance(r)
        s=store.require_state(sid);m=project(s);i=r.plan().target
        body=fixture_body(s,i)
        record_case=case.startswith("record_") or case=="wrong_peer"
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
                        payload=chunks(m) if case not in {"error","denied"} and not record_case else b'{"error":{"message":"fixture"}}'
                        if case.startswith("terminal_"):
                            payload=(chunks(m,finish="length") if case!="terminal_after_close" else chunks(m,finish=None,usage=False,done=False)).replace(b"synthetic-generation",b"gen-terminal-fixture")
                        if case=="terminal_header_only":payload=b""
                        if case=="trailing":payload+=b"data: unexpected\n\n"
                        status=502 if case=="error" or record_case else 401 if case=="denied" else 200
                        extra=b"X-Generation-Id: gen-mismatch\r\n" if case=="mismatched_id" else b"X-Generation-Id: gen-record-fixture\r\n" if record_case else b""
                        if case=="terminal_header_only":extra=b"X-Generation-Id: gen-terminal-fixture\r\n"
                        if case=="framing":extra+=b"Transfer-Encoding: chunked\r\n"
                        sock.sendall(f"HTTP/1.1 {status} Test\r\nContent-Length: {len(payload)+(3 if case=='truncated' else 0)}\r\n".encode()+extra+b"\r\n"+payload)
            except BaseException as exc:errors.append(exc)
            finally:raw.close()
        thread=threading.Thread(target=peer,daemon=True);thread.start()
        if case=="interrupted":
            apply=rt._apply
            def interrupted(event,actor,command_id):
                if event["eventType"]=="ManifestPhaseWireClosed":raise RuntimeError("interrupted HTTP closure")
                return apply(event,actor,command_id)
            monkeypatch.setattr(rt,"_apply",interrupted)
            with pytest.raises(RuntimeError,match="interrupted HTTP closure"):
                r.advance(r.plan(),actor=ACTOR,command_id="https-post",transport=t)
            thread.join(7)
            assert not thread.is_alive() and not errors and seen==[body]
            s=store.require_state(sid)
            assert s["wires"][i]["terminal"]=="done" and i not in s.get("wireCandidates",{})
            rt.recover(r.grant_id,actor=GOV,command_id="recover-http")
            s=store.require_state(sid)
            assert s["wireCandidates"][i]["ending"]=="wire_complete"  # C7: finish and usage were saved
            assert s["attempts"][i]["state"]=="started"
            assert s["httpClosures"][i]["recovered"] and s["liability"]=={"tokens":10,"cost_units":100}
            assert full_replay(store).aggregates[sid]==s
            return
        result=r.advance(r.plan(),actor=ACTOR,command_id="https-post",transport=t)
        thread.join(7)
        assert not thread.is_alive() and not errors and seen==[body]
        s=store.require_state(sid)
        if case!="framing":
            receipt=s["httpHeads"][i];assert receipt["requestProof"]["requestDigest"]==digest(body)
            assert receipt["requestProof"]["tlsHost"]=="fixture.invalid"
        else:assert i not in s.get("httpHeads",{})
        assert s["httpClosures"][i]["complete"]==(case not in {"truncated","trailing","framing"})
        if case in {"success","truncated"}:assert result["ending"]=="wire_complete"
        else:
            assert result["ending"]==("failed" if case.startswith("terminal_") and case not in {"terminal_after_close","terminal_header_only"} else "indeterminate")
            assert s["liability"]=={"tokens":10,"cost_units":100}
        if case in {"denied","mismatched_id"}:assert s["paused"]
        assert full_replay(store).aggregates[sid]==s
        if case.startswith("terminal_"):
            before=s["attempts"][i].copy();gid=r.grant_id
            record=response(id="gen-terminal-fixture",native_tokens_completion=2,native_tokens_reasoning=1,total_cost=0.000000001)
            if case=="terminal_after_close":
                rt.pause(gid,actor=GOV,command_id="pause-terminal")
                rt.close_phase(gid,actor=GOV,command_id="close-terminal")
                s=store.require_state(sid);closed=s["closed"]
                lookup(rt,gid,client,server,record,"terminal-after-close",late=True,terminal=True,generation="gen-terminal-fixture")
                s=store.require_state(sid);assert s["closed"]==closed
            elif case=="terminal_abandon":
                t,raw=OfflineGenerationLookup.pair_tls(client)
                # Inject death at handshake after the durable lookup start.
                def fail(*args,**kw):raise RuntimeError("terminal lookup interrupted")
                monkeypatch.setattr(OfflineGenerationLookup,"qualify_tls",fail)
                try:
                    with pytest.raises(RuntimeError,match="terminal lookup interrupted"):
                        r.advance(r.plan(),actor=ACTOR,command_id="interrupted-cost",transport=t)
                finally:raw.close()
                s=store.require_state(sid)
                assert s["lateRecordLookups"][i]["status"]=="started"
                rt.abandon_late_record(gid,i,actor=GOV,command_id="abandon-terminal")
                s=store.require_state(sid)
                assert s["lateRecordLookups"][i]["status"]=="abandoned"
            else:
                if case=="terminal_header_only":
                    assert r.plan().action=="stop_row"
                    advance(r)
                if case=="terminal_mismatch":
                    record=response(id="gen-terminal-fixture",native_tokens_completion=2,native_tokens_reasoning=1,total_cost=0.000000002)
                if case=="terminal_prompt_mismatch":
                    record=response(id="gen-terminal-fixture",native_tokens_completion=2,native_tokens_reasoning=1,total_cost=0.000000001,tokens_prompt=3)
                if case=="terminal_unknown":record=response(id="gen-unrelated",total_cost=0)
                lookup(rt,gid,client,server,record,"terminal",runner=r,generation="gen-terminal-fixture")
                s=store.require_state(sid)
                assert r.plan().action!="reconcile_cost"
            if case in {"terminal_positive","terminal_after_close","terminal_header_only"}:
                assert s["liability"]=={"tokens":10,"cost_units":10}
                assert s["lateRecordLookups"][i]["status"]=="parsed"
            else:
                assert s["liability"]=={"tokens":10,"cost_units":100}
            if case in {"terminal_mismatch","terminal_prompt_mismatch"}:assert s["pauseReason"]=="record_conflict"
            if case=="terminal_abandon":
                assert s["lateRecordLookups"][i]["status"]=="abandoned"
            for k in ("state","settled_at_epoch","evidence_hash","reported_tokens"):
                assert s["attempts"][i][k]==before[k]
            assert full_replay(store).aggregates[sid]==s
        if record_case:
            assert r.plan().action=="lookup_record"
            peer=Peer([response()])
            try:
                with pytest.raises(ManifestDenied,match="TLS_REQUIRED"):
                    r.advance(r.plan(),actor=ACTOR,command_id="pipe-fallback",transport=peer.transport)
                assert not peer.transport.started
            finally:peer.close()
            if case=="record_late":
                clock[0]+=600
                rt.expire_record_wait(r.grant_id,i,actor=ACTOR,command_id="expire")
                rt.pause(r.grant_id,actor=GOV,command_id="pause")
                rt.close_phase(r.grant_id,actor=GOV,command_id="close")
                before=store.require_state(sid)
                lookup(rt,r.grant_id,client,server,response(total_cost=0.000000001),"late",late=True)
                s=store.require_state(sid)
                assert s["closed"]==before["closed"]
                for k in ("state","settled_at_epoch","evidence_hash","reported_tokens"):
                    assert s["attempts"][i][k]==before["attempts"][i][k]
                assert s["liability"]=={"tokens":10,"cost_units":10}
            elif case=="record_late_runner":
                clock[0]+=600
                assert r.plan().action=="expire_record"
                advance(r)
                assert r.plan().action=="stop_row"
                advance(r)
                assert r.plan().action=="reconcile_expired"
                lookup(rt,r.grant_id,client,server,response(total_cost=0.000000001),"late-runner",runner=r)
                s=store.require_state(sid)
                assert s["attempts"][i]["state"]=="indeterminate" and s["liability"]=={"tokens":10,"cost_units":10}
            elif case=="record_positive":
                lookup(rt,r.grant_id,client,server,response(total_cost=0.000000001),"positive")
                s=store.require_state(sid)
                assert s["attempts"][i]["state"]=="failed"
                assert s["liability"]=={"tokens":10,"cost_units":10}
                # The same signed offline account sees exact simulated cost
                # rather than the original hold; no fake real provider proof.
                for n in range(3):
                    suffix=f"-pool-{n}"
                    svc,_,intent,g,opts=provision(store,key=key,suffix=suffix,pool_tokens=40,pool_cost=310)
                    issue(svc,intent,g,opts,suffix=suffix);other=attach(svc,g,opts,suffix=suffix)
                    other.reserve(g["grantId"],"c1",actor=ACTOR,command_id="reserve"+suffix)
                svc,_,intent,g,opts=provision(store,key=key,suffix="-overflow",pool_tokens=40,pool_cost=310)
                issue(svc,intent,g,opts,suffix="-overflow");other=attach(svc,g,opts,suffix="-overflow")
                with pytest.raises(ManifestDenied,match="ACCOUNT_TOKEN_LIABILITY"):
                    other.reserve(g["grantId"],"c1",actor=ACTOR,command_id="reserve-overflow")
            elif case=="record_conflict":
                lookup(rt,r.grant_id,client,server,response(native_tokens_reasoning=None),"partial")
                clock[0]+=5
                lookup(rt,r.grant_id,client,server,response(total_cost=0.000000001),"conflict")
                s=store.require_state(sid)
                assert s["attempts"][i]["state"]=="indeterminate" and s["pauseReason"]=="record_conflict"
                assert s["liability"]=={"tokens":10,"cost_units":100}
            elif case=="wrong_peer":
                d=tmp_path/"other";d.mkdir()
                other_client,other_server,_=contexts(d)
                lookup(rt,r.grant_id,other_client,other_server,response(),"wrong-peer",no_send=True)
                s=store.require_state(sid)
                assert s["attempts"][i]["state"]=="started"
                assert s["recordWaits"][i]["observations"][-1]["status"]=="wrong_peer"
                assert s["liability"]=={"tokens":10,"cost_units":100}
            else:
                lookup(rt,r.grant_id,client,server,response(native_tokens_prompt=70),"zero")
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
