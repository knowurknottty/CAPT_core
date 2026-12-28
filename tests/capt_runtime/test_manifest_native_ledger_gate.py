"""Reducer-only v2 integration fixtures; no authority, socket or live attach."""
import base64
import json
from types import SimpleNamespace

import pytest

from capt_runtime.aggregates.offline_probe import reduce_event, phase_liability
from capt_runtime.manifest_execution_contract import ManifestDenied, digest
from capt_runtime.manifest_prompt_counts import build_count_binding
from capt_runtime.manifest_provider_authority import provider_manifest_bytes
from capt_runtime.manifest_provider_transport import provider_request_header, provider_lookup_header
from capt_runtime.offline_probe_sse import decision
from test_manifest_prompt_counts import fixture, raw
from test_manifest_probe_stream import stream


@pytest.fixture
def run():
    rows, plans, policies = fixture()
    plan=plans["FIX"]
    body=raw(rows)
    binding=build_count_binding(body,expected_digest=digest(body),plans=plans,policies=policies,model_key="FIX")
    account="fixture-account"
    credential=digest(b"fixture-credential")
    manifest=provider_manifest_bytes(plan,approval_key_digest=digest(b"fixture-public"),
        count_binding=binding,manifest_id="fixture-v2",code_commit="a"*40,credential_identity=credential,
        account_identity=account,expires_at_epoch=10000,max_open=96)
    # Intentionally synthetic prior snapshot: v2 live attach remains refused.
    # Actual reducer transitions below exercise the new ledger policy without
    # pretending that a grant or authenticated transport has been established.
    s={"accounts":{account:{"tokenLimit":10**9,"costLimit":10**15,"providerBound":True}},
       "phases":{"fixture":{"manifestRaw":manifest.decode(),"accountId":account,"actorId":"fixture-exec",
                 "attempts":{},"dispositions":{},"lastEpoch":100,"paused":False,"overrun":False,
                 "pauseReason":None}}}
    def event(kind,now=100,i="fixture-1",**fields):
        nonlocal s
        s=reduce_event(s,{"eventType":kind,"grantId":"fixture","attemptId":i,"nowEpoch":now,**fields})
        return s["phases"]["fixture"]
    def obs(kind,now=100,**fields):
        return event("OfflineProbeHTTPObservation",now,observation=kind,**fields)
    def phase():
        return s["phases"]["fixture"]
    call=plan.calls["fixture-1"]
    actor_fields={"accountIdentity":account,"credentialIdentity":credential}
    peer={"tlsPeerDigest":digest(b"fixture-peer"),"tlsVersion":"TLSv1.3","tlsHost":"openrouter.ai"}
    event("OfflineProbeReserved")
    event("OfflineProbeStarted",requestDigest=call.request_hash,streamMode="provider_https_v1")
    obs("request",requestDigest=call.request_hash,requestBytes=len(call.request_bytes),
        publicHeaderDigest=digest(provider_request_header(len(call.request_bytes))),**actor_fields,**peer)
    obs("head",status=200,generationId="gen-fixture-001",contentType="text/event-stream",
        observedEpoch=100,framingValid=True)
    raw_stream=stream(SimpleNamespace(plan=plan))
    event("OfflineProbeWireChunk",sequence=1,dataBase64=base64.b64encode(raw_stream).decode())
    outcome,tokens,cost,evidence,reason=decision(phase()["attempts"]["fixture-1"]["wire"],json.loads(manifest),call)
    assert outcome=="passed"
    event("OfflineProbeSettled",outcome=outcome,reportedTokens=tokens,reportedCostUnits=cost,
          evidenceDigest=evidence,reason=reason)
    def lookup_start(now,sequence):
        generation="gen-fixture-001"
        return obs("lookup_start",now,lookupSequence=sequence,lookupRequestDigest=digest(generation.encode()),
                   publicHeaderDigest=digest(provider_lookup_header(generation)),**actor_fields,**peer)
    def lookup_result(now,sequence,**override):
        data={"id":"gen-fixture-001","model":plan.model,"provider_name":"Fixture",
              "native_tokens_prompt":71,"native_tokens_completion":29,"tokens_prompt":9000,
              "tokens_completion":9000,"total_cost":0.00000001001}
        data.update(override)
        return obs("lookup_result",now,lookupSequence=sequence,lookupStatus=200,bodyComplete=True,
                   dataBase64=base64.b64encode(json.dumps({"data":data}).encode()).decode())
    return phase,event,obs,lookup_start,lookup_result,call


def test_gate_holds_until_complete_then_native_pass(run):
    phase,event,obs,start,result,call=run
    a=phase()["attempts"]["fixture-1"]
    assert a["receipt"]["ending"]=="valid" and not a["receipt"]["probePassed"]
    assert phase_liability(phase()).tokens==call.token_limit
    with pytest.raises(ManifestDenied,match="PROBE_GATE"):
        event("OfflineProbeReserved",i="fixture-2")
    start(100,1)
    result(101,1,native_tokens_completion=None)
    with pytest.raises(ManifestDenied,match="PROBE_GATE"):
        event("OfflineProbeReserved",101,i="fixture-2")
    with pytest.raises(ManifestDenied,match="J13_RECORD_LOOKUP_NOT_DUE"):
        start(104,2)
    start(105,2)
    result(106,2)
    a=phase()["attempts"]["fixture-1"]
    assert a["receipt"]["ending"]=="valid" and a["receipt"]["probePassed"]
    assert phase_liability(phase()).tokens==101
    assert not phase()["paused"]
    event("OfflineProbeReserved",106,i="fixture-2")


