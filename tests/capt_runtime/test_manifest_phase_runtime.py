"""Synthetic exact signed offline phase: real EventStore, no provider or keys."""
import base64
import json
import os
from contextlib import closing

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from capt_runtime.aggregates import HumanApprovalAggregate
from capt_runtime.aggregates.manifest_phase import stream_id
from capt_runtime.errors import AuthorityViolation
from capt_runtime.manifest_execution_contract import ManifestDenied,digest
from capt_runtime.manifest_external_approval import ApprovalContext,ApprovalVerifier,approval_message
from capt_runtime.manifest_phase_account import AccountBudget
from capt_runtime.manifest_phase_authority import CAPABILITY,CONDITIONS,SCOPE,OPERATION,commitment
from capt_runtime.manifest_provider_authority import provider_proof_commitment
from capt_runtime.manifest_probe_authority import utc_timestamp
from capt_runtime.replay import full_replay
from capt_runtime.services import RuntimeService
from capt_runtime.store import EventStore
from test_human_approval_capability_binding import intent,policy,grant,meta,grant_meta
from test_manifest_execution_contract import candidate,SCHEDULE,CALL_LIST,COMMIT,H
from test_manifest_probe_authority import ISSUED,EXPIRES

GOV=("governance_kernel","gov-1")
ACTOR=("execution_plane","exec-cvw")

def provision(store,*,parallel=False,finalizer=False,key=None,suffix="",pool_tokens=30,pool_cost=300,
              manifest_obj=None,running_commit=COMMIT,validation_host=None,checker_host=None,
              schedule_bytes=SCHEDULE,call_list_bytes=CALL_LIST):
    clock=[ISSUED]
    key=key or Ed25519PrivateKey.generate()
    pub=key.public_key().public_bytes_raw()
    verifier=ApprovalVerifier(trusted_public_key=pub,expected_key_digest=digest(pub))
    i,p,g=intent(),policy(),grant()
    if suffix:
        for obj in (i,p,g):
            for field in ("missionId","taskId","requestId","policyDecisionId","grantId","approvalRequestId","correlationId"):
                if field in obj:obj[field]+=suffix
    obj=candidate() if manifest_obj is None else json.loads(json.dumps(manifest_obj))
    # Default multi-grant fixtures are different model runs on one account.
    # Explicit manifest_obj retains its model for lineage/reset tests.
    if suffix and manifest_obj is None:obj["model"]+=suffix
    obj.update(phase="P1a",expires_at_epoch=EXPIRES,code_commit=running_commit)
    if parallel:obj["calls"][1].update(wave=1,step=1,chain_index=2,parents=[])
    if finalizer:obj["calls"][1].update(chain_index=0,step=1,call_role="finalizer",
                                        role_id="finalizer",artifact_order=["C1"])
    raw=json.dumps(obj,sort_keys=True,separators=(",",":")).encode()
    account="synthetic-offline-account"
    ctx=ApprovalContext("P1a","synthetic-p1a",raw,running_commit,g["grantId"],ACTOR[1],account,obj["credential_identity"],ISSUED,EXPIRES)
    signature=base64.b64encode(key.sign(approval_message(ctx,operator_public_key=pub))).decode()
    bindings=[commitment(raw,"synthetic-p1a"),provider_proof_commitment(signature,g["grantId"])]
    i.update(requestedCapability=CAPABILITY,scope=SCOPE,operations=[OPERATION],
             capabilityConditions=CONDITIONS,capabilityMaxUses=obj["attempt_ceiling"],externalCommitments=bindings)
    p.update(requestedScope=SCOPE,requestedOperations=[OPERATION],conditions=CONDITIONS,externalCommitments=bindings)
    g.update(capabilityId=CAPABILITY,scope=SCOPE,operations=[OPERATION],conditions=CONDITIONS,
             maxUses=obj["attempt_ceiling"],externalCommitments=bindings,validFrom=g["issuedAt"])
    svc=RuntimeService(store,manifest_phase_verifier=verifier,manifest_phase_commit=running_commit,
                       manifest_phase_clock=lambda:clock[0],manifest_validation_host=validation_host,manifest_checker_host=checker_host)
    svc.create_mission_with_approval(i,meta("create-phase"+suffix,"human","captain"))
    svc.submit_human_approval_decision({"schemaVersion":"1.0.0","requestId":i["requestId"],"decision":"approve",
        "operatorId":"captain","decidedAt":"2026-09-28T03:00:05Z","note":"Synthetic only",
        "idempotencyKey":"phase-fixture-approval"+suffix,"correlationId":i["correlationId"],"sessionId":"fixture"},
        meta("decide-phase"+suffix,"human","captain"),now="2026-09-28T03:00:05Z")
    svc.evaluate_policy(p,meta("policy-phase"+suffix,*GOV))
    budget=AccountBudget("synthetic-pool",account,obj["credential_identity"],digest(pub),pool_tokens,pool_cost)
    budget_sig=base64.b64encode(key.sign(budget.message())).decode()
    return svc,clock,i,g,dict(account_budget=budget,account_budget_signature=budget_sig,manifest_raw=raw,schedule=schedule_bytes,call_list=call_list_bytes,
                             signature=signature,account_id=account)

def issue(svc,i,g,opts,suffix=""):
    from capt_runtime import commands
    metadata=grant_meta("phase-grant"+suffix,g,"fixture-use"+suffix)
    metadata["operationFingerprint"]=commands.fingerprint("issue_grant_from_human_approval",{"requestId":i["requestId"],"grant":g,"useId":"fixture-use"+suffix})
    return svc.issue_manifest_phase_grant(i["requestId"],g,metadata,
                                         use_id="fixture-use"+suffix,**{k:v for k,v in opts.items() if k not in {"account_budget","account_budget_signature"}})

def attach(svc,g,opts,suffix=""):
    rt=svc.manifest_phase_runtime()
    rt.attach(grant_id=g["grantId"],actor_id=ACTOR[1],actor=GOV,command_id="phase-attach"+suffix,**opts)
    return rt

