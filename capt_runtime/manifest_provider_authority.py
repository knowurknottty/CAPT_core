"""Provider-only R0 manifest and exact grant/approval verification.

Separate domain from offline fixtures; does not issue a grant or allow a
network call. Runtime integration must validate this boundary at attach and
at each send using authoritative committed snapshots and a host-pinned
external approval verifier, never data authored by the study driver.
"""
from __future__ import annotations

import json
import base64
import binascii
from .contracts import canonical_json
from .manifest_execution_contract import _require, _string, _SHA, digest
from .manifest_probe_authority import manifest_bytes, utc_timestamp, PROVIDER_CAPABILITY
from .manifest_external_approval import ApprovalContext, ApprovalVerifier
from .manifest_route_probe import compile_probe_plan

KIND="manhattan.r0.provider-manifest.v1"
NATIVE_KIND="manhattan.r0.provider-manifest.v2"
OPERATION="manhattan.r0.provider"
SCOPE={"kind":"network","hosts":["openrouter.ai"]}
CONDITIONS=[{"kind":"requires_approval","approverRole":"human_operator"}]


R0_APPROVED_MODEL_NAMES = {
    "deepseek/deepseek-v4.1-flash-1214": "deepseek/deepseek-v4.1-flash-20261214",
    "z-ai/glm-5.3-flash": "z-ai/glm-5.3-flash-20260826",
    "qwen/qwen4-35b-a3b": "qwen/qwen4-35b-a3b-20261203",
}


def require_study_model_names(plan):
    """The named Manhattan routes require both exact accepted names."""
    dated = R0_APPROVED_MODEL_NAMES.get(plan.model)
    if dated is not None:
        _require(plan.accepted_model_names == (plan.model, dated), "R0_STUDY_MODEL_NAMES")


def provider_manifest_bytes(plan, *, approval_key_digest, count_binding=None, **context):
    """Derive an exact live-intended object; offline raw bytes never qualify."""
    require_study_model_names(plan)
    if plan.model in R0_APPROVED_MODEL_NAMES:
        _require(count_binding is not None, "R0_STUDY_NATIVE_MANIFEST_REQUIRED")
    _string(context["credential_identity"],_SHA)
    offline=json.loads(manifest_bytes(plan,**context))
    offline.update(schema=KIND,mode="provider-only",provider_origin="https://openrouter.ai",
                   transport="direct-https-v1",approval_key_digest=_string(approval_key_digest,_SHA))
    if count_binding is not None:
        from .manifest_prompt_counts import project_count_binding
        project_count_binding(count_binding, plan)
        offline.update(schema=NATIVE_KIND, native_count_binding=count_binding,
                       record_policy={"version": "native-v1", "cadence_seconds": 5,
                                      "wait_seconds": 600,
                                      "post_expiry_read_only": True})
    return canonical_json(offline).encode("utf-8")


def provider_commitment(raw, manifest_id):
    schema=json.loads(raw).get("schema")
    _require(schema in {KIND,NATIVE_KIND},"R0_PROVIDER_MANIFEST_KIND")
    return {"kind":schema,"digest":digest(raw),"reference":_string(manifest_id)}


def provider_proof_commitment(signature_b64,grant_id):
    _require(type(signature_b64) is str and len(signature_b64)==88,"MEA_APPROVAL_SIGNATURE")
    try:
        signature=base64.b64decode(signature_b64,validate=True)
    except (ValueError,binascii.Error) as exc:
        from .manifest_execution_contract import ManifestDenied
        raise ManifestDenied("MEA_APPROVAL_SIGNATURE") from exc
    _require(len(signature)==64 and base64.b64encode(signature).decode("ascii")==signature_b64,
             "MEA_APPROVAL_SIGNATURE")
    return {"kind":"manhattan.operator-proof.v1","digest":digest(signature),"reference":_string(grant_id)}


