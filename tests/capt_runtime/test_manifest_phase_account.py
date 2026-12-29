"""Signed shared account pool, real ledger and replay, no provider."""
import base64
from contextlib import closing
from dataclasses import replace
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from capt_runtime.manifest_execution_contract import ManifestDenied, Liability
from capt_runtime.manifest_phase_account import capacity,PhaseExposure,verify_budget
from capt_runtime.aggregates.manifest_phase import stream_id
from capt_runtime.store import EventStore
from capt_runtime.replay import full_replay
from test_manifest_phase_runtime import provision,issue,attach,ACTOR,GOV

def test_signed_shared_pool_conserves_closed_and_indeterminate():
    with closing(EventStore(":memory:")) as store:
        key=Ed25519PrivateKey.generate()
        svc,clock,i,g,opts=provision(store,key=key)
        issue(svc,i,g,opts);a=attach(svc,g,opts);gid=g["grantId"]
        a.reserve(gid,"c1",actor=ACTOR,command_id="reserve-a1")
        a.start(gid,"c1",actor=ACTOR,command_id="start-a1")
        a.reserve(gid,"c3",actor=ACTOR,command_id="reserve-a3")
        a.start(gid,"c3",actor=ACTOR,command_id="start-a3")
        a.recover(gid,actor=GOV,command_id="recover-a")
        svc2,clock2,i2,g2,opts2=provision(store,key=key,suffix="-b")
        issue(svc2,i2,g2,opts2,suffix="-b");b=attach(svc2,g2,opts2,suffix="-b");gid2=g2["grantId"]
        b.reserve(gid2,"c1",actor=ACTOR,command_id="reserve-b1")
        head=store.head_sequence()
        with pytest.raises(ManifestDenied,match="ACCOUNT_TOKEN_LIABILITY"):
            b.reserve(gid2,"c3",actor=ACTOR,command_id="reserve-b3")
        assert store.head_sequence()==head
        for g_id in (gid,gid2):
            sid=stream_id(g_id)
            assert full_replay(store).aggregates[sid]==store.require_state(sid)

def test_replacement_signature_cannot_reset_pool():
    with closing(EventStore(":memory:")) as store:
        key=Ed25519PrivateKey.generate()
        svc,clock,i,g,opts=provision(store,key=key);issue(svc,i,g,opts);attach(svc,g,opts)
        svc2,clock2,i2,g2,opts2=provision(store,key=key,suffix="-b",pool_tokens=60,pool_cost=600)
        issue(svc2,i2,g2,opts2,suffix="-b")
        with pytest.raises(ManifestDenied,match="ACCOUNT_BUDGET_REPLACEMENT"):
            attach(svc2,g2,opts2,suffix="-b")

def test_bad_budget_signature_and_alias():
    with closing(EventStore(":memory:")) as store:
        svc,clock,i,g,opts=provision(store);issue(svc,i,g,opts)
        bad=replace(opts["account_budget"],token_limit=60)
        with pytest.raises(ManifestDenied,match="ACCOUNT_SIGNATURE"):
            attach(svc,g,opts|{"account_budget":bad})
        b=opts["account_budget"]
        e=PhaseExposure("other","alias",b.credential_identity,b.commitment,Liability(1,1))
        with pytest.raises(ManifestDenied,match="IDENTITY_ALIAS"):
            capacity(b,[e],"new",Liability(0,0),attach=True)

