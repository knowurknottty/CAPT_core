"""External approval verifier with ephemeral test signers; no real operator key."""
import base64
from dataclasses import replace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from capt_runtime.manifest_execution_contract import ManifestDenied,digest
from capt_runtime.manifest_external_approval import ApprovalContext,ApprovalVerifier,approval_message


@pytest.fixture
def proof():
    priv=Ed25519PrivateKey.generate()
    public=priv.public_key().public_bytes_raw()
    context=ApprovalContext("R0","fixture-manifest",b'{"fixture":true}',"a"*40,"fixture-grant","fixture-exec",
                            "fixture-account","fixture-credential",100,200)
    signature=base64.b64encode(priv.sign(approval_message(context,operator_public_key=public))).decode()
    verifier=ApprovalVerifier(trusted_public_key=public,expected_key_digest=digest(public))
    return context,signature,verifier,public


def test_exact_external_proof(proof):
    context,signature,v,public=proof
    result=v.verify(context,signature_b64=signature,now_epoch=100)
    assert result["manifestDigest"]==digest(context.manifest_raw)
    assert result["operatorKeyDigest"]==digest(public)
    assert v.verify(context,signature_b64=signature,now_epoch=199)["signatureDigest"]==result["signatureDigest"]


@pytest.mark.parametrize("changed",[
    {"phase":"P1a"},{"manifest_id":"other"},{"manifest_raw":b'{"fixture":true} '},{"code_commit":"b"*40},
    {"grant_id":"other"},{"subject_actor_id":"other"},{"account_identity":"other"},
    {"credential_identity":"other"},{"not_before_epoch":99},{"expires_at_epoch":201},
])
def test_every_authority_field_is_signed(proof,changed):
    context,signature,v,_=proof
    with pytest.raises(ManifestDenied,match="MEA_APPROVAL_SIGNATURE"):
        v.verify(replace(context,**changed),signature_b64=signature,now_epoch=101)


@pytest.mark.parametrize("now",[99,200,300])
def test_expired_or_not_yet_valid(proof,now):
    context,signature,v,_=proof
    with pytest.raises(ManifestDenied,match="MEA_APPROVAL_TIME"):
        v.verify(context,signature_b64=signature,now_epoch=now)


def test_forgery_can_copy_ledger_but_not_external_signature(proof):
    context,signature,v,pub=proof
    attacker=Ed25519PrivateKey.generate()
    evil=replace(context,grant_id="attacker-grant",subject_actor_id="mallory")
    forged=base64.b64encode(attacker.sign(approval_message(evil,operator_public_key=pub))).decode()
    with pytest.raises(ManifestDenied,match="MEA_APPROVAL_SIGNATURE"):
        v.verify(evil,signature_b64=forged,now_epoch=101)
    with pytest.raises(ManifestDenied,match="MEA_APPROVAL_TRUST_ANCHOR"):
        ApprovalVerifier(trusted_public_key=attacker.public_key().public_bytes_raw(),expected_key_digest=digest(pub))
    with pytest.raises(ManifestDenied,match="MEA_APPROVAL_SIGNATURE"):
        v.verify(evil,signature_b64=signature,now_epoch=101)
