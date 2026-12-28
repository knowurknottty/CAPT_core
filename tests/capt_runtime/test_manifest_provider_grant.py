"""Actual scratch approval/grant transfer; no provider request or installed host."""
import base64
from contextlib import closing
import os

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from capt_runtime.aggregates import CapabilityAggregate,HumanApprovalAggregate
from capt_runtime.errors import AuthorityViolation
from capt_runtime.manifest_execution_contract import ManifestDenied,digest
from capt_runtime.manifest_external_approval import ApprovalContext,ApprovalVerifier,approval_message
from capt_runtime.manifest_probe_authority import PROVIDER_CAPABILITY
from capt_runtime.manifest_provider_authority import provider_manifest_bytes,provider_commitment,provider_proof_commitment,OPERATION,SCOPE,CONDITIONS
from capt_runtime.manifest_route_probe import compile_probe_plan
from capt_runtime.replay import full_replay
from capt_runtime.services import RuntimeService
from capt_runtime.store import EventStore
from test_human_approval_capability_binding import intent,policy,grant,meta,grant_meta
from test_manifest_probe_authority import COMMIT,ISSUED,EXPIRES
from test_manifest_route_probe import sources


def provision(store):
    c,p,s=sources()
    plan=compile_probe_plan(call_bytes=c,prompt_bytes=p,settings_bytes=s,expected_call_hash=digest(c),
        expected_prompt_hash=digest(p),expected_settings_hash=digest(s),model_key="FIX",provider_name="Fixture",expected_precision="fp8")
    key=Ed25519PrivateKey.generate()
    pub=key.public_key().public_bytes_raw()
    context=dict(manifest_id="provider-fixture",code_commit=COMMIT,credential_identity=digest(b"fake-key"),
                 account_identity="fixture-account",expires_at_epoch=EXPIRES,max_open=96)
    raw=provider_manifest_bytes(plan,approval_key_digest=digest(pub),**context)
    i,pd,g=intent(),policy(),grant()
    signed=ApprovalContext("R0",context["manifest_id"],raw,COMMIT,g["grantId"],"exec-cvw",
                context["account_identity"],context["credential_identity"],ISSUED,EXPIRES)
    sig=base64.b64encode(key.sign(approval_message(signed,operator_public_key=pub))).decode()
    bindings=[provider_commitment(raw,context["manifest_id"]),provider_proof_commitment(sig,g["grantId"])]
    i.update(requestedCapability=PROVIDER_CAPABILITY,scope=SCOPE,operations=[OPERATION],
             capabilityConditions=CONDITIONS,capabilityMaxUses=99,externalCommitments=bindings)
    pd.update(requestedScope=SCOPE,requestedOperations=[OPERATION],conditions=CONDITIONS,externalCommitments=bindings)
    g.update(capabilityId=PROVIDER_CAPABILITY,scope=SCOPE,operations=[OPERATION],conditions=CONDITIONS,maxUses=99,
             externalCommitments=bindings,validFrom=g["issuedAt"])
    verifier=ApprovalVerifier(trusted_public_key=pub,expected_key_digest=digest(pub))
    svc=RuntimeService(store,provider_approval_verifier=verifier,provider_running_commit=COMMIT,provider_clock=lambda:ISSUED)
    svc.create_mission_with_approval(i,meta("create-provider","human","captain"))
    svc.submit_human_approval_decision({"schemaVersion":"1.0.0","requestId":i["requestId"],"decision":"approve",
        "operatorId":"captain","decidedAt":"2026-09-28T03:00:05Z","note":"Synthetic only",
        "idempotencyKey":"provider-fixture-approval","correlationId":i["correlationId"],"sessionId":"fixture"},
        meta("decide-provider","human","captain"),now="2026-09-28T03:00:05Z")
    svc.evaluate_policy(pd,meta("policy-provider","governance_kernel","gov-1"))
    opts=dict(use_id="fixture-use",manifest_raw=raw,signature_b64=sig,call_bytes=c,prompt_bytes=p,settings_bytes=s,
              model_key="FIX",provider_name="Fixture",expected_precision="fp8")
    return svc,i,g,opts


@pytest.fixture(autouse=True)
def scratch_key(monkeypatch):
    monkeypatch.setenv("CAPT_STATE_KEY_B64",base64.b64encode(os.urandom(32)).decode())