def verify_provider_manifest(raw, *, call_bytes, prompt_bytes, settings_bytes, model_key, provider_name,
                             expected_precision, expected_digest, approval_key_digest, accepted_model_names=None,
                             deadline_ceiling_seconds=10800,
                             count_file=None, count_digest=None, count_plans=None, count_policies=None, **context):
    _require(type(raw) is bytes and digest(raw)==_string(expected_digest,_SHA),"R0_PROVIDER_MANIFEST_DIGEST")
    plan=compile_probe_plan(call_bytes=call_bytes,prompt_bytes=prompt_bytes,settings_bytes=settings_bytes,
        expected_call_hash=digest(call_bytes),expected_prompt_hash=digest(prompt_bytes),expected_settings_hash=digest(settings_bytes),
        model_key=model_key,provider_name=provider_name,expected_precision=expected_precision,
        accepted_model_names=accepted_model_names,deadline_ceiling_seconds=deadline_ceiling_seconds)
    m=json.loads(raw)
    binding=None
    if m.get("schema")==NATIVE_KIND:
        from .manifest_prompt_counts import build_count_binding
        _require(type(count_plans) is dict and type(count_policies) is dict
                 and count_plans.get(model_key)==plan,
                 "J13_COUNT_PLANS")
        binding=build_count_binding(count_file, expected_digest=count_digest,
                                    plans=count_plans, policies=count_policies, model_key=model_key)
    else:
        _require(all(v is None for v in (count_file,count_digest,count_plans,count_policies)),
                 "J13_COUNT_LEGACY_MANIFEST")
    _require(raw==provider_manifest_bytes(plan,approval_key_digest=approval_key_digest,
                                          count_binding=binding,**context),
             "R0_PROVIDER_MANIFEST_CONTEXT")
    return plan


def verify_provider_authority(*, raw, grant, approval, trusted_verifier, signature_b64, running_commit,
                              expected_actor_id, now_epoch):
    _require(type(raw) is bytes and 0<len(raw)<=32*1024*1024,"R0_PROVIDER_MANIFEST_KIND")
    kind=json.loads(raw).get("schema")
    _require(kind in {KIND,NATIVE_KIND},"R0_PROVIDER_MANIFEST_KIND")
    return _verify_provider_authority(raw=raw,grant=grant,approval=approval,trusted_verifier=trusted_verifier,
        signature_b64=signature_b64,running_commit=running_commit,expected_actor_id=expected_actor_id,
        now_epoch=now_epoch,kind=kind)


def _verify_provider_authority(*, raw, grant, approval, trusted_verifier, signature_b64, running_commit,
                               expected_actor_id, now_epoch, kind):
    """Read-only check of a consumed approval plus the exact provider grant.

    Caller must derive grant and approval from the store and verify the
    manifest sources at attach. The signed context prevents forged ledger
    history from establishing provider authority by itself.
    """
    _require(type(trusted_verifier) is ApprovalVerifier,"R0_PROVIDER_VERIFIER")
    _require(type(raw) is bytes and 0<len(raw)<=32*1024*1024,"R0_PROVIDER_MANIFEST_KIND")
    m=json.loads(raw)
    _require(m.get("phase")=="R0" and m.get("schema")==kind and m.get("mode")=="provider-only"
             and m.get("provider_origin")=="https://openrouter.ai"
             and m.get("transport")=="direct-https-v1","R0_PROVIDER_MANIFEST_KIND")
    _require(m["code_commit"]==running_commit,"R0_RUNNING_COMMIT")
    bindings=[provider_commitment(raw,m["manifest_id"]),provider_proof_commitment(signature_b64,grant["grantId"])]
    _require(grant.get("capabilityId")==PROVIDER_CAPABILITY and approval.get("requestedCapability")==PROVIDER_CAPABILITY
             and grant.get("operations")==approval.get("operations")==[OPERATION]
             and grant.get("scope")==approval.get("scope")==SCOPE
             and grant.get("conditions")==approval.get("capabilityConditions")==CONDITIONS,
             "R0_PROVIDER_CAPABILITY")
    _require(grant.get("grantState")=="granted" and grant.get("revocation") is None and grant.get("lease") is None
             and approval.get("state")=="consumed" and approval.get("remainingUses")==0
             and grant.get("approvalRequestId")==approval.get("requestId"),"R0_PROVIDER_GRANT_STATE")
    _require(grant.get("externalCommitments")==approval.get("externalCommitments")==bindings,
             "R0_PROVIDER_APPROVAL_BINDING")
    _require(grant.get("subjectActorId")==expected_actor_id
             and approval.get("capabilitySubject")=={"actorId":expected_actor_id,"kind":"execution_plane"},
             "R0_PROVIDER_SUBJECT")
    _require(grant.get("maxUses")==approval.get("capabilityMaxUses")==99
             and grant.get("validUntil")==approval.get("expiresAt")==utc_timestamp(m["expires_at_epoch"]),
             "R0_PROVIDER_GRANT_BOUND")
    from datetime import datetime
    start=int(datetime.fromisoformat(grant["validFrom"].replace("Z","+00:00")).timestamp())
    _require(grant["validFrom"]==utc_timestamp(start),"R0_PROVIDER_GRANT_TIME")
    proof=trusted_verifier.verify(ApprovalContext("R0",m["manifest_id"],raw,running_commit,
                grant["grantId"],expected_actor_id,m["account_identity"],m["credential_identity"],start,m["expires_at_epoch"]),
                signature_b64=signature_b64,now_epoch=now_epoch)
    _require(proof["operatorKeyDigest"]==m["approval_key_digest"],"R0_PROVIDER_APPROVAL_KEY")
    return proof