def test_two_sqlite_connections_cannot_both_reserve_final_headroom(tmp_path,monkeypatch):
    import os
    from threading import Barrier
    from concurrent.futures import ThreadPoolExecutor
    key=Ed25519PrivateKey.generate();state_key=os.urandom(32)
    path=str(tmp_path/"shared.sqlite")
    with closing(EventStore(path,explicit_state_key=state_key)) as sa, closing(EventStore(path,explicit_state_key=state_key)) as sb:
        svc,_,i,g,opts=provision(sa,key=key);issue(svc,i,g,opts);a=attach(svc,g,opts)
        svc2,_,i2,g2,opts2=provision(sb,key=key,suffix="-b")
        issue(svc2,i2,g2,opts2,suffix="-b");b=attach(svc2,g2,opts2,suffix="-b")
        a.reserve(g["grantId"],"c1",actor=ACTOR,command_id="first-a")
        b.reserve(g2["grantId"],"c1",actor=ACTOR,command_id="first-b")
        barrier=Barrier(2,timeout=5)
        for service in (svc,svc2):
            old=service._commit
            def simultaneous(*args,_old=old,**kwargs):
                barrier.wait()
                return _old(*args,**kwargs)
            monkeypatch.setattr(service,"_commit",simultaneous)
        def reserve(rt,gid,cmd):
            try:rt.reserve(gid,"c3",actor=ACTOR,command_id=cmd)
            except ManifestDenied as exc:
                assert "ACCOUNT_TOKEN_LIABILITY" in str(exc)
                return False
            return True
        with ThreadPoolExecutor(max_workers=2) as pool:
            results=[pool.submit(reserve,a,g["grantId"],"race-a"),pool.submit(reserve,b,g2["grantId"],"race-b")]
            assert sorted(f.result(timeout=10) for f in results)==[False,True]
        states=[sa.require_state(stream_id(gid)) for gid in (g["grantId"],g2["grantId"])]
        assert sum(s["liability"]["tokens"] for s in states)==30
        for s in states:assert full_replay(sa).aggregates[stream_id(s["grantId"])]==s


@pytest.mark.parametrize("first_zero",[False,True])
def test_duplicate_generation_across_grants_fences_even_prior_zero(first_zero):
    from test_manifest_phase_records import response
    from test_manifest_phase_wire import frame
    from test_manifest_probe_stream import Peer
    from capt_runtime.aggregates.manifest_phase import project
    with closing(EventStore(":memory:")) as store:
        key=Ed25519PrivateKey.generate()
        phases=[]
        for suffix in ("-one","-two"):
            svc,_,i,g,opts=provision(store,key=key,suffix=suffix,pool_tokens=40,pool_cost=400)
            issue(svc,i,g,opts,suffix=suffix);rt=attach(svc,g,opts,suffix=suffix)
            gid=g["grantId"];sid=stream_id(gid)
            rt.reserve(gid,"c1",actor=ACTOR,command_id="reserve"+suffix)
            phases.append((rt,gid,sid))
        def wire(rt,gid,sid,cmd):
            m=project(store.require_state(sid))
            p=Peer([frame({"id":"gen-account-duplicate","model":m.model,"provider":m.endpoint,
                           "choices":[],"error":{"code":502,"message":"fixture"}})])
            try:return rt.execute_offline_fixture(gid,"c1",transport=p.transport,actor=ACTOR,command_id=cmd)
            finally:p.close()
        def zero(rt,gid,cmd):
            p=Peer([response(id="gen-account-duplicate")])
            try:rt.lookup_record_offline_fixture(gid,"c1",transport=p.transport,actor=ACTOR,command_id=cmd)
            finally:p.close()
        a,ga,sa=phases[0];b,gb,sb=phases[1]
        wire(a,ga,sa,"first")
        if first_zero:
            zero(a,ga,"first-zero")
            before=store.require_state(sa)["attempts"]["c1"].copy()
            assert before["state"]=="refused_zero_proven"
        result=wire(b,gb,sb,"second")
        assert result["ending"]=="indeterminate" and result["reason"]=="duplicate_generation_id"
        assert store.require_state(sb)["liability"]=={"tokens":10,"cost_units":100}
        if first_zero:
            assert store.require_state(sa)["attempts"]["c1"]==before
        else:
            zero(a,ga,"unusable-zero")
            assert store.require_state(sa)["attempts"]["c1"]["state"]=="indeterminate"
        risk=a.account_generation_risk(ga)
        assert risk["fenced"] and risk["liability"]=={"tokens":20,"cost_units":200}
        assert risk["duplicateAttempts"]==[[ga,"c1"],[gb,"c1"]]
        with pytest.raises(ManifestDenied,match="ACCOUNT_DUPLICATE_GENERATION" if first_zero else "PHASE_PAUSED"):
            a.reserve(ga,"c3",actor=ACTOR,command_id="blocked-after-duplicate")
        svc,_,i,g,opts=provision(store,key=key,suffix="-three",pool_tokens=40,pool_cost=400)
        issue(svc,i,g,opts,suffix="-three")
        with pytest.raises(ManifestDenied,match="ACCOUNT_DUPLICATE_GENERATION"):
            attach(svc,g,opts,suffix="-three")
        replay=full_replay(store)
        for sid in (sa,sb):assert replay.aggregates[sid]==store.require_state(sid)