def test_real_atomic_specialized_transfer_then_offline_denial():
    with closing(EventStore(":memory:")) as store:
        svc,i,g,opts=provision(store)
        metadata=grant_meta("provider-grant",g,"fixture-use")
        head=store.head_sequence()
        with pytest.raises(ManifestDenied,match="R0_PROVIDER_HOST_NOT_CONFIGURED"):
            RuntimeService(store).issue_provider_probe_grant(i["requestId"],g,metadata,**opts)
        with pytest.raises(AuthorityViolation):
            svc.issue_grant_from_human_approval(i["requestId"],g,metadata,use_id="fixture-use")
        with pytest.raises(ManifestDenied,match="R0_PROVIDER_APPROVAL_BINDING"):
            svc.issue_provider_probe_grant(i["requestId"],g,metadata,**(opts|{"signature_b64":base64.b64encode(bytes(64)).decode()}))
        assert store.head_sequence()==head
        assert store.require_state(HumanApprovalAggregate.stream_id(i["requestId"]))["state"]=="approved"
        r=svc.issue_provider_probe_grant(i["requestId"],g,metadata,**opts)
        assert r["approvalState"]=="consumed" and r["grantState"]=="granted"
        assert svc.issue_provider_probe_grant(i["requestId"],g,metadata,**opts)["status"]=="idempotent"
        cap=store.require_state(CapabilityAggregate.stream_id(g["grantId"]))
        assert cap["capabilityId"]==PROVIDER_CAPABILITY and cap["lease"] is None
        assert cap["externalCommitments"][1]==provider_proof_commitment(opts["signature_b64"],g["grantId"])
        assert full_replay(store).aggregates[CapabilityAggregate.stream_id(g["grantId"])]==cap
        # Offline attach must reject provider manifest even with this actual valid grant.
        rt=svc.offline_probe_runtime(running_commit=COMMIT,clock=lambda:ISSUED)
        with pytest.raises(ManifestDenied):
            rt.attach(grant_id=g["grantId"],manifest_raw=opts["manifest_raw"],actor_id="exec-cvw",
                actor=("governance_kernel","gov-1"),command_id="must-deny",
                **{k:opts[k] for k in ("call_bytes","prompt_bytes","settings_bytes","model_key","provider_name","expected_precision")})


def test_provider_attach_reserve_replay_and_no_fixture_callback():
    from capt_runtime.aggregates.offline_probe import STREAM,project
    with closing(EventStore(":memory:")) as store:
        svc,i,g,opts=provision(store)
        svc.issue_provider_probe_grant(i["requestId"],g,grant_meta("provider-grant",g,"fixture-use"),**opts)
        rt=svc.provider_probe_runtime()
        gov=("governance_kernel","gov-1"); actor=("execution_plane","exec-cvw")
        m,plan=project(opts["manifest_raw"].decode())
        rt.open_account(account_id=m["account_identity"],token_limit=10**9,cost_limit=10**15,actor=gov,command_id="provider-account")
        inputs={k:opts[k] for k in ("manifest_raw","signature_b64","call_bytes","prompt_bytes","settings_bytes","model_key","provider_name","expected_precision")}
        with pytest.raises(ManifestDenied):
            rt.attach(grant_id=g["grantId"],actor_id=actor[1],actor=gov,command_id="bad-attach",
                      **(inputs|{"signature_b64":base64.b64encode(bytes(64)).decode()}))
        rt.attach(grant_id=g["grantId"],actor_id=actor[1],actor=gov,command_id="provider-attach",**inputs)
        call_id=next(iter(plan.calls))
        rt.reserve(g["grantId"],call_id,actor=actor,command_id="provider-reserve")
        state=store.require_state(STREAM)
        assert state["phases"][g["grantId"]]["attempts"][call_id]["state"]=="reserved"
        assert full_replay(store).aggregates[STREAM]==state
        head=store.head_sequence()
        callbacks=[]
        with pytest.raises(ManifestDenied,match="R0_PROVIDER_TRANSPORT_NOT_ENABLED"):
            rt.execute(g["grantId"],call_id,body=b"wrong",provider=lambda *a,**k:callbacks.append(1),
                       actor=actor,command_id="callback")
        assert not callbacks and store.head_sequence()==head
        # An otherwise configured process with the wrong pinned operator key
        # must not attach or reserve even though ledger replay is valid.
        evil=Ed25519PrivateKey.generate().public_key().public_bytes_raw()
        wrong=RuntimeService(store,provider_approval_verifier=ApprovalVerifier(trusted_public_key=evil,expected_key_digest=digest(evil)),
            provider_running_commit=COMMIT,provider_clock=lambda:ISSUED).provider_probe_runtime()
        with pytest.raises(ManifestDenied,match="R0_PROVIDER_APPROVAL_KEY"):
            wrong.reserve(g["grantId"],call_id,actor=actor,command_id="forged-host")
        assert store.head_sequence()==head


def test_provider_cannot_attach_offline_budget():
    from capt_runtime.aggregates.offline_probe import STREAM
    with closing(EventStore(":memory:")) as store:
        svc,i,g,opts=provision(store)
        svc.issue_provider_probe_grant(i["requestId"],g,grant_meta("provider-grant",g,"fixture-use"),**opts)
        gov=("governance_kernel","gov-1")
        svc.offline_probe_runtime(running_commit=COMMIT,clock=lambda:ISSUED).open_account(
            account_id="fixture-account",token_limit=10**9,cost_limit=10**15,actor=gov,command_id="offline-account")
        head=store.head_sequence()
        inputs={k:opts[k] for k in ("manifest_raw","signature_b64","call_bytes","prompt_bytes","settings_bytes","model_key","provider_name","expected_precision")}
        with pytest.raises(ManifestDenied,match="R0_ACCOUNT_MODE"):
            svc.provider_probe_runtime().attach(grant_id=g["grantId"],actor_id="exec-cvw",actor=gov,command_id="bad-budget",**inputs)
        assert store.head_sequence()==head and not store.require_state(STREAM)["phases"]