def test_signed_transfer_and_scope():
    with closing(EventStore(":memory:")) as store:
        svc,clock,i,g,opts=provision(store)
        head=store.head_sequence()
        with pytest.raises(ManifestDenied,match="HOST_NOT_CONFIGURED"):
            issue(RuntimeService(store),i,g,opts)
        with pytest.raises(AuthorityViolation):
            svc.issue_grant_from_human_approval(i["requestId"],g,grant_meta("generic",g,"fixture-use"),use_id="fixture-use")
        with pytest.raises(ManifestDenied):
            issue(svc,i,g,opts|{"account_id":"misbound-account"})
        with pytest.raises(ManifestDenied):
            issue(svc,i,g,opts|{"schedule":b"altered"})
        assert store.head_sequence()==head
        assert store.require_state(HumanApprovalAggregate.stream_id(i["requestId"]))["state"]=="approved"
        issue(svc,i,g,opts)
        with pytest.raises(ManifestDenied):
            attach(svc,g,opts|{"account_id":"misbound-account"})
        rt=attach(svc,g,opts)
        with pytest.raises(ManifestDenied,match="ALREADY_ATTACHED"):
            rt.attach(grant_id=g["grantId"],actor_id=ACTOR[1],actor=GOV,command_id="again",**opts)
        assert full_replay(store).aggregates[stream_id(g["grantId"])]==store.require_state(stream_id(g["grantId"]))

def test_durable_recovery_and_liability(tmp_path):
    path=str(tmp_path/"isolated.sqlite")
    state_key=os.urandom(32)
    with closing(EventStore(path,explicit_state_key=state_key)) as store:
        svc,clock,i,g,opts=provision(store)
        issue(svc,i,g,opts)
        rt=attach(svc,g,opts); gid=g["grantId"]; sid=stream_id(gid)
        rt.reserve(gid,"c1",actor=ACTOR,command_id="reserve1")
        with pytest.raises(ManifestDenied,match="WAVE_ORDER"):
            rt.reserve(gid,"c2",actor=ACTOR,command_id="bad-wave")
        rt.start(gid,"c1",actor=ACTOR,command_id="start1")
        rt.reserve(gid,"c3",actor=ACTOR,command_id="reserve3")
        prior=store.require_state(sid)
        assert prior["liability"]=={"tokens":20,"cost_units":200}
        assert full_replay(store).aggregates[sid]==prior
        verifier=svc._manifest_phase_verifier
    with closing(EventStore(path,explicit_state_key=state_key)) as store:
        svc=RuntimeService(store,manifest_phase_verifier=verifier,manifest_phase_commit=COMMIT,
                           manifest_phase_clock=lambda:ISSUED+1)
        rt=svc.manifest_phase_runtime()
        head=store.head_sequence()
        with pytest.raises(ManifestDenied,match="RECOVERY_REQUIRED"):
            rt.start(gid,"c3",actor=ACTOR,command_id="no-implicit-resume")
        assert store.head_sequence()==head
        rt.recover(gid,actor=GOV,command_id="recover")
        s=store.require_state(sid)
        assert s["paused"] and s["attempts"]["c1"]["state"]=="indeterminate"
        assert s["attempts"]["c3"]["state"]=="never_dispatched_proven"
        assert s["attempts"]["c3"]["reported_tokens"]==s["attempts"]["c3"]["reported_cost_units"]==0
        assert s["liability"]=={"tokens":10,"cost_units":100}
        assert full_replay(store).aggregates[sid]==s
        head=store.head_sequence()
        with pytest.raises(ManifestDenied):rt.reserve(gid,"c3-R1",actor=ACTOR,command_id="no-resume")
        with pytest.raises(ManifestDenied):rt.recover(gid,actor=GOV,command_id="duplicate-recovery")
        assert store.head_sequence()==head

def test_actor_expiry_pause_and_wrong_host():
    with closing(EventStore(":memory:")) as store:
        svc,clock,i,g,opts=provision(store); issue(svc,i,g,opts);rt=attach(svc,g,opts);gid=g["grantId"]
        head=store.head_sequence()
        with pytest.raises(ManifestDenied,match="SUBJECT"):rt.reserve(gid,"c1",actor=("execution_plane","other"),command_id="wrong-subject")
        with pytest.raises(AuthorityViolation):rt.reserve(gid,"c1",actor=GOV,command_id="wrong-plane")
        wrongpub=Ed25519PrivateKey.generate().public_key().public_bytes_raw()
        bad=RuntimeService(store,manifest_phase_verifier=ApprovalVerifier(trusted_public_key=wrongpub,
                expected_key_digest=digest(wrongpub)),manifest_phase_commit=COMMIT,manifest_phase_clock=lambda:clock[0])
        with pytest.raises(ManifestDenied,match="HOST_IDENTITY"):bad.manifest_phase_runtime().reserve(gid,"c1",actor=ACTOR,command_id="wrong-key")
        assert store.head_sequence()==head
        rt.reserve(gid,"c1",actor=ACTOR,command_id="reserve")
        clock[0]=EXPIRES
        head=store.head_sequence()
        with pytest.raises(ManifestDenied):rt.start(gid,"c1",actor=ACTOR,command_id="expired")
        assert store.head_sequence()==head
        rt.pause(gid,actor=GOV,command_id="pause")
        rt.recover(gid,actor=GOV,command_id="recover")
        assert store.require_state(stream_id(gid))["liability"]=={"tokens":0,"cost_units":0}
        assert full_replay(store).aggregates[stream_id(gid)]==store.require_state(stream_id(gid))