@pytest.mark.parametrize("prior_ending",["attached","released","paused","closed"])
@pytest.mark.parametrize("changed_route",[False,True])
def test_same_phase_model_cannot_restart_under_new_grant(prior_ending,changed_route):
    """Deferral of C7 continuation is fail-closed, not a fresh attempt clock."""
    from test_manifest_execution_contract import candidate,H
    from capt_runtime.manifest_execution_contract import digest
    with closing(EventStore(":memory:")) as store:
        key=Ed25519PrivateKey.generate()
        svc,_,i,g,opts=provision(store,key=key)
        issue(svc,i,g,opts);a=attach(svc,g,opts);gid=g["grantId"]
        if prior_ending!="attached":
            a.reserve(gid,"c1",actor=ACTOR,command_id="lineage-reserve")
            a.release_unstarted(gid,"c1",actor=ACTOR,command_id="lineage-release")
            if prior_ending in {"paused","closed"}:
                a.pause(gid,actor=GOV,command_id="lineage-pause")
            if prior_ending=="closed":
                a.close_phase(gid,actor=GOV,command_id="lineage-close")
        before=store.require_state(stream_id(gid))
        obj=candidate()
        if changed_route:
            obj.update(route_hash=digest(b"new price/route commitment"),
                       credential_identity=digest(b"new synthetic key identity"))
            assert obj["credential_identity"]!=H
        svc2,_,i2,g2,opts2=provision(store,key=key,suffix="-restart",manifest_obj=obj)
        issue(svc2,i2,g2,opts2,suffix="-restart")
        head=store.head_sequence()
        with pytest.raises(ManifestDenied,match="PHASE_LINEAGE_CONTINUATION_REQUIRED"):
            attach(svc2,g2,opts2,suffix="-restart")
        assert store.head_sequence()==head
        assert store.load_state(stream_id(g2["grantId"])) is None
        assert store.require_state(stream_id(gid))==before==full_replay(store).aggregates[stream_id(gid)]


def test_two_connections_cannot_attach_same_phase_model(tmp_path,monkeypatch):
    """Both exact signed grants pass preflight; storage serialization decides."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from test_manifest_execution_contract import candidate
    import os
    path=str(tmp_path/"lineage.sqlite")
    key=Ed25519PrivateKey.generate();state_key=os.urandom(32)
    with closing(EventStore(path,explicit_state_key=state_key)) as sa, closing(EventStore(path,explicit_state_key=state_key)) as sb:
        a,_,i,g,opts=provision(sa,key=key,manifest_obj=candidate())
        b,_,i2,g2,opts2=provision(sb,key=key,suffix="-b",manifest_obj=candidate())
        issue(a,i,g,opts);issue(b,i2,g2,opts2,suffix="-b")
        barrier=Barrier(2,timeout=5)
        for service in (a,b):
            old=service._commit
            def simultaneous(*args,_old=old,**kwargs):
                barrier.wait()
                return _old(*args,**kwargs)
            monkeypatch.setattr(service,"_commit",simultaneous)
        def perform(service,grant,options,suffix):
            try:attach(service,grant,options,suffix=suffix)
            except ManifestDenied as exc:
                assert "PHASE_LINEAGE_CONTINUATION_REQUIRED" in str(exc)
                return False
            return True
        with ThreadPoolExecutor(max_workers=2) as pool:
            results=[pool.submit(perform,a,g,opts,""),pool.submit(perform,b,g2,opts2,"-b")]
            assert sorted(f.result(timeout=10) for f in results)==[False,True]
        attached=[x for x in (g,g2) if sa.load_state(stream_id(x["grantId"])) is not None]
        assert len(attached)==1
        sid=stream_id(attached[0]["grantId"])
        assert full_replay(sa).aggregates[sid]==sa.require_state(sid)