def test_timeout_fails_gate_without_changing_scientific_ending(run):
    phase,event,obs,start,result,call=run
    start(699,1)
    obs("expire",700)
    assert phase()["paused"] and phase()["dispositions"]["fixture-2"]=="not_sent_gate_failed"
    result(701,1)
    a=phase()["attempts"]["fixture-1"]
    assert a["receipt"]["ending"]=="valid" and not a["receipt"]["probePassed"]
    assert a["http"]["nativeRecordWait"]["outcome"]=="missing"
    assert phase_liability(phase()).tokens==call.token_limit


def test_wrong_route_and_overhead_are_gate_failures(run):
    phase,event,obs,start,result,call=run
    start(100,1)
    result(101,1,provider_name="Wrong")
    assert phase()["paused"]
    assert phase()["attempts"]["fixture-1"]["receipt"]["ending"]=="valid"
    assert phase()["dispositions"]["fixture-2"]=="not_sent_gate_failed"


def test_native_record_census_preserves_unknown_and_partial(run):
    from capt_runtime.aggregates.offline_probe import native_record_completion_report, provider_receipt
    phase,event,obs,start,result,call=run
    p=phase()
    assert provider_receipt(p,"fixture-1")["status"]=="pending"
    before=native_record_completion_report(p)
    assert before["expectedCalls"]==99 and before["counts"]["pending"]==99
    assert not before["allNativeRecordChecksPassed"]
    start(100,1)
    result(101,1)
    p=phase()
    assert provider_receipt(p,"fixture-1")["status"]=="recorded"
    after=native_record_completion_report(p)
    assert after["counts"]["passed"]==1 and after["counts"]["pending"]==98
    assert not after["allNativeRecordChecksPassed"]
    assert after["rows"][3]["role"]=="burst-long"
    assert [r["invocationId"] for r in after["rows"]]==[f"fixture-{i}" for i in range(1,100)]


def test_native_record_census_missing_and_not_sent(run):
    from capt_runtime.aggregates.offline_probe import native_record_completion_report, provider_receipt
    phase,event,obs,start,result,call=run
    obs("expire",700)
    p=phase()
    report=native_record_completion_report(p)
    assert report["counts"]=={"pending":0,"passed":0,"failed":0,"missing":1,"not_qualified":98}
    assert not report["allNativeRecordChecksPassed"]
    reply=provider_receipt(p,"fixture-1")
    assert reply["status"]=="recorded" and reply["disposition"]=="valid"
    assert not reply["receipt"]["probePassed"]
    reply["receipt"]["probePassed"]=True
    assert not p["attempts"]["fixture-1"]["receipt"]["probePassed"]


def test_burst_receipt_never_final_while_native_pending(run):
    # Pure projection regression with the actual reducer-produced pending
    # receipt and a burst ID. No simulated host or transport claim.
    from copy import deepcopy
    from capt_runtime.aggregates.offline_probe import provider_receipt
    phase,*_=run
    p=deepcopy(phase())
    burst=p["attempts"].pop("fixture-1")
    burst["receipt"]["attemptId"]="fixture-4"
    p["attempts"]["fixture-4"]=burst
    p["dispositions"]["fixture-4"]=p["dispositions"].pop("fixture-1")
    assert provider_receipt(p,"fixture-4")["status"]=="pending"
    assert provider_receipt(p,"fixture-4")["disposition"]=="valid"


def test_native_record_census_requires_every_call_and_no_overrun(run):
    # Unit exercise of the projection's positive branch, not a claim that
    # 99 actual calls or records were executed in this test.
    from copy import deepcopy
    from capt_runtime.aggregates.offline_probe import native_record_completion_report
    phase,event,obs,start,result,call=run
    start(100,1)
    result(101,1)
    p=deepcopy(phase())
    exemplar=p["attempts"]["fixture-1"]
    for i in range(2,100):
        key=f"fixture-{i}"
        a=deepcopy(exemplar)
        a["receipt"]["attemptId"]=key
        p["attempts"][key]=a
        p["dispositions"][key]="valid"
    assert native_record_completion_report(p)["allNativeRecordChecksPassed"]
    p["overrun"]=True
    assert not native_record_completion_report(p)["allNativeRecordChecksPassed"]
    p["overrun"]=False
    del p["attempts"]["fixture-99"]
    assert not native_record_completion_report(p)["allNativeRecordChecksPassed"]
    p["attempts"]["not-in-manifest"]=exemplar
    with pytest.raises(ManifestDenied, match="J13_COUNT_COVERAGE"):
        native_record_completion_report(p)