def test_lease_refusal_start_order_and_revocation():
    with closing(EventStore(":memory:")) as store:
        svc,clock,i,g,opts=provision(store,parallel=True)
        issue(svc,i,g,opts); rt=attach(svc,g,opts); gid=g["grantId"]
        lease=dict(schemaVersion="1.0.0",leaseId="synthetic-phase-lease",grantId=gid,missionId=i["missionId"],
            taskId=i["taskId"],executionContextId="fixture",operations=[OPERATION],scope=SCOPE,
            validFrom=utc_timestamp(ISSUED),validUntil=utc_timestamp(EXPIRES),activatedAt=utc_timestamp(ISSUED))
        head=store.head_sequence()
        with pytest.raises(AuthorityViolation):
            svc.activate_lease(lease,meta("lease-denied",*GOV))
        assert store.head_sequence()==head
        rt.reserve(gid,"c1",actor=ACTOR,command_id="reserve1")
        rt.reserve(gid,"c2",actor=ACTOR,command_id="reserve2")
        with pytest.raises(ManifestDenied,match="START_ORDER"):
            rt.start(gid,"c2",actor=ACTOR,command_id="out-of-order")
        rt.start(gid,"c1",actor=ACTOR,command_id="start1")
        rev=dict(schemaVersion="1.0.0",revocationId="revoke-synthetic",targetKind="grant",targetId=gid,
                 reason="fixture",revokedBy={"kind":GOV[0],"actorId":GOV[1]},revokedAt=utc_timestamp(ISSUED))
        svc.revoke(gid,rev,meta("revoke-g",*GOV))
        head=store.head_sequence()
        with pytest.raises(ManifestDenied,match="MEA_PHASE_GRANT"):
            rt.start(gid,"c2",actor=ACTOR,command_id="revoked-start")
        assert store.head_sequence()==head
        rt.recover(gid,actor=GOV,command_id="recovery-after-revoke")
        s=store.require_state(stream_id(gid))
        assert s["attempts"]["c2"]["state"]=="never_dispatched_proven"
        assert s["liability"]=={"tokens":10,"cost_units":100}
        assert full_replay(store).aggregates[stream_id(gid)]==s

def test_precommit_clock_fault_rolls_back_and_fences():
    with closing(EventStore(":memory:")) as store:
        svc,clock,i,g,opts=provision(store);issue(svc,i,g,opts);rt=attach(svc,g,opts);gid=g["grantId"]
        values=iter([ISSUED,ISSUED+1])
        rt.clock=lambda:next(values)
        head=store.head_sequence()
        with pytest.raises(ManifestDenied,match="CLOCK_CHANGED"):
            rt.reserve(gid,"c1",actor=ACTOR,command_id="clock-fault")
        assert store.head_sequence()==head
        assert not store.require_state(stream_id(gid))["attempts"]
        rt.clock=lambda:ISSUED+1
        with pytest.raises(ManifestDenied,match="STORAGE_FENCED"):
            rt.reserve(gid,"c1",actor=ACTOR,command_id="fenced")
        rt.recover(gid,actor=GOV,command_id="recover")
        assert store.require_state(stream_id(gid))["paused"]
        assert full_replay(store).aggregates[stream_id(gid)]==store.require_state(stream_id(gid))

@pytest.mark.parametrize("kind",["complete","partial","empty","overrun"])
def test_real_offline_pipe_wire_events_and_replay(kind):
    from capt_runtime.aggregates.manifest_phase import fixture_body,project
    from test_manifest_phase_wire import chunks
    from test_manifest_probe_stream import Peer
    with closing(EventStore(":memory:")) as store:
        svc,clock,i,g,opts=provision(store);issue(svc,i,g,opts);rt=attach(svc,g,opts);gid=g["grantId"];sid=stream_id(gid)
        rt.reserve(gid,"c1",actor=ACTOR,command_id="reserve-c1")
        s=store.require_state(sid);m=project(s)
        raw=(chunks(m) if kind=="complete" else chunks(m,finish=None,usage=False,done=False) if kind=="partial"
             else b"" if kind=="empty" else chunks(m,completion=20))
        peer=Peer([raw] if raw else [])
        try:
            receipt=rt.execute_offline_fixture(gid,"c1",transport=peer.transport,actor=ACTOR,command_id="pipe")
            assert peer.received==[fixture_body(s,"c1")]
        finally:peer.close()
        s=store.require_state(sid)
        assert s["wireCandidates"]["c1"]==receipt
        assert s["fixtureRequests"]["c1"]==digest(fixture_body(s,"c1"))
        if kind=="complete":
            assert receipt["ending"]=="wire_complete" and receipt["visible"]=="héllo"
            assert s["attempts"]["c1"]["state"]=="started"  # no scientific validation yet
            assert s["liability"]=={"tokens":10,"cost_units":100}
        elif kind=="partial":
            assert receipt["ending"]=="indeterminate" and s["attempts"]["c1"]["state"]=="indeterminate"
            assert receipt["visible"] is None and s["liability"]=={"tokens":10,"cost_units":100}
        elif kind=="empty":
            assert receipt["ending"]=="indeterminate" and s["liability"]=={"tokens":10,"cost_units":100}
        else:
            assert receipt["ending"]=="failed" and s["paused"]
            assert s["liability"]["tokens"]==22
        assert full_replay(store).aggregates[sid]==s
        head=store.head_sequence()
        with pytest.raises(ManifestDenied,match="WIRE_OWNER"):
            rt._apply(dict(eventType="ManifestPhaseWireChunk",grantId=gid,attemptId="c1",
                          sequence=999,dataBase64="eA=="),ACTOR,"forged-chunk")
        assert store.head_sequence()==head

