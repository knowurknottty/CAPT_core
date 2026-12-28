"""Provider-manifest and detached approval policy, no grant issuance or real keys."""
import base64
import copy
import json
from dataclasses import replace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from capt_runtime.manifest_execution_contract import ManifestDenied,digest
from capt_runtime.manifest_external_approval import ApprovalContext,ApprovalVerifier,approval_message
from capt_runtime.manifest_probe_authority import manifest_bytes,utc_timestamp,PROVIDER_CAPABILITY
from capt_runtime.manifest_provider_authority import (provider_manifest_bytes,verify_provider_manifest,provider_commitment,
    verify_provider_authority,provider_proof_commitment,OPERATION,SCOPE,CONDITIONS)
from capt_runtime.manifest_route_probe import compile_probe_plan
from test_manifest_route_probe import sources
from test_manifest_probe_authority import COMMIT,ISSUED,EXPIRES


@pytest.fixture
def setup():
    c,p,s=sources()
    plan=compile_probe_plan(call_bytes=c,prompt_bytes=p,settings_bytes=s,expected_call_hash=digest(c),
            expected_prompt_hash=digest(p),expected_settings_hash=digest(s),model_key="FIX",provider_name="Fixture",expected_precision="fp8")
    context=dict(manifest_id="fixture-provider",code_commit=COMMIT,credential_identity=digest(b"synthetic"),
                 account_identity="fixture-account",expires_at_epoch=EXPIRES,max_open=96)
    key=Ed25519PrivateKey.generate(); public=key.public_key().public_bytes_raw()
    raw=provider_manifest_bytes(plan,approval_key_digest=digest(public),**context)
    sigcontext=ApprovalContext("R0",context["manifest_id"],raw,COMMIT,"fixture-grant","exec-cvw",
                    context["account_identity"],context["credential_identity"],ISSUED,EXPIRES)
    sig=base64.b64encode(key.sign(approval_message(sigcontext,operator_public_key=public))).decode()
    bind=[provider_commitment(raw,context["manifest_id"]),provider_proof_commitment(sig,"fixture-grant")]
    g=dict(grantId="fixture-grant",capabilityId=PROVIDER_CAPABILITY,operations=[OPERATION],
           scope=copy.deepcopy(SCOPE),conditions=copy.deepcopy(CONDITIONS),externalCommitments=bind,
           grantState="granted",revocation=None,lease=None,subjectActorId="exec-cvw",maxUses=99,
           validFrom=utc_timestamp(ISSUED),validUntil=utc_timestamp(EXPIRES),approvalRequestId="fixture-approval")
    a=dict(requestId="fixture-approval",requestedCapability=PROVIDER_CAPABILITY,operations=[OPERATION],
           scope=copy.deepcopy(SCOPE),capabilityConditions=copy.deepcopy(CONDITIONS),externalCommitments=bind,
           state="consumed",remainingUses=0,capabilitySubject={"kind":"execution_plane","actorId":"exec-cvw"},
           capabilityMaxUses=99,expiresAt=utc_timestamp(EXPIRES))
    opts=dict(raw=raw,grant=g,approval=a,trusted_verifier=ApprovalVerifier(trusted_public_key=public,expected_key_digest=digest(public)),
              signature_b64=sig,running_commit=COMMIT,expected_actor_id="exec-cvw",now_epoch=ISSUED)
    sourceopts=dict(call_bytes=c,prompt_bytes=p,settings_bytes=s,model_key="FIX",provider_name="Fixture",
                 expected_precision="fp8",expected_digest=digest(raw),approval_key_digest=digest(public),**context)
    return plan,opts,sourceopts,context