def verify_native_lookup_authority(*, phase, attempt_id, grant, approval, trusted_verifier,
                                   running_commit, now_epoch, in_flight=False):
    """Recognize only a pre-existing, bounded generation-record GET.

    Expiry ends generation authority. A separately signed v2 record policy
    allows read-only reconciliation of a ledger-owned generation until that
    attempt's own cutoff. Revocation still denies any new network traffic.
    The caller must supply a trusted replayed phase, not driver data, and
    recheck this predicate under the same authority fence before GET bytes.
    This helper does not authorize an inference or a new generation ID.
    """
    from .aggregates.offline_probe import project, _native_wait, _http_wait
    from .manifest_execution_contract import _integer
    from .manifest_native_record_wait import CADENCE_SECONDS
    from datetime import datetime
    now=_integer(now_epoch,1,253402300799)
    _require(type(in_flight) is bool,"J13_LOOKUP_MODE")
    m,plan=project(phase["manifestRaw"])
    _require(m.get("schema")==NATIVE_KIND and
             m.get("record_policy")=={"version":"native-v1","cadence_seconds":5,
                                      "wait_seconds":600,"post_expiry_read_only":True},
             "J13_LOOKUP_POLICY")
    _require(attempt_id in plan.calls and attempt_id in phase["attempts"],"J13_LOOKUP_ATTEMPT")
    a=phase["attempts"][attempt_id]
    n=_native_wait(a)
    h=a.get("http",{})
    request=h.get("request") or {}
    receipt=a.get("receipt") or {}
    _require(phase.get("accountId")==m["account_identity"]
             and h.get("providerTransport") and request.get("requestDigest")==plan.calls[attempt_id].request_hash
             and request.get("accountIdentity")==m["account_identity"]
             and request.get("credentialIdentity")==m["credential_identity"],"J13_LOOKUP_STATE")
    if n is not None:
        _require(n.in_flight is in_flight and n.outcome=="pending" and n.last_epoch<=now<n.cutoff_epoch
                 and receipt.get("ending")=="valid" and receipt.get("generationId")==n.generation_id
                 and receipt.get("nowEpoch")==n.ended_epoch,"J13_LOOKUP_STATE")
        if not in_flight:
            _require(n.last_start_epoch is None or now>=n.last_start_epoch+CADENCE_SECONDS,
                     "J13_RECORD_LOOKUP_NOT_DUE")
        generation,cutoff,ended,sequence=n.generation_id,n.cutoff_epoch,n.ended_epoch,n.sequence
    else:
        # C7 is a separate proof rule: no full native prompt/count
        # requirement for positive proof of zero output and zero cost.
        from .provider_http_evidence import GENERATION_ID
        w=_http_wait(a)
        entries=h.get("lookupAttempts",[])
        _require(w is not None and w.waiting_for_record and a["state"]=="record_wait"
                 and type(w.generation_id) is str and GENERATION_ID.fullmatch(w.generation_id)
                 and w.last_epoch<=now<w.cutoff_epoch
                 and bool(entries and entries[-1]["outcome"] is None) is in_flight,
                 "J13_LOOKUP_STATE")
        if not in_flight:
            _require(not entries or now>=entries[-1]["epoch"]+CADENCE_SECONDS,
                     "J13_RECORD_LOOKUP_NOT_DUE")
        generation,cutoff,ended,sequence=w.generation_id,w.cutoff_epoch,w.error_epoch,len(entries)
    _require(grant.get("grantState")=="granted" and grant.get("revocation") is None,
             "R0_PROVIDER_GRANT_STATE")
    start=int(datetime.fromisoformat(grant["validFrom"].replace("Z","+00:00")).timestamp())
    _require(start<=now,"MEA_APPROVAL_TIME")
    started=_integer(a.get("startedEpoch"),start,m["expires_at_epoch"]-1)
    _require(started<=ended,"J13_LOOKUP_STATE")
    # Verify the *original* grant signature at a timestamp inside its signed
    # interval. This is signature recognition only: current GET authority
    # comes from the separately signed record policy and per-attempt cutoff.
    historical=min(now,m["expires_at_epoch"]-1)
    proof=_verify_provider_authority(raw=phase["manifestRaw"].encode(),grant=grant,approval=approval,
        trusted_verifier=trusted_verifier,signature_b64=phase["providerApprovalSignature"],
        running_commit=running_commit,expected_actor_id=phase["actorId"],now_epoch=historical,
        kind=NATIVE_KIND)
    return {"generationId":generation,"lookupSequence":sequence if in_flight else sequence+1,
            "cutoffEpoch":cutoff,"observedEpoch":now,"originalSignatureProof":proof}