def test_recovery_refuses_active_fixture_owner_and_preserves_after_pause():
    import threading,time
    from capt_runtime.aggregates.manifest_phase import project
    from test_manifest_probe_stream import Peer
    with closing(EventStore(":memory:")) as store:
        svc,clock,i,g,opts=provision(store);issue(svc,i,g,opts);rt=attach(svc,g,opts);gid=g["grantId"];sid=stream_id(gid)
        rt.reserve(gid,"c1",actor=ACTOR,command_id="reserve-c1")
        peer=Peer([],stall=2); results=[]; errors=[]
        def worker():
            try:results.append(rt.execute_offline_fixture(gid,"c1",transport=peer.transport,actor=ACTOR,
                                                          command_id="pipe",local_timeout=0.5))
            except BaseException as exc:errors.append(exc)
        t=threading.Thread(target=worker);t.start()
        try:
            deadline=time.monotonic()+2
            while not peer.received and time.monotonic()<deadline:time.sleep(.005)
            assert peer.received
            other=svc.manifest_phase_runtime()
            head=store.head_sequence()
            with pytest.raises(ManifestDenied,match="WORKER_ACTIVE"):
                other.recover(gid,actor=GOV,command_id="active-recovery")
            assert store.head_sequence()==head
            other.pause(gid,actor=GOV,command_id="operator-pause")
            t.join(2);assert not t.is_alive() and not errors
            assert results[0]["ending"]=="failed"
            s=store.require_state(sid);assert s["paused"] and s["liability"]=={"tokens":10,"cost_units":100}
            assert full_replay(store).aggregates[sid]==s
        finally:peer.close();t.join(2)

def failed_fixture(rt,store,gid,attempt_id,*,empty=False):
    from capt_runtime.aggregates.manifest_phase import project
    from test_manifest_phase_wire import chunks
    from test_manifest_probe_stream import Peer
    m=project(store.require_state(stream_id(gid)))
    peer=Peer([] if empty else [chunks(m,finish=None,usage=False,done=False)+b'data: {"error":{"code":502,"message":"synthetic provider error"}}\n\n'])
    try:return rt.execute_offline_fixture(gid,attempt_id,transport=peer.transport,actor=ACTOR,
                                          command_id="wire-"+attempt_id)
    finally:peer.close()

def test_finalizer_omission_and_complete_synthetic_lifecycle():
    with closing(EventStore(":memory:")) as store:
        svc,clock,i,g,opts=provision(store,finalizer=True);issue(svc,i,g,opts);rt=attach(svc,g,opts);gid=g["grantId"]
        with pytest.raises(ManifestDenied,match="OMISSION_PREDICATE"):
            rt.omit_finalizer(gid,"c2",actor=GOV,command_id="too-early")
        with pytest.raises(ManifestDenied,match="UNFINISHED"):
            rt.close_phase(gid,actor=GOV,command_id="too-early-close")
        rt.reserve(gid,"c1",actor=ACTOR,command_id="reserve1")
        assert failed_fixture(rt,store,gid,"c1")["ending"]=="failed"
        with pytest.raises(ManifestDenied,match="FINALIZER_NOT_REQUIRED"):
            rt.reserve(gid,"c2",actor=ACTOR,command_id="unneeded")
        rt.omit_finalizer(gid,"c2",actor=GOV,command_id="omit")
        rt.reserve(gid,"c3",actor=ACTOR,command_id="reserve3")
        assert failed_fixture(rt,store,gid,"c3")["ending"]=="failed"
        rt.close_phase(gid,actor=GOV,command_id="close")
        s=store.require_state(stream_id(gid))
        assert s["closed"]["ending"]=="complete"
        assert s["closed"]["logicalDispositions"]=={"c1":"failed","c2":"not_required","c3":"failed"}
        assert s["liability"]=={"tokens":20,"cost_units":200}
        with pytest.raises(ManifestDenied):rt.pause(gid,actor=GOV,command_id="after-close")
        assert full_replay(store).aggregates[stream_id(gid)]==s

def test_indeterminate_row_stop_releases_only_never_started_sibling():
    with closing(EventStore(":memory:")) as store:
        svc,clock,i,g,opts=provision(store,parallel=True);issue(svc,i,g,opts);rt=attach(svc,g,opts);gid=g["grantId"]
        rt.reserve(gid,"c1",actor=ACTOR,command_id="reserve1")
        rt.reserve(gid,"c2",actor=ACTOR,command_id="reserve2")
        with pytest.raises(ManifestDenied,match="ROW_STOP_PREDICATE"):
            rt.stop_row(gid,"r1",actor=GOV,command_id="premature")
        assert failed_fixture(rt,store,gid,"c1",empty=True)["ending"]=="indeterminate"
        rt.stop_row(gid,"r1",actor=GOV,command_id="stop-row")
        s=store.require_state(stream_id(gid))
        assert s["stoppedRows"]["r1"]["reason"]=="indeterminate"
        assert s["attempts"]["c2"]["state"]=="never_dispatched_proven" and s["liability"]=={"tokens":10,"cost_units":100}
        with pytest.raises(ManifestDenied):rt.reserve(gid,"c2-R1",actor=ACTOR,command_id="forbidden-reissue")
        rt.reserve(gid,"c3",actor=ACTOR,command_id="reserve3")
        failed_fixture(rt,store,gid,"c3")
        rt.close_phase(gid,actor=GOV,command_id="close")
        s=store.require_state(stream_id(gid));assert s["closed"]["ending"]=="halted"
        assert s["closed"]["logicalDispositions"]=={"c1":"indeterminate","c2":"not_sent_row_stopped","c3":"failed"}
        assert full_replay(store).aggregates[stream_id(gid)]==s