def test_exact_distinct_provider_manifest(setup):
    plan,opts,sourceopts,context=setup
    raw=opts["raw"]
    assert verify_provider_manifest(raw,**sourceopts).calls==plan.calls
    assert verify_provider_authority(**opts)["manifestDigest"]==digest(raw)
    cold=manifest_bytes(plan,**context)
    with pytest.raises(ManifestDenied,match="R0_PROVIDER_MANIFEST_KIND"):
        verify_provider_authority(**(opts|{"raw":cold}))
    with pytest.raises(ManifestDenied,match="R0_PROVIDER_MANIFEST_CONTEXT"):
        verify_provider_manifest(cold,**(sourceopts|{"expected_digest":digest(cold)}))


@pytest.mark.parametrize("field,value",[
    ("capabilityId","cap.manhattan.r0.offline"),("operations",["manhattan.r0.offline"]),
    ("scope",{"kind":"network","hosts":["example.invalid"]}),("conditions",[{"kind":"no_network"}]),
    ("grantState","revoked"),("revocation",{}),("lease",{}),("subjectActorId","other"),
    ("maxUses",100),("grantId","forged"),("validUntil",utc_timestamp(EXPIRES+1)),
])
def test_provider_grant_mutations_refused(setup,field,value):
    _,opts,_,_=setup
    with pytest.raises(ManifestDenied):
        verify_provider_authority(**(opts|{"grant":opts["grant"]|{field:value}}))


def test_expiry_and_unconsumed_refused(setup):
    _,opts,_,_=setup
    with pytest.raises(ManifestDenied):
        verify_provider_authority(**(opts|{"now_epoch":EXPIRES}))
    with pytest.raises(ManifestDenied):
        verify_provider_authority(**(opts|{"approval":opts["approval"]|{"state":"approved","remainingUses":1}}))


def test_native_manifest_binds_count_file_and_refuses_authority_until_runtime(setup):
    from capt_runtime.manifest_prompt_counts import build_count_binding
    from capt_runtime.aggregates.offline_probe import project, reduce_event
    from capt_runtime.contracts import canonical_json
    from test_manifest_prompt_counts import fixture, raw as count_bytes
    plan, opts, sourceopts, context = setup
    rows, plans, policies = fixture()
    body = count_bytes(rows)
    binding = build_count_binding(body, expected_digest=digest(body), plans=plans,
                                  policies=policies, model_key="FIX")
    manifest = provider_manifest_bytes(plan, approval_key_digest=sourceopts["approval_key_digest"],
                                       count_binding=binding, **context)
    projected, projected_plan = project(manifest.decode())
    assert projected["native_count_binding"] == binding
    assert projected["record_policy"] == {"version":"native-v1", "cadence_seconds":5, "wait_seconds":600, "post_expiry_read_only":True}
    assert projected_plan.calls.keys() == plan.calls.keys()
    assert provider_commitment(manifest, context["manifest_id"])["kind"].endswith(".v2")
    args = sourceopts | {"expected_digest":digest(manifest), "count_file":body,
                         "count_digest":digest(body), "count_plans":plans, "count_policies":policies}
    assert verify_provider_manifest(manifest, **args).calls == plan.calls
    for changed in ({"count_file":None}, {"count_digest":digest(b"wrong")},
                    {"count_plans":{}}, {"count_policies":{}}):
        with pytest.raises(ManifestDenied):
            verify_provider_manifest(manifest, **(args | changed))
    # A forged count with an unchanged file hash must not verify.
    forged = copy.deepcopy(projected)
    forged["native_count_binding"]["counts"][0]["promptTokens"] += 1
    altered = canonical_json(forged).encode()
    with pytest.raises(ManifestDenied, match="R0_PROVIDER_MANIFEST_CONTEXT"):
        verify_provider_manifest(altered, **(args | {"expected_digest":digest(altered)}))
    # The v2 compilation/replay projector is not execution authority.
    with pytest.raises(ManifestDenied, match="R0_PROVIDER_MANIFEST_KIND"):
        verify_provider_authority(**(opts | {"raw":manifest}))
    with pytest.raises(ManifestDenied, match="R0_NATIVE_RECORD_RUNTIME_NOT_QUALIFIED"):
        reduce_event(None, {"eventType":"OfflineProbePhaseAttached", "grantId":"fixture",
                           "nowEpoch":ISSUED, "manifestRaw":manifest.decode()})


