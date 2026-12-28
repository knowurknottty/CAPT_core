"""Signed offline Manhattan phase capability; never a network authorization."""
from datetime import datetime
from .manifest_execution_contract import _require, _string, _SHA, digest, load_manifest
from .manifest_external_approval import ApprovalContext, ApprovalVerifier
from .manifest_probe_authority import utc_timestamp
from .manifest_provider_authority import provider_proof_commitment

CAPABILITY="cap.manhattan.phase.offline"
OPERATION="manhattan.phase.offline"
SCOPE={"kind":"tool","toolIds":[OPERATION]}
CONDITIONS=[{"kind":"requires_approval","approverRole":"human_operator"}]
KIND="manhattan.phase.offline-manifest.v2"

def commitment(raw, manifest_id):
    return {"kind":KIND,"digest":digest(raw),"reference":_string(manifest_id)}

def verify_authority(*,raw,schedule,call_list,grant,approval,verifier,signature,
                     running_commit,actor_id,account_id,now):
    _require(type(verifier) is ApprovalVerifier,"MEA_PHASE_HOST_NOT_CONFIGURED")
    bindings=grant.get("externalCommitments") or []
    _require(len(bindings)==2 and bindings==approval.get("externalCommitments"),"MEA_PHASE_BINDINGS")
    m=load_manifest(raw,expected_digest=bindings[0]["digest"],running_commit=running_commit,
                    schedule_bytes=schedule,call_list_bytes=call_list)
    _require(m.phase in {"P1a","P1b","P2"},"MEA_PHASE_KIND")
    mid=bindings[0]["reference"]
    _require(bindings==[commitment(raw,mid),provider_proof_commitment(signature,grant["grantId"])],
             "MEA_PHASE_BINDINGS")
    _require(grant.get("capabilityId")==approval.get("requestedCapability")==CAPABILITY
             and grant.get("operations")==approval.get("operations")==[OPERATION]
             and grant.get("scope")==approval.get("scope")==SCOPE
             and grant.get("conditions")==approval.get("capabilityConditions")==CONDITIONS,
             "MEA_PHASE_CAPABILITY")
    _require(grant.get("grantState")=="granted" and grant.get("lease") is None
             and grant.get("revocation") is None and approval.get("state")=="consumed"
             and approval.get("remainingUses")==0
             and grant.get("approvalRequestId")==approval.get("requestId"),"MEA_PHASE_GRANT")
    _require(grant.get("subjectActorId")==actor_id
             and approval.get("capabilitySubject")=={"actorId":actor_id,"kind":"execution_plane"},
             "MEA_PHASE_SUBJECT")
    _require(grant.get("maxUses")==approval.get("capabilityMaxUses")==m.attempt_ceiling
             and grant.get("validUntil")==approval.get("expiresAt")==utc_timestamp(m.expires_at_epoch),
             "MEA_PHASE_BOUND")
    start=int(datetime.fromisoformat(grant["validFrom"].replace("Z","+00:00")).timestamp())
    _require(grant["validFrom"]==utc_timestamp(start),"MEA_PHASE_TIME")
    verifier.verify(ApprovalContext(m.phase,mid,raw,running_commit,grant["grantId"],actor_id,
                    _string(account_id),_string(m.credential_identity,_SHA),start,m.expires_at_epoch),
                    signature_b64=signature,now_epoch=now)
    return m