def test_exact_bounded_reissue_after_unstarted_release():
    with closing(EventStore(":memory:")) as store:
        svc,clock,i,g,opts=provision(store);issue(svc,i,g,opts);rt=attach(svc,g,opts);gid=g["grantId"];sid=stream_id(gid)
        rt.reserve(gid,"c1",actor=ACTOR,command_id="reserve-original")
        for aid in ("c1","c1-R1","c1-R2"):
            assert store.require_state(sid)["liability"]=={"tokens":10,"cost_units":100}
            rt.release_unstarted(gid,aid,actor=ACTOR,command_id="release-"+aid)
            s=store.require_state(sid)
            assert s["attempts"][aid]["state"]=="never_dispatched_proven"
            assert s["liability"]=={"tokens":0,"cost_units":0}
            with pytest.raises(ManifestDenied,match="UNSTARTED_REQUIRED"):
                rt.release_unstarted(gid,aid,actor=ACTOR,command_id="duplicate-"+aid)
            if aid!="c1-R2":
                nxt="c1-R1" if aid=="c1" else "c1-R2"
                clock[0]+=1
                rt.reserve(gid,nxt,actor=ACTOR,command_id="reserve-"+nxt)
        with pytest.raises(ManifestDenied):rt.reserve(gid,"c1-R3",actor=ACTOR,command_id="third-reissue")
        with pytest.raises(ManifestDenied,match="ROW_REISSUE_EXHAUSTED"):
            rt.reserve(gid,"c2",actor=ACTOR,command_id="later-wave-exhausted")
        rt.stop_row(gid,"r1",actor=GOV,command_id="stop-exhausted")
        assert store.require_state(sid)["stoppedRows"]["r1"]["reason"]=="reissue_exhausted"
        rt.reserve(gid,"c3",actor=ACTOR,command_id="reserve-next-row")
        rt.start(gid,"c3",actor=ACTOR,command_id="start-next")
        with pytest.raises(ManifestDenied,match="UNSTARTED_REQUIRED"):
            rt.release_unstarted(gid,"c3",actor=ACTOR,command_id="forged-zero-after-start")
        assert store.require_state(sid)["liability"]=={"tokens":10,"cost_units":100}
        rt.recover(gid,actor=GOV,command_id="recover")
        from capt_runtime.aggregates.manifest_phase import reduce_event
        historical=reduce_event(store.require_state(sid),{"eventType":"ManifestPhaseClosed","grantId":gid,"nowEpoch":clock[0]})
        assert historical["closed"]["logicalDispositions"]["c1"]=="never_dispatched_proven"
        rt.close_phase(gid,actor=GOV,command_id="phase-close")
        s=store.require_state(sid)
        assert s["closed"]["logicalDispositions"]=={"c1":"reissue_exhausted","c2":"not_sent_row_stopped","c3":"indeterminate"}
        assert s["attempts"]["c1-R2"]["state"]=="never_dispatched_proven"
        assert full_replay(store).aggregates[sid]==s

@pytest.mark.parametrize("denial",["expiry","revocation","pause"])
def test_denial_after_durable_start_before_first_pipe_write(denial,tmp_path):
    from test_manifest_probe_stream import Peer
    path=str(tmp_path/"prewrite.sqlite")
    state_key=os.urandom(32)
    with closing(EventStore(path,explicit_state_key=state_key)) as store:
        svc,clock,i,g,opts=provision(store);issue(svc,i,g,opts);rt=attach(svc,g,opts)
        gid=g["grantId"];sid=stream_id(gid)
        rt.reserve(gid,"c1",actor=ACTOR,command_id="reserve-c1")
        # Inject the actual authority change at the durable start boundary;
        # the ledger, signed grant and pipe are real scratch fixtures.
        apply=rt._apply
        def advance_after_commit(event,actor,command_id):
            result=apply(event,actor,command_id)
            if event["eventType"]=="ManifestPhaseStarted":
                assert store.require_state(sid)["attempts"]["c1"]["state"]=="started"
                if denial=="expiry":
                    clock[0]=EXPIRES
                elif denial=="revocation":
                    rev=dict(schemaVersion="1.0.0",revocationId="prewrite-revoke",
                             targetKind="grant",targetId=gid,reason="fixture",
                             revokedBy={"kind":GOV[0],"actorId":GOV[1]},
                             revokedAt=utc_timestamp(ISSUED))
                    svc.revoke(gid,rev,meta("prewrite-revoke",*GOV))
                else:
                    rt.pause(gid,actor=GOV,command_id="prewrite-pause")
            return result
        rt._apply=advance_after_commit
        peer=Peer([])
        try:
            receipt=rt.execute_offline_fixture(gid,"c1",transport=peer.transport,
                                               actor=ACTOR,command_id="denied-prewrite")
            assert receipt["ending"]=="indeterminate" and receipt["reason"]=="dispatch_fenced"
        finally:
            peer.close()
        assert not peer.received
        s=store.require_state(sid)
        assert s["attempts"]["c1"]["state"]=="indeterminate"
        assert s["liability"]=={"tokens":10,"cost_units":100}
        assert full_replay(store).aggregates[sid]==s
        head=store.head_sequence()
        with pytest.raises(ManifestDenied):
            rt.reserve(gid,"c1-R1",actor=ACTOR,command_id="denied-reissue")
        assert store.head_sequence()==head
    # Reopen the on-disk ledger with the same scratch state key. This is
    # persistence across a clean close/reopen, not crash or multi-UID proof.
    with closing(EventStore(path,explicit_state_key=state_key)) as reopened:
        assert reopened.head_sequence()==head
        assert reopened.require_state(sid)==s
        assert full_replay(reopened).aggregates[sid]==s


def test_exhaustion_fences_already_reserved_sibling_before_start():
    with closing(EventStore(":memory:")) as store:
        svc,clock,i,g,opts=provision(store,parallel=True);issue(svc,i,g,opts);rt=attach(svc,g,opts)
        gid=g["grantId"];sid=stream_id(gid)
        rt.reserve(gid,"c1",actor=ACTOR,command_id="reserve-c1")
        rt.reserve(gid,"c2",actor=ACTOR,command_id="reserve-c2")
        for aid in ("c1","c1-R1","c1-R2"):
            if aid!="c1":
                clock[0]+=1
                rt.reserve(gid,aid,actor=ACTOR,command_id="reserve-"+aid)
            rt.release_unstarted(gid,aid,actor=ACTOR,command_id="release-"+aid)
        head=store.head_sequence()
        with pytest.raises(ManifestDenied,match="ROW_REISSUE_EXHAUSTED"):
            rt.start(gid,"c2",actor=ACTOR,command_id="late-start")
        assert store.head_sequence()==head
        assert store.require_state(sid)["attempts"]["c2"]["state"]=="reserved"
        rt.stop_row(gid,"r1",actor=GOV,command_id="stop-exhausted")
        s=store.require_state(sid)
        assert s["attempts"]["c2"]["state"]=="never_dispatched_proven"
        assert s["liability"]=={"tokens":0,"cost_units":0}
        assert full_replay(store).aggregates[sid]==s


