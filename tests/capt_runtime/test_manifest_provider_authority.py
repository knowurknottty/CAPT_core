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