def test_native_lookup_recognizes_signed_expired_grant_only_within_owned_wait(setup):
    from dataclasses import asdict
    from capt_runtime.manifest_prompt_counts import build_count_binding
    from capt_runtime.manifest_native_record_wait import start_wait, begin_lookup
    from capt_runtime.manifest_provider_authority import verify_native_lookup_authority
    from test_manifest_prompt_counts import fixture, raw as count_bytes
    plan, opts, _, context=setup
    rows, plans, policies=fixture()
    body=count_bytes(rows)
    binding=build_count_binding(body,expected_digest=digest(body),plans=plans,policies=policies,model_key="FIX")
    key=Ed25519PrivateKey.generate()
    public=key.public_key().public_bytes_raw()
    verifier=ApprovalVerifier(trusted_public_key=public,expected_key_digest=digest(public))
    manifest=provider_manifest_bytes(plan,approval_key_digest=digest(public),count_binding=binding,**context)
    sigcontext=ApprovalContext("R0",context["manifest_id"],manifest,COMMIT,"fixture-grant","exec-cvw",
                               context["account_identity"],context["credential_identity"],ISSUED,EXPIRES)
    sig=base64.b64encode(key.sign(approval_message(sigcontext,operator_public_key=public))).decode()
    binds=[provider_commitment(manifest,context["manifest_id"]),provider_proof_commitment(sig,"fixture-grant")]
    grant=opts["grant"]|{"externalCommitments":binds}
    approval=opts["approval"]|{"externalCommitments":binds}
    call=plan.calls["fixture-1"]
    wait=start_wait("gen-test",ended_epoch=EXPIRES-5)
    phase={"manifestRaw":manifest.decode(),"actorId":"exec-cvw","providerApprovalSignature":sig,
           "accountId":context["account_identity"],
           "attempts":{"fixture-1":{"startedEpoch":EXPIRES-10,
              "receipt":{"ending":"valid","generationId":"gen-test","nowEpoch":EXPIRES-5},
              "http":{"providerTransport":True,"nativeRecordWait":asdict(wait),
                      "request":{"requestDigest":call.request_hash,"accountIdentity":context["account_identity"],
                                 "credentialIdentity":context["credential_identity"]}}}}}
    args=dict(phase=phase,attempt_id="fixture-1",grant=grant,approval=approval,trusted_verifier=verifier,
              running_commit=COMMIT,now_epoch=EXPIRES+1)
    proof=verify_native_lookup_authority(**args)
    assert proof["generationId"]=="gen-test" and proof["lookupSequence"]==1
    assert proof["originalSignatureProof"]["verifiedEpoch"]==EXPIRES-1
    assert proof["observedEpoch"]==EXPIRES+1
    for changed in ({"now_epoch":EXPIRES+595},{"attempt_id":"fixture-2"},
                    {"grant":grant|{"grantState":"revoked"}},{"running_commit":"b"*40},
                    {"approval":approval|{"state":"approved"}}):
        with pytest.raises(ManifestDenied):
            verify_native_lookup_authority(**(args|changed))
    # Recheck just before possible GET, after its durable start.
    phase["attempts"]["fixture-1"]["http"]["nativeRecordWait"]=asdict(begin_lookup(wait,now=EXPIRES+1))
    with pytest.raises(ManifestDenied):
        verify_native_lookup_authority(**args)
    assert verify_native_lookup_authority(**(args|{"in_flight":True}))["lookupSequence"]==1
    # Neither a successful reconciliation recognition nor expiry grants new POST authority.
    with pytest.raises(ManifestDenied):
        verify_provider_authority(**(opts|{"raw":manifest,"grant":grant,"approval":approval,
                                                "signature_b64":sig,"trusted_verifier":verifier,"now_epoch":EXPIRES+1}))