def test_reissue_window_fences_reserved_and_started_before_write():
    from capt_runtime.aggregates.manifest_phase import attempts,project,require_dispatch_row,row_stop_reason
    from dataclasses import replace
    from capt_runtime.manifest_execution_admission import REISSUE_WINDOW_SECONDS,evaluate_admission
    from capt_runtime.aggregates.manifest_phase import liability
    with closing(EventStore(":memory:")) as store:
        svc,clock,i,g,opts=provision(store,parallel=True);issue(svc,i,g,opts);rt=attach(svc,g,opts)
        gid=g["grantId"];sid=stream_id(gid)
        rt.reserve(gid,"c1",actor=ACTOR,command_id="reserve-c1")
        rt.release_unstarted(gid,"c1",actor=ACTOR,command_id="release-c1")
        clock[0]+=1
        rt.reserve(gid,"c1-R1",actor=ACTOR,command_id="reserve-reissue")
        s=store.require_state(sid);m=project(s);r=attempts(s)
        edge=ISSUED+REISSUE_WINDOW_SECONDS
        require_dispatch_row(s,m,r,"c1-R1",edge-1)
        assert row_stop_reason(m,r,"r1",edge)=="reissue_exhausted"
        # The original synthetic grant expires sooner than the 24h window.
        # Exercise pure admission under a longer synthetic grant, not an
        # actual extension of the signed fixture.
        long_manifest=replace(m,expires_at_epoch=edge+100)
        with pytest.raises(ManifestDenied,match="ROW_REISSUE_EXHAUSTED"):
            evaluate_admission(long_manifest,attempt_id="c2",now_epoch=edge,revoked=False,
                               attempts=r,omitted=frozenset(),stopped_rows=frozenset(),
                               liability=liability(m,r))
        with pytest.raises(ManifestDenied,match="ROW_REISSUE_EXHAUSTED"):
            require_dispatch_row(s,m,r,"c1-R1",edge)
        rt.start(gid,"c1-R1",actor=ACTOR,command_id="start-reissue")
        s=store.require_state(sid);r=attempts(s)
        require_dispatch_row(s,m,r,"c1-R1",edge-1)
        with pytest.raises(ManifestDenied,match="REISSUE_EXPIRED"):
            require_dispatch_row(s,m,r,"c1-R1",edge)


def test_recovery_preserves_durable_complete_candidate_for_local_validation(tmp_path):
    from capt_runtime.aggregates.manifest_phase import project,reduce_event
    from test_manifest_phase_wire import chunks
    from test_manifest_probe_stream import Peer
    path=str(tmp_path/"pending-complete.sqlite")
    key=os.urandom(32)
    with closing(EventStore(path,explicit_state_key=key)) as store:
        svc,clock,i,g,opts=provision(store);issue(svc,i,g,opts);rt=attach(svc,g,opts)
        gid=g["grantId"];sid=stream_id(gid)
        rt.reserve(gid,"c1",actor=ACTOR,command_id="reserve-complete")
        peer=Peer([chunks(project(store.require_state(sid)))])
        try:
            receipt=rt.execute_offline_fixture(gid,"c1",transport=peer.transport,
                                               actor=ACTOR,command_id="complete")
        finally:peer.close()
        assert receipt["ending"]=="wire_complete"
        rt.reserve(gid,"c3",actor=ACTOR,command_id="reserve-unsent")
        before=store.require_state(sid)
        # Old events retain their original replay semantics.
        historical=reduce_event(before,{"eventType":"ManifestPhaseRecovered",
                                         "grantId":gid,"nowEpoch":ISSUED+1})
        assert historical["attempts"]["c1"]["state"]=="indeterminate"
        verifier=svc._manifest_phase_verifier
    with closing(EventStore(path,explicit_state_key=key)) as store:
        svc=RuntimeService(store,manifest_phase_verifier=verifier,manifest_phase_commit=COMMIT,
                           manifest_phase_clock=lambda:ISSUED+1)
        rt=svc.manifest_phase_runtime()
        rt.recover(gid,actor=GOV,command_id="recover-pending")
        s=store.require_state(sid)
        assert s["paused"] and s["wireCandidates"]["c1"]==receipt
        assert s["attempts"]["c1"]==before["attempts"]["c1"]
        assert s["attempts"]["c1"]["state"]=="started"
        assert s["attempts"]["c3"]["state"]=="never_dispatched_proven"
        assert s["liability"]=={"tokens":10,"cost_units":100}
        assert full_replay(store).aggregates[sid]==s
        head=store.head_sequence()
        with pytest.raises(ManifestDenied,match="RECOVERED"):
            rt.recover(gid,actor=GOV,command_id="recover-again")
        with pytest.raises(ManifestDenied,match="OPEN_LIABILITY"):
            rt.close_phase(gid,actor=GOV,command_id="cannot-close-pending")
        with pytest.raises(ManifestDenied):
            rt.reserve(gid,"c1-R1",actor=ACTOR,command_id="cannot-retry-pending")
        assert store.head_sequence()==head


