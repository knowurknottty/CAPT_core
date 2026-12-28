"""R6.4: independent scope and replay witnesses, no provider/network."""
import pytest
from contextlib import closing
from capt_runtime import commands
from capt_runtime.manifest_execution_contract import Liability, ManifestDenied
from capt_runtime.manifest_probe_runtime import STREAM
from capt_runtime.replay import full_replay
from capt_runtime.store import EventStore
from test_manifest_probe_authority import EXPIRES
from test_manifest_probe_runtime import Harness, EXEC, GOV, HUMAN, add_phase
from test_manifest_probe_stream import Peer, frame, scratch_key

@pytest.mark.parametrize("kind,code,expected", [
    ("authentication",401,"key_refusal"),
    ("payment_required",402,"balance_refusal"),
    ("invalid_request",400,"request_refusal"),
    (None,401,"key_refusal"),
    (None,402,"balance_refusal"),
    ("rate_limit_exceeded",429,None),
    ("content_policy_violation",403,None),
    ("provider_overloaded",503,None),
])
def test_j10_account_vs_phase_stop_and_ordinary_error(kind,code,expected):
    with closing(EventStore(":memory:")) as store:
        h=Harness(store,token_limit=2106200,cost_limit=4625215200)
        other=add_phase(h,namespace="-other")
        h.probes();h.reserve(4);h.reserve(5)
        h.runtime.reserve(other,"other-1",actor=EXEC,command_id="other-reserve")
        err={"code":code,"message":"untrusted diagnostic: do not classify by text"}
        if kind is not None: err["metadata"]={"error_type":kind}
        peer=Peer([frame({"error":err,"choices":[{"delta":{},"finish_reason":"error"}]})])
        try:
            r=h.runtime.execute_stream(h.key,"fixture-4",body=h.body(4),transport=peer.transport,
                                       actor=EXEC,command_id="r64-error")
            assert peer.received==[h.body(4)]
        finally: peer.close()
        assert r["ending"]=="indeterminate" and r["refusal"]==expected
        assert h.phase()["paused"] is (expected is not None)
        p=h.state()["phases"][other]
        account_stop=expected in {"key_refusal","balance_refusal"}
        assert p["paused"] is account_stop
        if account_stop:
            assert p["attempts"]["other-1"]["state"]=="reissue_exhausted"
            assert len(p["dispositions"])==99
            with pytest.raises(ManifestDenied,match="R0_ACCOUNT_FENCED"):
                add_phase(h,namespace="-late",same_ids=True)
        else:
            assert p["attempts"]["other-1"]["state"]=="reserved"
        if expected:
            assert h.phase()["attempts"]["fixture-5"]["state"]=="reissue_exhausted"
        else:
            assert h.phase()["attempts"]["fixture-5"]["state"]=="reserved"
        assert full_replay(store).aggregates[STREAM]==h.state()

def test_j9_idle_sweep_revocation_expiry_and_idempotence():
    with closing(EventStore(":memory:")) as store:
        h=Harness(store,token_limit=2106200,cost_limit=4625215200)
        second=add_phase(h,namespace="-second")
        h.reserve(1)
        h.runtime.reserve(second,"other-1",actor=EXEC,command_id="other")
        when="2026-09-28T03:00:20Z"
        obj={"schemaVersion":"1.0.0","revocationId":"idle-revoke","targetKind":"grant","targetId":h.key,
             "reason":"fixture revoke","revokedBy":{"actorId":"captain","kind":"human"},"revokedAt":when}
        meta=commands.command("idle","idle",commands.fingerprint("revoke",obj),"r0","captain","human",when)
        h.svc.revoke(h.key,obj,meta)
        with pytest.raises(ManifestDenied,match="R0_SWEEP_AUTHORITY"):
            h.runtime.reconcile_phase_ends(actor=EXEC,command_id="bad")
        assert h.runtime.reconcile_phase_ends(actor=GOV,command_id="tick")== (h.key,)
        assert h.phase()["pauseReason"]=="grant_revoked"
        assert h.runtime.reconcile_phase_ends(actor=GOV,command_id="tick-empty")==()
        h.now=EXPIRES
        assert h.runtime.reconcile_phase_ends(actor=GOV,command_id="later")==(second,)
        assert h.state()["phases"][second]["pauseReason"]=="grant_expired"
        assert h.liability()==Liability(0,0)
        assert full_replay(store).aggregates[STREAM]==h.state()

