"""C7 over HTTPS: an answer whose finish and full usage arrived in time is complete, however the HTTP body ends."""
import threading
from contextlib import closing
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from capt_runtime.store import EventStore
from capt_runtime.replay import full_replay
from capt_runtime.aggregates.manifest_phase import project
from capt_runtime.offline_probe_http import OfflineHTTPRequest
from test_manifest_phase_runner import setup,advance,ACTOR
from test_manifest_phase_runtime import GOV
from test_manifest_phase_wire import chunks
from test_manifest_https_fixture import contexts

def exchange(tmp_path,monkeypatch,*,body,short=0,header=b"",crash=False,hang=False,no_head=False):
    client,server,_=contexts(tmp_path)
    with closing(EventStore(":memory:")) as store:
        rt,clock,r,sid=setup(store,key=Ed25519PrivateKey.generate(),pool_tokens=40,pool_cost=310);advance(r)
        m=project(store.require_state(sid));i=r.plan().target;payload=body(m)
        t,raw=OfflineHTTPRequest.pair_tls(client);release=threading.Event()
        def peer():
            try:
                raw.settimeout(5)
                with server.wrap_socket(raw,server_side=True) as sock,sock.makefile("rb") as rd:
                    n=0
                    while (line:=rd.readline())!=b"\r\n":
                        if line.lower().startswith(b"content-length:"):n=int(line.split(b":")[1])
                    rd.read(n)
                    if no_head:release.wait(8);return
                    sock.sendall(f"HTTP/1.1 200 OK\r\nContent-Length: {len(payload)+short}\r\n".encode()+header+b"\r\n"+payload)
                    if hang:release.wait(8)
            except OSError:pass
            finally:raw.close()
        th=threading.Thread(target=peer,daemon=True);th.start()
        if crash:
            real=rt._apply
            def stop(e,a,c):
                if e["eventType"]=="ManifestPhaseWireClosed":raise RuntimeError("died")
                return real(e,a,c)
            monkeypatch.setattr(rt,"_apply",stop)
            with pytest.raises(RuntimeError,match="died"):r.advance(r.plan(),actor=ACTOR,command_id="post",transport=t)
            rt.recover(r.grant_id,actor=GOV,command_id="recover")
        else:r.advance(r.plan(),actor=ACTOR,command_id="post",transport=t)
        release.set();th.join(7);s=store.require_state(sid)
        assert full_replay(store).aggregates[sid]==s
        return s["wireCandidates"][i],s["attempts"][i]["state"],s["httpClosures"][i]["complete"]

@pytest.mark.parametrize("how",["cut","died"])
@pytest.mark.parametrize("done",[True,False])
def test_complete_answer_survives(tmp_path,monkeypatch,how,done):
    c,state,tidy=exchange(tmp_path,monkeypatch,body=lambda m:chunks(m,done=done),short=3*(how=="cut"),crash=how=="died")
    assert (c["ending"],state)==("wire_complete","started") and not tidy

@pytest.mark.parametrize("how",["cut","died"])
@pytest.mark.parametrize("missing",["usage","finish"])
def test_half_an_ending_is_lost(tmp_path,monkeypatch,how,missing):
    kw=dict(usage=False) if missing=="usage" else dict(finish=None)
    c,state,_=exchange(tmp_path,monkeypatch,body=lambda m:chunks(m,done=False,**kw),short=3*(how=="cut"),crash=how=="died")
    assert c["ending"]=="indeterminate"

@pytest.mark.parametrize("how",["cut","died"])
def test_wrong_identity_is_never_complete(tmp_path,monkeypatch,how):
    c,_,_=exchange(tmp_path,monkeypatch,body=chunks,short=3*(how=="cut"),crash=how=="died",header=b"X-Generation-Id: gen-mismatch\r\n")
    assert c["ending"]=="indeterminate"

def test_deadline_in_mid_answer_fails_the_call(tmp_path,monkeypatch):
    c,state,_=exchange(tmp_path,monkeypatch,body=lambda m:chunks(m,finish=None,usage=False,done=False),short=3,hang=True)
    assert (c["ending"],c["reason"],state)==("failed","deadline","failed")

def test_deadline_before_any_header_fails_the_call(tmp_path,monkeypatch):
    c,state,_=exchange(tmp_path,monkeypatch,body=chunks,no_head=True)
    assert (c["ending"],c["reason"],state)==("failed","deadline","failed")

def test_deadline_after_a_complete_answer_changes_nothing(tmp_path,monkeypatch):
    c,state,_=exchange(tmp_path,monkeypatch,body=lambda m:chunks(m,done=False),short=3,hang=True)
    assert (c["ending"],state)==("wire_complete","started")


@pytest.mark.parametrize("old_policy",[None,6])
def test_new_recovery_cannot_use_historical_policy(old_policy):
    """Historical policy is replay-only, not a selectable current recovery downgrade."""
    from capt_runtime import commands
    from capt_runtime.aggregates.manifest_phase import KIND_STREAM,reduce_event
    from capt_runtime.errors import IntegrityViolation
    from capt_runtime.store import AppendRequest
    from capt_runtime.manifest_probe_authority import utc_timestamp
    with closing(EventStore(":memory:")) as store:
        rt,clock,r,sid=setup(store);advance(r)
        before=store.require_state(sid)
        event=dict(eventType="ManifestPhaseRecovered",grantId=r.grant_id,
                   nowEpoch=clock[0],generationConflicts=[])
        if old_policy is not None:event["recoveryPolicy"]=old_policy
        stamp=utc_timestamp(clock[0])
        meta=commands.command("old-recovery","old-recovery",commands.fingerprint("manifest_phase_recover",event),
                              "manhattan-offline-phase",GOV[1],GOV[0],stamp)
        env=commands.envelope("old-recovery-ev1",sid,event["eventType"],event,meta,stamp)
        nxt=reduce_event(before,event)
        head=store.head_sequence();version=store.aggregate_version(sid)
        with pytest.raises(IntegrityViolation,match="current recovery policy required"):
            store.commit_command([AppendRequest(sid,KIND_STREAM,version,env,nxt)],
                                 "old-recovery","fingerprint-old-recovery","old-recovery")
        assert store.head_sequence()==head and store.require_state(sid)==before
        rt.recover(r.grant_id,actor=GOV,command_id="current-recovery")
        assert full_replay(store).aggregates[sid]==store.require_state(sid)
