"""Provider-only signed phase attachment and reservation.

The host supplies a verifier configured outside the ledger. Replay validates
the embedded proof; a serving host independently rechecks the trust anchor
before any reservation. Provider start/transport is explicitly disabled in
this revision until the real response/receipt path is bound.
"""
from __future__ import annotations

import base64

from .aggregates.offline_probe import STREAM,project
from .aggregates import CapabilityAggregate,HumanApprovalAggregate
from .manifest_execution_contract import _require
from .manifest_external_approval import ApprovalVerifier
from .manifest_probe_runtime import OfflineProbeRuntime,verify_bound_provider
from .manifest_provider_authority import verify_provider_manifest


class ProviderProbeRuntime(OfflineProbeRuntime):
    def __init__(self, service):
        verifier=service._provider_approval_verifier
        _require(type(verifier) is ApprovalVerifier and callable(service._provider_clock),
                 "R0_PROVIDER_HOST_NOT_CONFIGURED")
        super().__init__(service,running_commit=service._provider_running_commit,clock=service._provider_clock)
        self._verifier=verifier

    def _guard_grant(self,grant_id,phase,now):
        grant_stream=CapabilityAggregate.stream_id(grant_id)
        grant=self.store.require_state(grant_stream)
        approval_stream=HumanApprovalAggregate.stream_id(grant["approvalRequestId"])
        approval=self.store.require_state(approval_stream)
        m,_=project(phase["manifestRaw"])
        _require(m.get("mode")=="provider-only","R0_PROVIDER_MANIFEST_KIND")
        verify_bound_provider(grant,approval,phase,m,now,self._verifier,self.running_commit)
        return {grant_stream:self.store.aggregate_version(grant_stream),
                approval_stream:self.store.aggregate_version(approval_stream)}

    def open_account(self,*,account_id,token_limit,cost_limit,actor,command_id):
        return self._apply("offline_probe_open_account",actor,command_id,{
            "eventType":"OfflineProbeAccountOpened","accountId":account_id,
            "tokenLimit":token_limit,"costLimit":cost_limit,"providerBound":True})

    def attach(self,*,grant_id,manifest_raw,signature_b64,actor_id,actor,command_id,**sources):
        m,_=project(manifest_raw.decode())
        _require(m.get("mode")=="provider-only","R0_PROVIDER_MANIFEST_KIND")
        from .manifest_execution_contract import digest
        verify_provider_manifest(manifest_raw,approval_key_digest=self._verifier.key_digest,
            expected_digest=digest(manifest_raw),manifest_id=m["manifest_id"],code_commit=self.running_commit,
            credential_identity=m["credential_identity"],account_identity=m["account_identity"],
            expires_at_epoch=m["expires_at_epoch"],max_open=m["max_open"],**sources)
        return self._apply("offline_probe_attach",actor,command_id,{
            "eventType":"OfflineProbePhaseAttached","grantId":grant_id,
            "manifestRaw":manifest_raw.decode(),"actorId":actor_id,"nowEpoch":self._now(),
            "providerApprovalSignature":signature_b64,
            "providerApprovalPublicKey":base64.b64encode(self._verifier.public_key_bytes).decode("ascii")})

    def start(self,*args,**kwargs):
        _require(False,"R0_PROVIDER_TRANSPORT_NOT_ENABLED")
