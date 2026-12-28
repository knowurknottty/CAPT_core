"""Detached operator proof for exact Manhattan execution authorization.

Only verification lives here. The trusted host must pin the operator public
key independently of the ledger and the driver, and verify at attach and
under the final send fence. This module alone does not create a grant.
"""
from __future__ import annotations

from dataclasses import dataclass
import base64
import binascii

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .contracts import canonical_json
from .manifest_execution_contract import ManifestDenied, _COMMIT, _SHA, _integer, _require, _string, digest

DOMAIN="inversion-labs.manhattan.execution-approval.v1"


@dataclass(frozen=True,slots=True)
class ApprovalContext:
    """Expected context from the actual manifest and trusted capability."""
    phase: str
    manifest_id: str
    manifest_raw: bytes
    code_commit: str
    grant_id: str
    subject_actor_id: str
    account_identity: str
    credential_identity: str
    not_before_epoch: int
    expires_at_epoch: int

    def __post_init__(self):
        _require(self.phase in {"R0","P1a","P1b","P0","P2"},"MEA_APPROVAL_PHASE")
        _require(type(self.manifest_raw) is bytes and 0<len(self.manifest_raw)<=32*1024*1024,
                 "MEA_APPROVAL_MANIFEST")
        for field in ("manifest_id","grant_id","subject_actor_id","account_identity","credential_identity"):
            _string(getattr(self,field))
        _string(self.code_commit,_COMMIT)
        _integer(self.not_before_epoch,1,253402300799)
        _integer(self.expires_at_epoch,self.not_before_epoch+1,253402300799)


def approval_message(context: ApprovalContext, *, operator_public_key: bytes) -> bytes:
    """Canonical, domain-separated bytes for an external signer to review."""
    _require(type(context) is ApprovalContext and type(operator_public_key) is bytes
             and len(operator_public_key)==32,"MEA_APPROVAL_KEY")
    return canonical_json({
        "domain":DOMAIN,"phase":context.phase,"manifestId":context.manifest_id,
        "manifestDigest":digest(context.manifest_raw),"codeCommit":context.code_commit,
        "grantId":context.grant_id,"subjectActorId":context.subject_actor_id,
        "accountIdentity":context.account_identity,"credentialIdentity":context.credential_identity,
        "notBeforeEpoch":context.not_before_epoch,"expiresAtEpoch":context.expires_at_epoch,
        "operatorKeyDigest":digest(operator_public_key),
    }).encode("utf-8")


@dataclass(frozen=True,slots=True,init=False)
class ApprovalVerifier:
    """Host-owned immutable trust anchor. No signer or private key interface."""
    _key: Ed25519PublicKey
    _raw: bytes
    _fingerprint: str

    def __init__(self, *, trusted_public_key: bytes, expected_key_digest: str):
        _require(type(trusted_public_key) is bytes and len(trusted_public_key)==32
                 and digest(trusted_public_key)==_string(expected_key_digest,_SHA),"MEA_APPROVAL_TRUST_ANCHOR")
        object.__setattr__(self,"_raw",trusted_public_key)
        object.__setattr__(self,"_fingerprint",expected_key_digest)
        object.__setattr__(self,"_key",Ed25519PublicKey.from_public_bytes(trusted_public_key))

    @property
    def public_key_bytes(self):
        return self._raw

    @property
    def key_digest(self):
        return self._fingerprint

    def verify(self, context: ApprovalContext, *, signature_b64: str, now_epoch: int):
        """Return a non-secret proof receipt, or deny without changing state."""
        now=_integer(now_epoch,1,253402300799)
        _require(type(context) is ApprovalContext and context.not_before_epoch<=now<context.expires_at_epoch,
                 "MEA_APPROVAL_TIME")
        _require(type(signature_b64) is str and len(signature_b64)==88,"MEA_APPROVAL_SIGNATURE")
        try:
            signature=base64.b64decode(signature_b64,validate=True)
        except (ValueError,binascii.Error) as exc:
            raise ManifestDenied("MEA_APPROVAL_SIGNATURE") from exc
        _require(len(signature)==64 and base64.b64encode(signature).decode("ascii")==signature_b64,
                 "MEA_APPROVAL_SIGNATURE")
        message=approval_message(context,operator_public_key=self._raw)
        try:
            self._key.verify(signature,message)
        except InvalidSignature as exc:
            raise ManifestDenied("MEA_APPROVAL_SIGNATURE") from exc
        return {"manifestDigest":digest(context.manifest_raw),"approvalMessageDigest":digest(message),
                "operatorKeyDigest":self._fingerprint,"signatureDigest":digest(signature),
                "verifiedEpoch":now}