@pytest.mark.parametrize("valid", [True, False])
def test_durable_artifact_shape_is_rederived_not_a_settlement(valid,tmp_path):
    from capt_runtime.aggregates.manifest_phase import project, fixture_body
    from capt_runtime.manifest_phase_settlement import canonical_artifact
    from test_manifest_phase_wire import chunks
    from test_manifest_probe_stream import Peer
    path=str(tmp_path/"shape.sqlite");key=os.urandom(32)
    visible=json.dumps({"answers":{f"S{i}":i for i in range(1,9)},"notes":"synthetic"}) if valid else "not a JSON reply"
    with closing(EventStore(path,explicit_state_key=key)) as store:
        svc,clock,i,g,opts=provision(store);issue(svc,i,g,opts);rt=attach(svc,g,opts)
        gid=g["grantId"];sid=stream_id(gid)
        rt.reserve(gid,"c1",actor=ACTOR,command_id="reserve-shape")
        before=store.require_state(sid)
        peer=Peer([chunks(project(before),content=visible)])
        try:
            result=rt.execute_offline_fixture(gid,"c1",transport=peer.transport,actor=ACTOR,command_id="shape-wire")
            assert peer.received==[fixture_body(before,"c1")]
        finally:peer.close()
        assert result["ending"]=="wire_complete"
        s=store.require_state(sid);shape=s["artifactShapes"]["c1"]
        assert shape["status"]==("structural_valid" if valid else "structural_invalid")
        assert shape["artifactDigest"]==(digest(canonical_artifact(visible).encode()) if valid else None)
        assert shape["visibleDigest"]==result["visible_digest"]
        assert s["attempts"]["c1"]["state"]=="started"
        assert s["liability"]=={"tokens":10,"cost_units":100}
        head=store.head_sequence()
        with pytest.raises(ManifestDenied,match="SHAPE_STATE"):
            rt.inspect_artifact_shape(gid,"c1",actor=ACTOR,command_id="duplicate-shape")
        with pytest.raises(ManifestDenied,match="WAVE_ORDER"):
            rt.reserve(gid,"c2",actor=ACTOR,command_id="parent-not-settled")
        assert store.head_sequence()==head
        verifier=svc._manifest_phase_verifier
    with closing(EventStore(path,explicit_state_key=key)) as store:
        svc=RuntimeService(store,manifest_phase_verifier=verifier,manifest_phase_commit=COMMIT,
                           manifest_phase_clock=lambda:ISSUED+1)
        rt=svc.manifest_phase_runtime()
        rt.recover(gid,actor=GOV,command_id="recover-shape")
        recovered=store.require_state(sid)
        assert recovered["artifactShapes"]["c1"]==shape
        assert recovered["attempts"]["c1"]["state"]=="started"
        assert recovered["liability"]=={"tokens":10,"cost_units":100}
        assert full_replay(store).aggregates[sid]==recovered


@pytest.mark.parametrize("lineage_policy",[None,1])
def test_storage_rejects_forged_phase_projection_atomically(lineage_policy):
    from capt_runtime import commands
    from capt_runtime.aggregates.manifest_phase import KIND_STREAM,reduce_event
    from capt_runtime.errors import IntegrityViolation
    from capt_runtime.store import AppendRequest
    with closing(EventStore(":memory:")) as store:
        svc,clock,i,g,opts=provision(store);issue(svc,i,g,opts);rt=attach(svc,g,opts)
        gid=g["grantId"];sid=stream_id(gid);before=store.require_state(sid)
        event=dict(eventType="ManifestPhaseReserved",grantId=gid,attemptId="c1",nowEpoch=clock[0],accountPolicy=2,generationPolicy=2)
        if lineage_policy is not None:event["lineagePolicy"]=lineage_policy
        stamp=utc_timestamp(clock[0])
        meta=commands.command("forged-phase","forged-phase",commands.fingerprint("manifest_phase_reserve",event),
                              "manhattan-offline-phase",ACTOR[1],ACTOR[0],stamp)
        env=commands.envelope("forged-phase-ev1",sid,event["eventType"],event,meta,stamp)
        nxt=reduce_event(before,event);nxt["liability"]={"tokens":0,"cost_units":0}
        seq=store.head_sequence();ver=store.aggregate_version(sid)
        with pytest.raises(IntegrityViolation,match="state does not follow event" if lineage_policy else "lineage policy required"):
            store.commit_command([AppendRequest(sid,KIND_STREAM,ver,env,nxt)],
                                 "forged-phase","fingerprint-forged-phase","forged-phase")
        assert store.head_sequence()==seq and store.aggregate_version(sid)==ver
        assert store.require_state(sid)==before
        rt.reserve(gid,"c1",actor=ACTOR,command_id="legitimate-phase")
        assert store.require_state(sid)["liability"]=={"tokens":10,"cost_units":100}
        assert full_replay(store).aggregates[sid]==store.require_state(sid)


def test_recovery_reconstructs_complete_wire_when_close_was_never_committed(tmp_path,monkeypatch):
    from capt_runtime.aggregates.manifest_phase import project
    from test_manifest_phase_wire import chunks
    from test_manifest_probe_stream import Peer
    path=str(tmp_path/"missing-close.sqlite");key=os.urandom(32)
    with closing(EventStore(path,explicit_state_key=key)) as store:
        svc,clock,i,g,opts=provision(store);issue(svc,i,g,opts);rt=attach(svc,g,opts)
        gid=g["grantId"];sid=stream_id(gid)
        rt.reserve(gid,"c1",actor=ACTOR,command_id="reserve-missing-close")
        peer=Peer([chunks(project(store.require_state(sid)),done=False)+b"data: [DO"])
        append=rt._apply
        def stop_before_close(event,actor,command_id):
            if event["eventType"]=="ManifestPhaseWireClosed":raise RuntimeError("synthetic interruption before close")
            return append(event,actor,command_id)
        monkeypatch.setattr(rt,"_apply",stop_before_close)
        try:
            with pytest.raises(RuntimeError,match="interruption before close"):
                rt.execute_offline_fixture(gid,"c1",transport=peer.transport,actor=ACTOR,command_id="interrupted")
        finally:peer.close()
        s=store.require_state(sid)
        assert "c1" not in s.get("wireCandidates",{})
        assert s["attempts"]["c1"]["state"]=="started" and s["liability"]=={"tokens":10,"cost_units":100}
        verifier=svc._manifest_phase_verifier
    with closing(EventStore(path,explicit_state_key=key)) as store:
        svc=RuntimeService(store,manifest_phase_verifier=verifier,manifest_phase_commit=COMMIT,
                           manifest_phase_clock=lambda:ISSUED+1)
        rt=svc.manifest_phase_runtime()
        rt.recover(gid,actor=GOV,command_id="recover-missing-close")
        s=store.require_state(sid)
        assert s["wireCandidates"]["c1"]["ending"]=="wire_complete"
        assert s["wireCandidates"]["c1"]["visible"]=="héllo"
        assert s["attempts"]["c1"]["state"]=="started"
        assert s["liability"]=={"tokens":10,"cost_units":100}
        assert full_replay(store).aggregates[sid]==s
        rt.inspect_artifact_shape(gid,"c1",actor=ACTOR,command_id="shape-after-recovery")
        assert full_replay(store).aggregates[sid]==store.require_state(sid)


