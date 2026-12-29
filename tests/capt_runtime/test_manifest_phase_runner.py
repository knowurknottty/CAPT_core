"""Real offline driver actions over the EventStore and anonymous pipe peers."""
from contextlib import closing
import pytest
from capt_runtime.aggregates.manifest_phase import project,stream_id
from capt_runtime.manifest_execution_contract import ManifestDenied
from capt_runtime.manifest_phase_runner import ManifestPhaseRunner,GOVERNANCE_STEPS
from capt_runtime.replay import full_replay
from capt_runtime.store import EventStore
from test_manifest_phase_runtime import provision,issue,attach,ACTOR,GOV
from test_manifest_phase_wire import frame,chunks
from test_manifest_phase_records import response
from test_manifest_probe_stream import Peer


def setup(store,**kw):
    svc,clock,i,g,opts=provision(store,**kw);issue(svc,i,g,opts);rt=attach(svc,g,opts)
    gid=g["grantId"]
    return rt,clock,ManifestPhaseRunner(rt,gid,wire_only=True),stream_id(gid)


def advance(runner,raw=None,actor=None):
    st=runner.plan();actor=actor or (GOV if st.action in GOVERNANCE_STEPS else ACTOR)
    peer=Peer([raw] if raw else []) if st.action in {"dispatch","lookup_record"} else None
    try:return runner.advance(st,actor=actor,command_id=f"runner-{st.version}-{st.action}",transport=peer.transport if peer else None)
    finally:
        if peer:peer.close()


def failed(m):
    return chunks(m,finish=None,usage=False,done=False)+frame({"error":{"code":502,"message":"fixture"}})


def test_runner_closes_all_failed_with_governance_omission():
    with closing(EventStore(":memory:")) as store:
        _,clock,r,sid=setup(store,finalizer=True);m=project(store.require_state(sid))
        seen=[]
        for _ in range(12):
            st=r.plan();seen.append((st.action,st.target))
            if st.action=="done":break
            advance(r,failed(m) if st.action=="dispatch" else None)
        assert seen==[("reserve","c1"),("dispatch","c1"),("omit_finalizer","c2"),
            ("reserve","c3"),("dispatch","c3"),("close",None),("done",None)]
        s=store.require_state(sid)
        assert s["closed"]["logicalDispositions"]=={"c1":"failed","c2":"not_required","c3":"failed"}
        assert s["closed"]["ending"]=="complete" and s["liability"]=={"tokens":20,"cost_units":200}
        assert full_replay(store).aggregates[sid]==s


def test_runner_zero_proof_exact_reissue_and_stale_plan():
    with closing(EventStore(":memory:")) as store:
        _,clock,r,sid=setup(store);m=project(store.require_state(sid))
        first=r.plan();advance(r)
        with pytest.raises(ManifestDenied,match="STALE_PLAN"):
            r.advance(first,actor=ACTOR,command_id="stale")
        error=frame({"id":"gen-record-fixture","model":m.model,"provider":m.endpoint,
                     "choices":[],"error":{"code":502,"message":"fixture"}})
        advance(r,error)
        assert r.plan().action=="lookup_record"
        advance(r,response(native_tokens_prompt=70))
        assert (r.plan().action,r.plan().target)==("reserve","c1-R1")
        advance(r);advance(r,failed(m))
        assert r.plan().target=="c2"
        assert store.require_state(sid)["attempts"]["c1"]["state"]=="refused_zero_proven"
        assert full_replay(store).aggregates[sid]==store.require_state(sid)


def test_runner_unknown_halts_row_without_reissue():
    with closing(EventStore(":memory:")) as store:
        _,clock,r,sid=setup(store);m=project(store.require_state(sid))
        advance(r);advance(r,b"")
        assert r.plan().action=="stop_row"
        with pytest.raises(ManifestDenied,match="RUNNER_ACTOR"):
            advance(r,actor=ACTOR)
        advance(r)
        assert r.plan().target=="c3"
        advance(r);advance(r,failed(m));advance(r)
        s=store.require_state(sid)
        assert s["closed"]["ending"]=="halted" and "c1-R1" not in s["attempts"]
        assert s["closed"]["logicalDispositions"]["c2"]=="not_sent_row_stopped"
        assert full_replay(store).aggregates[sid]==s


def test_prepared_runner_never_silently_falls_back():
    with closing(EventStore(":memory:")) as store:
        rt,clock,wire,sid=setup(store)
        r=ManifestPhaseRunner(rt,wire.grant_id)
        advance(r);assert r.plan().action=="prepare"
        head=store.head_sequence()
        peer=Peer([])
        try:
            with pytest.raises(ManifestDenied,match="RUNNER_TRANSPORT"):
                r.advance(r.plan(),actor=ACTOR,command_id="wrong",transport=peer.transport)
            assert not peer.transport.started and store.head_sequence()==head
        finally:peer.close()


def test_runner_record_wait_cadence_no_automatic_reissue():
    with closing(EventStore(":memory:")) as store:
        _,clock,r,sid=setup(store);m=project(store.require_state(sid))
        advance(r)
        advance(r,frame({"id":"gen-record-fixture","model":m.model,"provider":m.endpoint,
            "choices":[],"error":{"code":502,"message":"fixture"}}))
        advance(r,b"404{}")
        # Other eligible rows may advance, but no second lookup before cadence.
        st=r.plan();assert st.action=="reserve" and st.target=="c3"
        advance(r);advance(r,failed(m))
        st=r.plan();assert st.action=="wait" and st.wake_epoch==clock[0]+5
        clock[0]+=600;assert r.plan().action=="expire_record"
        advance(r);assert r.plan().action=="stop_row"
        advance(r);advance(r)
        assert store.require_state(sid)["closed"]["ending"]=="halted"