def test_j8_stale_reserved_recovery_cannot_release_started(monkeypatch):
    with closing(EventStore(":memory:")) as store:
        h=Harness(store);h.reserve(1)
        original=h.runtime._settle
        def race(*args,**kwargs):
            h.runtime.start(h.key,"fixture-1",body=h.body(1),actor=EXEC,command_id="racing-start")
            return original(*args,**kwargs)
        monkeypatch.setattr(h.runtime,"_settle",race)
        with pytest.raises(ManifestDenied,match="R0_RESERVED_PROOF"):
            h.runtime.recover_abandoned(h.key,"fixture-1",actor=GOV,command_id="stale")
        assert h.phase()["attempts"]["fixture-1"]["state"]=="started"
        assert h.liability()==Liability(3500,7686000)
        assert full_replay(store).aggregates[STREAM]==h.state()

@pytest.mark.parametrize("completion,details", [(0,None),(100,{"reasoning_tokens":100})])
def test_j13_visible_output_cannot_have_reported_zero_visible_tokens(completion,details):
    with closing(EventStore(":memory:")) as store:
        h=Harness(store);h.reserve(1)
        idn={"id":"j13","model":h.plan.model,"provider":h.plan.endpoint}
        usage={"prompt_tokens":100,"completion_tokens":completion,"total_tokens":100+completion,"cost":0}
        if details is not None: usage["completion_tokens_details"]=details
        peer=Peer([frame({**idn,"choices":[{"delta":{"content":"visible"},"finish_reason":"stop"}]})
                   +frame({**idn,"choices":[],"usage":usage})+b"data: [DONE]\n\n"])
        try:
            r=h.runtime.execute_stream(h.key,"fixture-1",body=h.body(1),transport=peer.transport,
                                       actor=EXEC,command_id="j13")
        finally: peer.close()
        assert r["ending"]=="valid" and not r["probePassed"] and r["reason"]=="usage_content_conflict"
        assert h.liability()==Liability(3500,7686000)
        assert full_replay(store).aggregates[STREAM]==h.state()

@pytest.mark.parametrize("full", [True,False])
def test_r10_full_usage_without_done(full):
    from test_manifest_probe_stream import stream, run
    with closing(EventStore(":memory:")) as store:
        h=Harness(store);h.reserve(1)
        r=run(h,[stream(h,done=False,usage=full)])
        assert r["ending"]==("valid" if full else "indeterminate")
        assert r["probePassed"] is full
        assert full_replay(store).aggregates[STREAM]==h.state()

def test_r10_conflicting_usage_below_cap_cannot_pass():
    from test_manifest_probe_stream import stream, run
    with closing(EventStore(":memory:")) as store:
        h=Harness(store);h.reserve(1)
        raw=stream(h,done=False)+frame({"choices":[],"usage":{"prompt_tokens":70,"completion_tokens":31,
                 "total_tokens":101,"cost":0.00000001}})
        r=run(h,[raw])
        assert r["ending"]=="indeterminate" and not r["probePassed"]
        assert h.liability()==Liability(3500,7686000)

def test_j17_false_error_is_malformed_not_provider_error():
    from test_manifest_probe_stream import run
    with closing(EventStore(":memory:")) as store:
        h=Harness(store);h.reserve(1)
        r=run(h,[frame({"error":False,"choices":[{"delta":{"content":"text"},"finish_reason":None}]})])
        assert r["reason"]=="wire_malformed" and r["ending"]=="indeterminate"
        assert h.liability()==Liability(3500,7686000)

def test_j3_input_cannot_be_charged_output_rate():
    from test_manifest_probe_stream import run
    with closing(EventStore(":memory:")) as store:
        h=Harness(store);h.reserve(1)
        idn={"id":"j3-exact","model":h.plan.model,"provider":h.plan.endpoint}
        raw=frame({**idn,"choices":[{"delta":{"content":"x"},"finish_reason":"stop"}]})
        # 70*549 + 1*2196 = 40,626 units; 155,916 is below the old all-output ceiling.
        raw+=frame({"choices":[],"usage":{"prompt_tokens":70,"completion_tokens":1,"total_tokens":71,"cost":0.0000155916}})
        raw+=b"data: [DONE]\n\n"
        r=run(h,[raw])
        assert r["ending"]=="valid" and not r["probePassed"] and r["reason"]=="price_overrun"
        assert r["reportedCostUnits"]==155916
        assert h.phase()["paused"] and full_replay(store).aggregates[STREAM]==h.state()