def test_validator_event_requires_runtime_owned_observation():
    from capt_runtime.aggregates.manifest_phase import project
    from test_manifest_phase_wire import chunks
    from test_manifest_probe_stream import Peer
    with closing(EventStore(":memory:")) as store:
        svc,clock,i,g,opts=provision(store);issue(svc,i,g,opts);rt=attach(svc,g,opts)
        gid=g["grantId"];sid=stream_id(gid)
        rt.reserve(gid,"c1",actor=ACTOR,command_id="validation-reserve")
        visible=json.dumps({"answers":{f"S{i}":None for i in range(1,9)},"notes":"synthetic"})
        peer=Peer([chunks(project(store.require_state(sid)),content=visible)])
        try:rt.execute_offline_fixture(gid,"c1",transport=peer.transport,actor=ACTOR,command_id="validator-wire")
        finally:peer.close()
        before=store.require_state(sid);head=store.head_sequence()
        m=project(before)
        with pytest.raises(ManifestDenied,match="HOST_NOT_CONFIGURED"):
            rt.validate_artifact(gid,"c1",actor=ACTOR,command_id="no-host")
        with pytest.raises(ManifestDenied,match="VALIDATION_OWNER"):
            rt._apply(dict(eventType="ManifestPhaseValidationObserved",grantId=gid,attemptId="c1",
                           visibleDigest=digest(visible.encode()),validatorDigest=m.validator_hash,
                           tokenizerDigest=m.tokenizer_hash,status="tokenizer_fault",
                           artifactDigest=None,artifactTokens=None),ACTOR,"forged")
        from capt_runtime import commands
        from capt_runtime.aggregates.manifest_phase import KIND_STREAM,reduce_event
        from capt_runtime.errors import IntegrityViolation
        from capt_runtime.store import AppendRequest
        e=dict(eventType="ManifestPhaseValidationObserved",grantId=gid,attemptId="c1",nowEpoch=clock[0],
               visibleDigest=digest(visible.encode()),validatorDigest=m.validator_hash,
               tokenizerDigest=m.tokenizer_hash,status="tokenizer_fault",artifactDigest=None,artifactTokens=None)
        stamp=utc_timestamp(clock[0])
        meta=commands.command("forged-host-event","forged-host-event",commands.fingerprint("manifest_phase_observe",e),
                              "manhattan-offline-phase",ACTOR[1],ACTOR[0],stamp)
        env=commands.envelope("forged-host-event-ev1",sid,e["eventType"],e,meta,stamp)
        with pytest.raises(IntegrityViolation,match="trusted host owner"):
            store.commit_command([AppendRequest(sid,KIND_STREAM,store.aggregate_version(sid),env,reduce_event(before,e))],
                                 "forged-host-event","fingerprint-forged-host-event","forged-host-event")
        assert store.head_sequence()==head and store.require_state(sid)==before


def test_prepared_path_requires_configured_compiler_and_never_sends_without_receipt():
    from test_manifest_probe_stream import Peer
    with closing(EventStore(":memory:")) as store:
        svc,clock,i,g,opts=provision(store);issue(svc,i,g,opts);rt=attach(svc,g,opts)
        gid=g["grantId"];sid=stream_id(gid)
        rt.reserve(gid,"c1",actor=ACTOR,command_id="prepare-reserve")
        before=store.require_state(sid);head=store.head_sequence()
        with pytest.raises(ManifestDenied,match="PROMPT_HOST_NOT_CONFIGURED"):
            rt.prepare_prompt(gid,"c1",actor=ACTOR,command_id="no-compiler",
                              task_text="synthetic",covered=("S1","S3","S6","S8"))
        peer=Peer([])
        try:
            with pytest.raises(ManifestDenied,match="NOT_PREPARED"):
                rt.execute_prepared_offline_fixture(gid,"c1",transport=peer.transport,
                                                    actor=ACTOR,command_id="not-prepared")
        finally:peer.close()
        assert not peer.received
        assert store.head_sequence()==head and store.require_state(sid)==before


def test_complete_cutoff_stream_does_not_release_provider_hold():
    from capt_runtime.aggregates.manifest_phase import project
    from test_manifest_phase_wire import chunks
    from test_manifest_probe_stream import Peer
    with closing(EventStore(":memory:")) as store:
        svc,clock,i,g,opts=provision(store);issue(svc,i,g,opts);rt=attach(svc,g,opts)
        gid=g["grantId"];sid=stream_id(gid)
        rt.reserve(gid,"c1",actor=ACTOR,command_id="cutoff-reserve")
        peer=Peer([chunks(project(store.require_state(sid)),finish="length")])
        try:
            candidate=rt.execute_offline_fixture(gid,"c1",transport=peer.transport,actor=ACTOR,command_id="cutoff-wire")
        finally:peer.close()
        assert candidate["ending"]=="failed" and candidate["tokens"]==4 and candidate["cost_units"]==10
        s=store.require_state(sid)
        assert s["attempts"]["c1"]["reported_tokens"] is None and s["attempts"]["c1"]["reported_cost_units"] is None
        assert s["liability"]=={"tokens":10,"cost_units":100}
        assert full_replay(store).aggregates[sid]==s
