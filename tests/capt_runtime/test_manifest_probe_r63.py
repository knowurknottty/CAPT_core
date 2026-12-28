"""R6 J3/J4/J5/J6/J7/J11 witnesses; scratch RuntimeService, no provider."""
import pytest
from capt_runtime import commands
from capt_runtime.manifest_execution_contract import Liability, ManifestDenied
from capt_runtime.manifest_probe_runtime import STREAM
from capt_runtime.manifest_probe_authority import verify_manifest
from capt_runtime.replay import full_replay
from capt_runtime.store import EventStore
from test_manifest_probe_runtime import Harness, EXEC, GOV, HUMAN
from test_manifest_probe_authority import fixture, issue, COMMIT, ISSUED, sources
from test_manifest_probe_stream import frame, stream, run, scratch_key, Peer

def test_j3_rate_over_cap_under_reservation_stops_burst():
    store=EventStore(":memory:")
    try:
        h=Harness(store);h.probes();h.reserve(4)
        raw=stream(h,cost=0.00076)
        peer=Peer([raw])
        try:
            r=h.runtime.execute_stream(h.key,"fixture-4",body=h.body(4),transport=peer.transport,
                                       actor=EXEC,command_id="j3")
        finally: peer.close()
        assert r["ending"]=="valid" and not r["probePassed"] and r["reason"]=="price_overrun"
        assert r["reportedCostUnits"]==7600000
        assert h.phase()["paused"] and not h.phase()["overrun"]
        assert h.phase()["dispositions"]["fixture-5"]=="not_sent_phase_ended"
        with pytest.raises(ManifestDenied,match="PROBE_STOPPED"): h.reserve(5)
        assert full_replay(store).aggregates[STREAM]==h.state()
    finally: store.close()

@pytest.mark.parametrize("representation",[{"reasoning_content":"thought"},{"reasoning_details":[{"type":"reasoning.text","text":"thought"}]}])
def test_j5_reasoning_alternate_counts_for_error(representation):
    store=EventStore(":memory:")
    try:
        h=Harness(store);h.reserve(1)
        raw=frame({"choices":[{"delta":representation,"finish_reason":None}]})+frame({"error":{"code":502}})
        r=run(h,[raw]);assert r["ending"]=="failed" and not r["probePassed"]
        assert h.liability()==Liability(3500,7686000)
    finally: store.close()

@pytest.mark.parametrize("finish,tokens,expected,reason", [("stop",0,"valid","zero_usage"),("content_filter",100,"failed","provider_cutoff")])
def test_j6_j7_zero_usage_or_early_provider_cutoff(finish,tokens,expected,reason):
    store=EventStore(":memory:")
    try:
        h=Harness(store);h.reserve(1)
        identity={"id":"j6-j7","model":h.plan.model,"provider":h.plan.endpoint}
        raw=frame({**identity,"choices":[{"delta":{},"finish_reason":finish}]})
        raw+=frame({"choices":[],"usage":{"prompt_tokens":tokens,"completion_tokens":0,
                                          "total_tokens":tokens,"cost":0}})
        raw+=b"data: [DONE]\n\n"
        r=run(h,[raw]);assert r["ending"]==expected and r["reason"]==reason and not r["probePassed"]
        if tokens==0: assert h.liability()==Liability(3500,7686000)
    finally: store.close()

def test_j4_aliases_and_timeout_bound_to_approval():
    store=EventStore(":memory:")
    try:
        names=("fixture/model","fixture/model-dated")
        c,p,s=sources()
        svc,request,g,inputs=fixture(store,(c.replace(b",Fixture,",b",Fixture Inference,"),p,s),
                                  provider_name="Fixture Inference",accepted_model_names=names,deadline_ceiling_seconds=15017)
        issue(svc,request,g,inputs)
        rt=svc.offline_probe_runtime(running_commit=COMMIT,clock=lambda:ISSUED)
        rt.open_account(account_id=inputs["account_identity"],token_limit=1053100,cost_limit=2312607600,
                        actor=GOV,command_id="j4-account")
        args={k:inputs[k] for k in ("call_bytes","prompt_bytes","settings_bytes","model_key","provider_name",
                                   "expected_precision","accepted_model_names","deadline_ceiling_seconds")}
        wrong=dict(args,accepted_model_names=("fixture/model","fixture/other"))
        with pytest.raises(ManifestDenied,match="R0_MANIFEST_SOURCE_OR_CONTEXT_MISMATCH"):
            rt.attach(grant_id=g["grantId"],manifest_raw=inputs["manifest_raw"],actor_id=EXEC[1],actor=GOV,
                      command_id="j4-wrong",**wrong)
        with pytest.raises(ManifestDenied,match="R0_MANIFEST_SOURCE_OR_CONTEXT_MISMATCH"):
            rt.attach(grant_id=g["grantId"],manifest_raw=inputs["manifest_raw"],actor_id=EXEC[1],actor=GOV,
                      command_id="j4-time",**dict(args,deadline_ceiling_seconds=10800))
        rt.attach(grant_id=g["grantId"],manifest_raw=inputs["manifest_raw"],actor_id=EXEC[1],actor=GOV,
                  command_id="j4-attach",**args)
        from capt_runtime.manifest_route_probe import compile_probe_plan
        from capt_runtime.manifest_execution_contract import digest
        plan=compile_probe_plan(**args,expected_call_hash=digest(args["call_bytes"]),
                    expected_prompt_hash=digest(args["prompt_bytes"]),expected_settings_hash=digest(args["settings_bytes"]))
        c=plan.calls["fixture-1"]
        assert plan.deadline_ceiling_seconds==15017 and c.execution_seconds==80
        rt.reserve(g["grantId"],c.invocation_id,actor=EXEC,command_id="j4-reserve")
        raw=frame({"id":"alias","model":"fixture/model-dated","provider":"Fixture Inference","choices":[{"delta":{},"finish_reason":"stop"}]})
        raw+=frame({"choices":[],"usage":{"prompt_tokens":70,"completion_tokens":30,"total_tokens":100,"cost":0.00000001}})
        raw+=b"data: [DONE]\n\n"
        peer=Peer([raw])
        try:
            r=rt.execute_stream(g["grantId"],c.invocation_id,body=c.request_bytes,transport=peer.transport,actor=EXEC,command_id="j4")
            assert r["probePassed"] and peer.received==[c.request_bytes]
        finally: peer.close()
        assert full_replay(store).aggregates[STREAM]==store.require_state(STREAM)
    finally: store.close()

def test_j11_offline_outbox_never_delivers_even_legacy_pending_rows():
    store=EventStore(":memory:")
    try:
        h=Harness(store);received=[]
        store.subscribe(received.append)
        h.reserve(1);assert h.run(1)["probePassed"]
        with store.transaction() as conn:
            rows=conn.execute("SELECT event_id,global_sequence FROM events WHERE stream_id=?",(STREAM,)).fetchall()
            assert rows
            assert conn.execute("SELECT count(*) FROM outbox o JOIN events e ON o.event_id=e.event_id WHERE e.stream_id=?",(STREAM,)).fetchone()[0]==0
            # Simulate a legacy pending outbox row without modifying event evidence.
            conn.execute("INSERT INTO outbox(event_id,global_sequence,status,attempts) VALUES(?,?,'pending',0)",tuple(rows[0]))
        when="2026-09-28T03:00:20Z"
        obj={"schemaVersion":"1.0.0","revocationId":"revoke-j11","targetKind":"grant","targetId":h.key,
             "reason":"fixture revoke","revokedBy":{"actorId":"captain","kind":"human"},"revokedAt":when}
        meta=commands.command("j11-revoke","j11-revoke",commands.fingerprint("revoke",obj),"r0","captain","human",when)
        h.svc.revoke(h.key,obj,meta)
        assert received and all(e["streamId"]!=STREAM for e in received)
        assert any(e["eventType"]=="CapabilityGrantRevoked" for e in received)
        assert rows[0]["event_id"] not in store.pending_outbox()
        assert full_replay(store).aggregates[STREAM]==h.state()
    finally: store.close()

def test_j8_all_reserved_burst_released_on_pause():
    store=EventStore(":memory:")
    try:
        h=Harness(store);h.probes()
        for n in range(4,100): h.reserve(n)
        h.runtime.pause(h.key,actor=HUMAN,command_id="j8-pause")
        p=h.phase()
        assert len(p["dispositions"])==99
        assert all(p["dispositions"][f"fixture-{n}"]=="reissue_exhausted" for n in range(4,100))
        assert all(p["attempts"][f"fixture-{n}"]["receipt"]["reason"]=="reserved_without_start" for n in range(4,100))
        assert h.liability()==Liability(300,300) and h.count=={1:1,2:1,3:1}
        assert full_replay(store).aggregates[STREAM]==h.state()
    finally: store.close()

def test_j9_observed_expiry_ends_unreserved_and_reserved_calls():
    from test_manifest_probe_authority import EXPIRES
    store=EventStore(":memory:")
    try:
        h=Harness(store);h.reserve(1)
        with pytest.raises(ManifestDenied,match="R0_STOP_EVIDENCE"):
            h.runtime.observe_phase_end(h.key,actor=EXEC,command_id="j9-early")
        h.now=EXPIRES
        h.runtime.observe_phase_end(h.key,actor=EXEC,command_id="j9-expired")
        p=h.phase()
        assert len(p["dispositions"])==99 and p["dispositions"]["fixture-1"]=="reissue_exhausted"
        assert all(p["dispositions"][f"fixture-{n}"]=="not_sent_phase_ended" for n in range(2,100))
        assert h.liability()==Liability(0,0)
        assert full_replay(store).aggregates[STREAM]==h.state()
    finally: store.close()

def test_j12_revoke_after_send_retains_valid_receipt_and_closes_unsent():
    store=EventStore(":memory:")
    try:
        h=Harness(store);h.reserve(1)
        received=[]
        store.subscribe(received.append)
        def chunks():
            yield frame({"choices":[{"delta":{"content":"first"},"finish_reason":None}]})
            when="2026-09-28T03:00:20Z"
            obj={"schemaVersion":"1.0.0","revocationId":"revoke-j12","targetKind":"grant","targetId":h.key,
                 "reason":"fixture revoke","revokedBy":{"actorId":"captain","kind":"human"},"revokedAt":when}
            meta=commands.command("j12-revoke","j12-revoke",commands.fingerprint("revoke",obj),"r0","captain","human",when)
            h.svc.revoke(h.key,obj,meta)
            yield stream(h)
        peer=Peer(chunks())
        try:
            r=h.runtime.execute_stream(h.key,"fixture-1",body=h.body(1),transport=peer.transport,actor=EXEC,command_id="j12")
            assert peer.received==[h.body(1)]
        finally: peer.close()
        assert r["ending"]=="valid" and r["probePassed"]
        assert r["grantStateAtSettlement"]=="revoked" and r["grantVersionAtSettlement"]>=2
        p=h.phase()
        assert p["paused"] and p["pauseReason"]=="grant_revoked" and len(p["dispositions"])==99
        assert all(p["dispositions"][f"fixture-{n}"]=="not_sent_phase_ended" for n in range(2,100))
        assert all(e["streamId"]!=STREAM for e in received)
        assert full_replay(store).aggregates[STREAM]==h.state()
    finally: store.close()
