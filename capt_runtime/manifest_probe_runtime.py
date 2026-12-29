"""Offline-only R0 authority ledger.

One stream serializes all offline account budgets, grants and attempt IDs.
No external provider, credential, HTTP request, lease or deployment is enabled.
Replay folds the same transition function as admission. An account is a fixed
scratch budget, not an attestation of a real provider account.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from threading import Barrier, Event, Lock
import sys
import base64
import http.client
from .offline_probe_http import OfflineHTTPResponse, OfflineHTTPRequest, OfflineGenerationLookup, request_header, lookup_frame
import time

from . import offline_probe_sse as wire
from .offline_probe_pipe import OfflinePipe, PipeDeadline

from . import commands, contracts
from .aggregates import CapabilityAggregate, HumanApprovalAggregate
from .authority import require_authority
from .manifest_execution_contract import (
    ManifestDenied, _COMMIT, _integer, _require, _string, digest,
)
from .manifest_probe_authority import (
    CAPABILITY, OPERATION, SCOPE, commitment, utc_timestamp,
    verify_manifest,
)
from .store import AppendRequest

from .aggregates.offline_probe import (
    STREAM, KIND_STREAM, EVENTS, project, phase_liability, account_liability,
    reduce_event, unresolved_ids, _account_fenced, _http_sse_ready,
)


def validate_context(current, envelope, load_state, load_version):
    """Validate durable authority at admission and replay, not merely caller intent."""
    event = envelope["payload"]
    typ = event["eventType"]
    actor = envelope["actor"]
    actions = {
        "OfflineProbeAccountOpened": "offline_probe_open_account",
        "OfflineProbeAccountReopened": "offline_probe_reopen_account",
        "OfflineProbePhaseAttached": "offline_probe_attach",
        "OfflineProbeReserved": "offline_probe_reserve",
        "OfflineProbeStarted": "offline_probe_start",
        "OfflineProbeWireChunk": "offline_probe_wire_chunk",
        "OfflineProbeHTTPObservation": ("offline_probe_http_observe" if event.get("observation") in {"head", "error", "stream_error", "request", "unsent"}
                                         else "offline_probe_http_close" if event.get("observation") == "abandon"
                                         else "offline_probe_http_reconcile"),
        "OfflineProbePaused": ("offline_probe_pause" if event.get("reason") == "operator_pause"
                               else "offline_probe_worker_stop" if event.get("reason") == "worker_fault"
                               else "offline_probe_recover" if event.get("reason") == "startup_recovery"
                               else "offline_probe_observe_stop"),
        "OfflineProbeSettled": ("offline_probe_recover" if event.get("reason") in {"worker_lost", "reserved_without_start"} or event.get("recovered") is True
                                else "offline_probe_settle"),
    }
    require_authority(actions[typ], actor["kind"])
    if typ == "OfflineProbeAccountOpened":
        return
    now = event["nowEpoch"]
    _require(envelope["occurredAt"] == utc_timestamp(now), "R0_EVENT_TIME")
    if typ=="OfflineProbeAccountReopened":
        statement=event["statement"]
        _require(statement["ledgerSequence"]+1==envelope["globalSequence"]
                 and statement["streamVersion"]==load_version(STREAM),"R0_REOPEN_LEDGER_POSITION")
        return
    phase = event if typ == "OfflineProbePhaseAttached" else current["phases"][event["grantId"]]
    if actor["kind"] == "execution_plane":
        _require(actor["actorId"] == phase["actorId"], "R0_EXECUTION_SUBJECT")
    if typ == "OfflineProbePaused" and event["reason"] in {"grant_expired", "grant_revoked"}:
        grant = load_state(CapabilityAggregate.stream_id(event["grantId"]))
        m, _ = project(phase["manifestRaw"])
        _require(grant is not None and (
            (event["reason"] == "grant_expired" and now >= m["expires_at_epoch"])
            or (event["reason"] == "grant_revoked" and grant["grantState"] == "revoked")),
            "R0_STOP_EVIDENCE")
    if typ == "OfflineProbeSettled":
        stream = CapabilityAggregate.stream_id(event["grantId"])
        grant = load_state(stream)
        m, _ = project(phase["manifestRaw"])
        _require(grant is not None and event.get("grantVersionAtSettlement") == load_version(stream)
                 and event.get("grantStateAtSettlement") == grant["grantState"]
                 and event.get("grantExpiredAtSettlement") is (now >= m["expires_at_epoch"]),
                 "R0_SETTLEMENT_GRANT_EVIDENCE")
    provider_lookup = (typ=="OfflineProbeHTTPObservation" and event.get("observation")=="lookup_start"
                       and phase["attempts"][event["attemptId"]].get("http",{}).get("providerTransport"))
    if typ in {"OfflineProbePhaseAttached", "OfflineProbeReserved", "OfflineProbeStarted"} or provider_lookup:
        grant = load_state(CapabilityAggregate.stream_id(event["grantId"]))
        _require(grant is not None, "R0_GRANT_MISSING")
        m, _ = project(phase["manifestRaw"])
        approval = load_state(HumanApprovalAggregate.stream_id(grant["approvalRequestId"]))
        if m.get("mode") == "provider-only":
            # Replay can verify signature integrity against the manifest key.
            # Only the configured host verifies its independently pinned key.
            verifier = provider_replay_verifier(phase,m)
            if provider_lookup and m.get("native_count_binding") is not None:
                from .manifest_provider_authority import verify_native_lookup_authority
                verify_native_lookup_authority(phase=phase,attempt_id=event["attemptId"],grant=grant,
                    approval=approval,trusted_verifier=verifier,running_commit=m["code_commit"],now_epoch=now)
            else:
                verify_bound_provider(grant,approval,phase,m,now,verifier,m["code_commit"])
        else:
            validate_grant_snapshot(grant, phase, m, now)
            _require(approval is not None and approval["state"] == "consumed"
                     and approval["requestedCapability"] == CAPABILITY
                     and approval["externalCommitments"] == grant["externalCommitments"],
                     "R0_APPROVAL_NOT_CONSUMED")


def provider_replay_verifier(phase,m):
    import base64
    from .manifest_external_approval import ApprovalVerifier
    raw = base64.b64decode(phase["providerApprovalPublicKey"],validate=True)
    _require(base64.b64encode(raw).decode("ascii")==phase["providerApprovalPublicKey"],
             "R0_PROVIDER_PUBLIC_KEY")
    return ApprovalVerifier(trusted_public_key=raw,expected_key_digest=m["approval_key_digest"])


def verify_bound_provider(grant,approval,phase,m,now,verifier,running_commit):
    from .manifest_provider_authority import verify_provider_authority
    _require(approval is not None and verifier.key_digest==m["approval_key_digest"],
             "R0_PROVIDER_APPROVAL_KEY")
    _require(provider_replay_verifier(phase,m).key_digest==verifier.key_digest,"R0_PROVIDER_PUBLIC_KEY")
    return verify_provider_authority(raw=phase["manifestRaw"].encode(),grant=grant,approval=approval,
        trusted_verifier=verifier,signature_b64=phase["providerApprovalSignature"],
        running_commit=running_commit,expected_actor_id=phase["actorId"],now_epoch=now)


def validate_grant_snapshot(grant, phase, m, now):
    _require(grant["grantState"] == "granted" and grant["revocation"] is None
             and grant["lease"] is None, "R0_GRANT_INACTIVE")
    _require(grant["capabilityId"] == CAPABILITY and grant["operations"] == [OPERATION]
             and grant["scope"] == SCOPE and grant["maxUses"] == 99
             and {"kind":"no_network"} in grant["conditions"], "R0_CAPABILITY")
    _require(grant["subjectActorId"] == phase["actorId"], "R0_EXECUTION_SUBJECT")
    _require(grant["externalCommitments"] == [commitment(phase["manifestRaw"].encode(),
                                                         m["manifest_id"])], "R0_APPROVAL_BINDING")
    _require(grant["validFrom"] <= utc_timestamp(now) < grant["validUntil"]
             and grant["validUntil"] == utc_timestamp(m["expires_at_epoch"]), "R0_EXPIRED")


@dataclass(frozen=True)
class SyntheticResult:
    """Only a test adapter may return this; no provider credentials or HTTP."""
    first_event: str
    response: bytes = b""
    model: str | None = None
    endpoint: str | None = None
    overhead_tokens: int | None = None
    reported_tokens: int | None = None
    reported_cost_units: int | None = None


def close_transports(transports):
    """Attempt every cleanup; preserve the first failure and its secondary types."""
    primary = sys.exc_info()[1]
    first = primary
    for transport in transports:
        if transport.closed:
            continue
        try:
            transport.close()
        except Exception as cleanup:
            if first is None:
                first = cleanup
            else:
                first._r0_cleanup_errors = (*getattr(first, "_r0_cleanup_errors", ()), type(cleanup).__name__)
    if primary is None and first is not None:
        raise first


class OfflineProbeRuntime:
    def __init__(self, service, *, running_commit, clock):
        self.service = service
        self.store = service.store
        self.running_commit = _string(running_commit, _COMMIT)
        self.clock = clock
        self._storage_fenced = Event()
        self._owned_streams = {}
        self._owned_lookups = {}
        self._owned_streams_lock = Lock()

    def _now(self):
        return _integer(self.clock(), 1)

    def _guard_grant(self, grant_id, phase, now):
        stream = CapabilityAggregate.stream_id(grant_id)
        version = self.store.aggregate_version(stream)
        grant = self.store.require_state(stream)
        m, _ = project(phase["manifestRaw"])
        validate_grant_snapshot(grant, phase, m, now)
        _require(m["code_commit"] == self.running_commit, "R0_RUNNING_COMMIT")
        approval_stream = HumanApprovalAggregate.stream_id(grant["approvalRequestId"])
        av = self.store.aggregate_version(approval_stream)
        approval = self.store.require_state(approval_stream)
        _require(approval["state"] == "consumed" and approval["externalCommitments"] ==
                 grant["externalCommitments"], "R0_APPROVAL_NOT_CONSUMED")
        return {stream: version, approval_stream: av}

    def _guard_lookup(self, grant_id, phase, attempt_id, now, *, in_flight=False):
        return self._guard_grant(grant_id,phase,now)

    def _apply(self, action, actor, command_id, event):
        kind, actor_id = actor
        require_authority(action, kind)
        with self.store.authority_section():
            version = self.store.aggregate_version(STREAM)
            state = self.store.load_state(STREAM)
            guards = {}
            precommit = None
            typ = event["eventType"]
            now = self._now()
            if "nowEpoch" in event:
                event = dict(event, nowEpoch=now)
            if typ == "OfflineProbePhaseAttached":
                guards = self._guard_grant(event["grantId"], event, now)
            elif typ=="OfflineProbeAccountReopened":
                statement=event["statement"]
                _require(statement["ledgerSequence"]==self.store.head_sequence()
                         and statement["streamVersion"]==version,"R0_REOPEN_LEDGER_POSITION")
                def precommit():
                    _require(now<=self._now()<statement["expiresAtEpoch"],"R0_REOPEN_TIME")
            elif typ != "OfflineProbeAccountOpened":
                _require(state is not None and event["grantId"] in state["phases"], "R0_PHASE_MISSING")
                phase = state["phases"][event["grantId"]]
                if kind == "execution_plane":
                    _require(actor_id == phase["actorId"], "R0_EXECUTION_SUBJECT")
                if typ in {"OfflineProbeReserved", "OfflineProbeStarted"}:
                    _require(not self._storage_fenced.is_set(), "R0_STORAGE_FENCED")
                    manifest, _ = project(phase["manifestRaw"])
                    _require(manifest["code_commit"] == self.running_commit, "R0_RUNNING_COMMIT")
                    grant = self.store.require_state(CapabilityAggregate.stream_id(event["grantId"]))
                    revoked = grant["grantState"] == "revoked"
                    expired = now >= manifest["expires_at_epoch"]
                    if revoked or expired:
                        if not phase["paused"]:
                            self._apply("offline_probe_observe_stop", actor, command_id+"-observed-stop", {
                                "eventType": "OfflineProbePaused", "grantId": event["grantId"],
                                "reason": "grant_revoked" if revoked else "grant_expired", "nowEpoch": now})
                        _require(False, "R0_GRANT_INACTIVE" if revoked else "R0_EXPIRED")
                    guards = self._guard_grant(event["grantId"], phase, now)
                elif (typ=="OfflineProbeHTTPObservation" and event.get("observation")=="lookup_start"
                      and phase["attempts"][event["attemptId"]].get("http",{}).get("providerTransport")):
                    _require(not self._storage_fenced.is_set(),"R0_STORAGE_FENCED")
                    guards=self._guard_lookup(event["grantId"],phase,event["attemptId"],now)
                elif typ == "OfflineProbeSettled":
                    stream = CapabilityAggregate.stream_id(event["grantId"])
                    v = self.store.aggregate_version(stream)
                    grant = self.store.require_state(stream)
                    manifest, _ = project(phase["manifestRaw"])
                    event = dict(event, grantVersionAtSettlement=v,
                                 grantStateAtSettlement=grant["grantState"],
                                 grantExpiredAtSettlement=now >= manifest["expires_at_epoch"])
                    guards = {stream: v}
                elif typ == "OfflineProbePaused" and event["reason"] in {"grant_expired", "grant_revoked"}:
                    stream = CapabilityAggregate.stream_id(event["grantId"])
                    guards = {stream: self.store.aggregate_version(stream)}
            if guards and (typ in {"OfflineProbePhaseAttached", "OfflineProbeReserved", "OfflineProbeStarted"} or
                           (typ=="OfflineProbeHTTPObservation" and event.get("observation")=="lookup_start")):
                bound_phase = event if typ == "OfflineProbePhaseAttached" else phase
                manifest, _ = project(bound_phase["manifestRaw"])
                def precommit():
                    fresh = self._now()
                    _require(now <= fresh,"R0_PRECOMMIT_TIME")
                    if (typ=="OfflineProbeHTTPObservation" and event.get("observation")=="lookup_start"
                            and manifest.get("native_count_binding") is not None):
                        self._guard_lookup(event["grantId"],bound_phase,event["attemptId"],fresh)
                    else:
                        _require(fresh < manifest["expires_at_epoch"],"R0_PRECOMMIT_TIME")
            # No retry of commands that already changed state. Even if an
            # idempotency record exists, the transition may not be repeated.
            nxt = reduce_event(state, event)
            metadata = commands.command(command_id, command_id,
                commands.fingerprint(action, event), "offline-r0", actor_id, kind,
                utc_timestamp(now))
            envelope = commands.envelope(command_id+"-ev1", STREAM, typ, event,
                                         metadata, utc_timestamp(now))
            result = self.service._commit(
                [AppendRequest(STREAM, KIND_STREAM, version, envelope, nxt)],
                metadata, dispatch=False, expected_versions=guards, authority_precommit=precommit)
            _require(result["status"] == "applied" and not result["replayed"], "R0_COMMAND_REPLAY")
            return result

    def open_account(self, *, account_id, token_limit, cost_limit, actor, command_id):
        return self._apply("offline_probe_open_account", actor, command_id, {
            "eventType":"OfflineProbeAccountOpened", "accountId":account_id,
            "tokenLimit":token_limit, "costLimit":cost_limit})

    def attach(self, *, grant_id, manifest_raw, actor_id, actor, command_id, **sources):
        now = self._now()
        m, _ = project(manifest_raw.decode())
        verify_manifest(manifest_raw, running_commit=self.running_commit,
                        expected_digest=digest(manifest_raw), manifest_id=m["manifest_id"],
                        credential_identity=m["credential_identity"], account_identity=m["account_identity"],
                        expires_at_epoch=m["expires_at_epoch"], max_open=m["max_open"], **sources)
        return self._apply("offline_probe_attach", actor, command_id, {
            "eventType":"OfflineProbePhaseAttached", "grantId":grant_id,
            "manifestRaw":manifest_raw.decode(), "actorId":actor_id, "nowEpoch":now})

    def observe_phase_end(self, grant_id, *, actor, command_id):
        """Materialize a verified expiry/revocation; not a timer or manual pause."""
        phase = self.store.require_state(STREAM)["phases"][grant_id]
        m, _ = project(phase["manifestRaw"])
        grant = self.store.require_state(CapabilityAggregate.stream_id(grant_id))
        reason = "grant_revoked" if grant["grantState"] == "revoked" else "grant_expired"
        _require(reason == "grant_revoked" or self._now() >= m["expires_at_epoch"], "R0_STOP_EVIDENCE")
        return self._apply("offline_probe_observe_stop", actor, command_id, {
            "eventType":"OfflineProbePaused", "grantId":grant_id,
            "reason":reason, "nowEpoch":self._now()})

    def reconcile_phase_ends(self, *, actor, command_id):
        """One bounded scratch supervisor tick; no thread, network or scheduler authority.

        Invoke on restart and periodically while the isolated runtime is awake.
        Already-sent attempts are not settled by this operation.
        """
        _require(actor[0] in {"governance_kernel", "human"}, "R0_SWEEP_AUTHORITY")
        with self.store.authority_section():
            state = self.store.load_state(STREAM)
            closed = []
            for grant_id, phase in (state or {"phases": {}})["phases"].items():
                if phase["paused"]:
                    continue
                m, _ = project(phase["manifestRaw"])
                _require(m["code_commit"] == self.running_commit, "R0_RUNNING_COMMIT")
                grant = self.store.require_state(CapabilityAggregate.stream_id(grant_id))
                if grant["grantState"] == "revoked" or self._now() >= m["expires_at_epoch"]:
                    self.observe_phase_end(grant_id, actor=actor, command_id=command_id+"-"+str(len(closed)))
                    closed.append(grant_id)
            return tuple(closed)

    def reconcile_startup(self, *, actor, command_id):
        """Exclusive-host startup recovery, before listening or creating workers.

        Caller must establish that the previous process is gone and that no
        other worker can own this ledger. Never infer no-send from empty wire
        data after restart. A recovery failure must prevent listener startup.
        """
        _require(actor[0] == "governance_kernel", "R0_STARTUP_AUTHORITY")
        with self.store.authority_section():
            state = self.store.load_state(STREAM)
            reconciled = []
            for gid, phase in (state or {"phases": {}})["phases"].items():
                pending = [i for i, a in phase["attempts"].items()
                           if a["state"] in {"reserved", "started"}]
                if not pending:
                    continue
                m, _ = project(phase["manifestRaw"])
                _require(m["code_commit"] == self.running_commit, "R0_RUNNING_COMMIT")
                if not phase["paused"]:
                    self._apply("offline_probe_recover", actor, command_id+"-pause-"+str(len(reconciled)), {
                        "eventType": "OfflineProbePaused", "grantId": gid,
                        "reason": "startup_recovery", "nowEpoch": self._now()})
                for i in pending:
                    latest = self.store.require_state(STREAM)["phases"][gid]["attempts"][i]
                    if latest["state"] in {"reserved", "started"}:
                        self.recover_abandoned(gid, i, actor=actor,
                            command_id=command_id+"-recover-"+str(len(reconciled)))
                    reconciled.append((gid, i))
            self.reconcile_http_lookup_attempts(actor=actor, command_id=command_id+"-lookup-recovery")
            self.reconcile_http_waits(actor=actor, command_id=command_id+"-http-expiry")
            self.reconcile_phase_ends(actor=actor, command_id=command_id+"-expiry")
            return tuple(reconciled)

    def reserve(self, grant_id, attempt_id, *, actor, command_id):
        return self._apply("offline_probe_reserve", actor, command_id, {
            "eventType":"OfflineProbeReserved", "grantId":grant_id,
            "attemptId":attempt_id, "nowEpoch":self._now()})

    def start(self, grant_id, attempt_id, *, body, actor, command_id, stream_mode=None):
        _require(type(body) is bytes, "R0_REQUEST_BYTES")
        return self._apply("offline_probe_start", actor, command_id, {
            "eventType":"OfflineProbeStarted", "grantId":grant_id, "attemptId":attempt_id,
            "requestDigest":digest(body), "nowEpoch":self._now(),
            **({"streamMode": stream_mode} if stream_mode is not None else {})})

    def pause(self, grant_id, *, actor, command_id):
        return self._apply("offline_probe_pause", actor, command_id, {
            "eventType":"OfflineProbePaused", "grantId":grant_id,
            "reason":"operator_pause", "nowEpoch":self._now()})

    def _settle(self, grant_id, attempt_id, *, outcome, tokens, cost, evidence, reason,
                actor, command_id, recovery=False):
        if reason == "send_not_attempted":
            with self._owned_streams_lock:
                transport = self._owned_streams.get((grant_id, attempt_id))
                _require(not recovery and transport is not None and not transport.started,
                         "WIRE_UNSENT_PROOF")
        return self._apply("offline_probe_recover" if recovery else "offline_probe_settle",
                           actor, command_id, {
            "eventType":"OfflineProbeSettled", "grantId":grant_id, "attemptId":attempt_id,
            "nowEpoch":self._now(), "outcome":outcome, "reportedTokens":tokens,
            "reportedCostUnits":cost, "evidenceDigest":evidence, "reason":reason,
            **({"recovered":True} if recovery and reason not in {"worker_lost", "reserved_without_start"} else {})})

    def recover_abandoned(self, grant_id, attempt_id, *, actor, command_id):
        """Governance must establish that the scratch worker is no longer running."""
        phase = self.store.require_state(STREAM)["phases"][grant_id]
        attempt = phase["attempts"][attempt_id]
        if attempt["state"] == "reserved" and attempt["startedEpoch"] is None:
            # Reducer verifies this proof again at commit. A competing start
            # cannot be settled as unsent using a stale snapshot.
            return self._settle(grant_id, attempt_id, outcome="reissue_exhausted", tokens=0,
                                cost=0, evidence=None, reason="reserved_without_start",
                                actor=actor, command_id=command_id, recovery=True)
        if _http_sse_ready(attempt) and attempt["wire"]["terminal"] != "error":
            m, plan = project(phase["manifestRaw"])
            result = wire.decision(attempt["wire"], m, plan.calls[attempt_id],
                                   None if attempt["wire"]["terminal"] is not None or wire.complete_usage(attempt["wire"]) else "worker_lost")
            return self._settle_wire(grant_id, attempt_id, result, actor, command_id, recovery=True)
        if "http" in attempt:
            return self._http_event(grant_id, attempt_id, "abandon", actor=actor, command_id=command_id)
        if "wire" in attempt:
            m, plan = project(phase["manifestRaw"])
            result = wire.decision(attempt["wire"], m, plan.calls[attempt_id],
                                   None if attempt["wire"]["terminal"] is not None or wire.complete_usage(attempt["wire"]) else "worker_lost")
            return self._settle_wire(grant_id, attempt_id, result, actor, command_id, recovery=True)
        return self._settle(grant_id, attempt_id, outcome="indeterminate", tokens=None,
                            cost=None, evidence=None, reason="worker_lost", actor=actor,
                            command_id=command_id, recovery=True)

    def _http_event(self, grant_id, attempt_id, observation, *, actor, command_id, **fields):
        if observation in {"request", "unsent"}:
            h=self.store.require_state(STREAM)["phases"][grant_id]["attempts"][attempt_id]["http"]
            with self._owned_streams_lock:
                owner = self._owned_streams.get((grant_id, attempt_id))
                from .manifest_provider_transport import DirectHTTPSRequest
                if h.get("providerTransport"):
                    valid=type(owner) is DirectHTTPSRequest and (owner.finished and owner._proof==fields if observation=="request" else not owner.started)
                else:
                    valid=type(owner) is OfflineHTTPRequest and (owner._finished and owner._proof==fields if observation=="request" else not owner.started)
                _require(valid,
                         "HTTP_REQUEST_OWNER")
        if observation in {"lookup_start", "lookup_result"}:
            h=self.store.require_state(STREAM)["phases"][grant_id]["attempts"][attempt_id]["http"]
            with self._owned_streams_lock:
                lookup = self._owned_lookups.get((grant_id, attempt_id))
                if h.get("providerTransport"):
                    from .manifest_provider_transport import DirectHTTPSRequest
                    valid=type(lookup) is DirectHTTPSRequest and (
                        (not lookup.started and lookup._lookup_start==fields) if observation=="lookup_start"
                        else lookup._lookup_observation==fields)
                else:
                    valid=type(lookup) is OfflineGenerationLookup and (observation=="lookup_result" or not lookup.started)
                _require(valid,"HTTP_LOOKUP_OWNER")
        action = ("offline_probe_http_observe" if observation in {"head", "error", "stream_error", "request", "unsent"}
                  else "offline_probe_http_close" if observation == "abandon"
                  else "offline_probe_http_reconcile")
        return self._apply(action, actor, command_id, {
            "eventType": "OfflineProbeHTTPObservation", "grantId": grant_id,
            "attemptId": attempt_id, "observation": observation, "nowEpoch": self._now(), **fields})

    def execute_http_error_fixture(self, grant_id, attempt_id, *, body, response, actor, command_id, stream=False):
        """Internal AF_UNIX fixture only; no provider route, credentials or IPC exposure.

        The connected fixture supplies HTTP bytes. This lane observes a response
        to the digest-bound scratch start; it does not claim a provider send.
        """
        _require(type(response) is OfflineHTTPResponse and not response.closed
                 and not response.head_attempted, "HTTP_FIXTURE_STATE")
        _require(type(stream) is bool, "HTTP_FIXTURE_MODE")
        started = False
        try:
            self.start(grant_id, attempt_id, body=body, actor=actor,
                       command_id=command_id+"-start", stream_mode="offline_http_sse_v1" if stream else "offline_http_error_v1")
            started = True
            return self._read_http_fixture(grant_id, attempt_id, response=response,
                                           actor=actor, command_id=command_id, stream=stream)
        except Exception as primary:
            if started or not isinstance(primary, ManifestDenied):
                self._record_worker_fault(grant_id, actor, command_id, primary)
            raise
        finally:
            response.close()

    def _read_http_fixture(self, grant_id, attempt_id, *, response, actor, command_id, stream, sent=None):
        try:
            response.read_head(clock=self._now)
        except (ManifestDenied, OSError, http.client.HTTPException, ValueError):
            pass
        head = response.observed_head
        if head is not None:
            self._http_event(grant_id, attempt_id, "head", actor=actor, command_id=command_id+"-head",
                             status=head.status, generationId=head.generation_id,
                             contentType=head.content_type, observedEpoch=head.observed_epoch,
                             **({"framingValid": response.head is not None} if stream else {}))
        attempt = self.store.require_state(STREAM)["phases"][grant_id]["attempts"][attempt_id]
        if _http_sse_ready(attempt):
            return self._consume_http_sse(grant_id, attempt_id, response=response, actor=actor,
                                          command_id=command_id, sent=sent)
        if head is not None and 400 <= head.status <= 599:
            raw, complete = response.read_error() if response.head is not None else (b"", False)
            response.close()
            return self._http_event(grant_id, attempt_id, "error", actor=actor, command_id=command_id+"-error",
                                    dataBase64=base64.b64encode(raw).decode(), bodyComplete=complete)
        response.close()
        return self._http_event(grant_id, attempt_id, "abandon", actor=actor, command_id=command_id+"-abandon")

    def execute_http_request_fixture(self, grant_id, attempt_id, *, body, transport, actor, command_id,
                                     local_timeout=None):
        """Single CAPT-owned AF_UNIX send; no provider, key, TCP or TLS.

        The first byte attempt is inside the same store authority section as
        the final grant check. Partial-send faults retain the possible-send
        hold. The peer must independently establish the actual request bytes.
        """
        _require(type(transport) is OfflineHTTPRequest and not transport.started
                 and not transport.closed and transport._peer is None, "HTTP_REQUEST_STATE")
        _require(type(body) is bytes, "R0_REQUEST_BYTES")
        request_header(len(body))
        started = owned = False
        try:
            phase = self.store.require_state(STREAM)["phases"][grant_id]
            _, plan = project(phase["manifestRaw"])
            call = plan.calls[attempt_id]
            timeout = call.execution_seconds if local_timeout is None else local_timeout
            _require(type(timeout) in {int,float} and 0 < timeout <= call.execution_seconds, "HTTP_DEADLINE")
            # The fixture handshake conveys no approved request bytes. It is
            # bounded and verified before the possible-send start event.
            if transport._tls:
                transport.qualify_tls(deadline=time.monotonic()+min(timeout,5))
            self.start(grant_id, attempt_id, body=body, actor=actor, command_id=command_id+"-start",
                       stream_mode="offline_https_request_v3" if transport._tls else "offline_http_request_v1")
            started = True
            with self._owned_streams_lock:
                self._owned_streams[(grant_id, attempt_id)] = transport
            owned = True
            return self._execute_started_http_request(grant_id, attempt_id, body=body, transport=transport,
                actor=actor, command_id=command_id, timeout=timeout)
        except Exception as primary:
            if started or not isinstance(primary, ManifestDenied):
                self._record_worker_fault(grant_id, actor, command_id, primary)
            raise
        finally:
            if owned:
                with self._owned_streams_lock:
                    self._owned_streams.pop((grant_id, attempt_id), None)
            transport.close()

    def _execute_started_http_request(self, grant_id, attempt_id, *, body, transport, actor, command_id,
                                      timeout, local_stop=None):
        """Single-owner continuation after coordinated durable start."""
        deadline = time.monotonic() + timeout
        with self.store.authority_section():
            try:
                state = self.store.require_state(STREAM)
                phase = state["phases"][grant_id]
                fresh = self._now()
                self._guard_grant(grant_id, phase, fresh)
                if phase["attempts"][attempt_id]["http"].get("providerTransport"):
                    self._guard_transport_credential(phase,transport)
                    manifest,plan=project(phase["manifestRaw"])
                    call=plan.calls[attempt_id]
                    _require(fresh+call.execution_seconds+600<=manifest["expires_at_epoch"],
                             "R0_PROVIDER_EXPIRY_MARGIN")
                    _require(call.role=="probe" or all(
                        phase["attempts"].get(c.invocation_id,{}).get("startedEpoch") is not None
                        for c in plan.calls.values() if c.role!="probe"),"R0_BURST_PRESTART_REQUIRED")
                _require(not self._storage_fenced.is_set() and (local_stop is None or not local_stop.is_set())
                         and not _account_fenced(state,phase["accountId"])
                         and not phase["paused"] and fresh >= phase["lastEpoch"]
                         and phase["attempts"][attempt_id]["state"] == "started", "R0_DISPATCH_FENCED")
            except ManifestDenied:
                transport.close()
                self._http_event(grant_id, attempt_id, "unsent", actor=actor, command_id=command_id+"-unsent")
                return self.store.require_state(STREAM)["phases"][grant_id]["attempts"][attempt_id]["receipt"]
            try:
                from .manifest_provider_transport import DirectHTTPSRequest
                if type(transport) is DirectHTTPSRequest:
                    transport.begin(body=body,deadline=deadline)
                else:
                    transport.begin(body, deadline=deadline)
            except (OSError, TimeoutError):
                transport.close()
                self._http_event(grant_id, attempt_id, "abandon", actor=actor, command_id=command_id+"-send-fault")
                return self.store.require_state(STREAM)["phases"][grant_id]["attempts"][attempt_id]["receipt"]
        sent = time.monotonic()
        try:
            proof = transport.finish()
        except (OSError, TimeoutError):
            transport.close()
            self._http_event(grant_id, attempt_id, "abandon", actor=actor, command_id=command_id+"-send-fault")
            return self.store.require_state(STREAM)["phases"][grant_id]["attempts"][attempt_id]["receipt"]
        # Take the answer off the network from now on. Its deadline is judged
        # at arrival, however long the ledger needs for 96 calls at once.
        response = None
        try:
            response = transport.response()
        except ManifestDenied:
            transport.close()
        try:
            self._http_event(grant_id, attempt_id, "request", actor=actor, command_id=command_id+"-request", **proof)
            if response is None:
                self._http_event(grant_id, attempt_id, "abandon", actor=actor, command_id=command_id+"-deadline")
                return self.store.require_state(STREAM)["phases"][grant_id]["attempts"][attempt_id]["receipt"]
            self._read_http_fixture(grant_id, attempt_id, response=response, actor=actor,
                                    command_id=command_id, stream=True, sent=sent)
            attempt = self.store.require_state(STREAM)["phases"][grant_id]["attempts"][attempt_id]
            return attempt["receipt"] or {"attemptId": attempt_id, "status": "record_wait", "probePassed": False}
        finally:
            if response is not None:
                response.close()

    def _consume_http_sse(self, grant_id, attempt_id, *, response, actor, command_id, sent=None):
        """Transfer-decoded SSE from a qualified 200 head; never a send API."""
        fault = None
        while True:
            phase = self.store.require_state(STREAM)["phases"][grant_id]
            w = phase["attempts"][attempt_id]["wire"]
            if w["terminal"] is not None:
                break
            remaining = w["byteLimit"] - w["bytes"]
            if remaining <= 0 or w["sequence"] >= w["chunkLimit"]:
                fault = "wire_bound"
                break
            try:
                raw = response.read_batch(min(wire.CHUNK_LIMIT, remaining))
            except ManifestDenied:
                fault = "wire_bound"
                break
            except TimeoutError:
                fault = "deadline"
                break
            except (OSError, http.client.HTTPException, ValueError):
                fault = "connection_lost"
                break
            if not raw:
                fault = "connection_lost"
                break
            seq = w["sequence"] + 1
            received = None if sent is None else response.received_ms(sent)
            self._apply("offline_probe_wire_chunk", actor, command_id+"-chunk-"+str(seq), {
                "eventType":"OfflineProbeWireChunk", "grantId":grant_id, "attemptId":attempt_id,
                "nowEpoch":self._now(), "sequence":seq, "dataBase64":wire.encode(raw),
                **({} if received is None else {"receivedMs": received})})
        response.close()
        phase = self.store.require_state(STREAM)["phases"][grant_id]
        w = phase["attempts"][attempt_id]["wire"]
        if w["terminal"] == "error":
            self._http_event(grant_id, attempt_id, "stream_error", actor=actor, command_id=command_id+"-error")
            return self.store.require_state(STREAM)["phases"][grant_id]["attempts"][attempt_id]["receipt"]
        m, plan = project(phase["manifestRaw"])
        if self._now() < phase["lastEpoch"]:
            fault = "clock_disagreement"
        return self._settle_wire(grant_id, attempt_id, wire.decision(w,m,plan.calls[attempt_id],fault),
                                 actor, command_id+"-settle")

    def execute_http_lookup_fixture(self, grant_id, attempt_id, *, transport, actor, command_id):
        """One bounded generation GET to an independently owned local TLS peer.

        Only governance can query. Generation and peer digest come from the
        durable request/error, not caller fields. This is not a provider lookup.
        """
        _require(actor[0] == "governance_kernel", "HTTP_LOOKUP_AUTHORITY")
        _require(type(transport) is OfflineGenerationLookup and transport._tls and not transport.started
                 and not transport.closed, "HTTP_LOOKUP_STATE")
        owned = False
        try:
            with self._owned_streams_lock:
                _require((grant_id, attempt_id) not in self._owned_lookups, "HTTP_LOOKUP_OWNER")
                self._owned_lookups[(grant_id, attempt_id)] = transport
                owned = True
            _require(not self._storage_fenced.is_set(), "R0_STORAGE_FENCED")
            attempt = self.store.require_state(STREAM)["phases"][grant_id]["attempts"][attempt_id]
            h = attempt.get("http", {})
            waiting = h.get("wait")
            _require(h.get("lookupRequired") and waiting and waiting["generation_id"] and h["request"],
                     "HTTP_LOOKUP_STATE")
            generation = waiting["generation_id"]
            deadline = time.monotonic()+5
            transport.qualify_tls(deadline=deadline)
            _require(transport._tls_proof["tlsPeerDigest"] == h["request"]["tlsPeerDigest"], "HTTP_LOOKUP_IDENTITY")
            seq = len(h["lookupAttempts"])+1
            self._http_event(grant_id, attempt_id, "lookup_start", actor=actor, command_id=command_id+"-start",
                             lookupSequence=seq, lookupRequestDigest=digest(lookup_frame(generation)),
                             tlsPeerDigest=transport._tls_proof["tlsPeerDigest"])
            status, raw, complete = None, b"", False
            try:
                transport.begin_lookup(generation, deadline=deadline)
                transport.finish()
                response = transport.response()
                try:
                    response.read_head(clock=self._now)
                    raw, complete = response.read_bounded_body()
                except (ManifestDenied, OSError, http.client.HTTPException, ValueError):
                    pass
                finally:
                    if response.observed_head is not None:
                        status = response.observed_head.status
                    response.close()
            except (ManifestDenied, OSError, http.client.HTTPException, ValueError):
                pass
            transport.close()
            self._http_event(grant_id, attempt_id, "lookup_result", actor=actor, command_id=command_id+"-result",
                             lookupSequence=seq, lookupStatus=status, dataBase64=base64.b64encode(raw).decode(),
                             bodyComplete=complete)
            return self.store.require_state(STREAM)["phases"][grant_id]["attempts"][attempt_id]["http"]["lookupAttempts"][-1]
        except Exception as primary:
            if not isinstance(primary, ManifestDenied):
                self._storage_fenced.set()
            raise
        finally:
            if owned:
                with self._owned_streams_lock:
                    self._owned_lookups.pop((grant_id, attempt_id), None)
            transport.close()

    def reconcile_http_lookup_attempts(self, *, actor, command_id):
        _require(actor[0] == "governance_kernel", "R0_STARTUP_AUTHORITY")
        with self.store.authority_section():
            state = self.store.load_state(STREAM) or {"phases": {}}
            done = []
            for gid, phase in state["phases"].items():
                for aid, a in phase["attempts"].items():
                    entries = a.get("http", {}).get("lookupAttempts", [])
                    if entries and entries[-1]["outcome"] is None:
                        self._http_event(gid, aid, "lookup_abandon", actor=actor, command_id=command_id+"-"+str(len(done)),
                                         lookupSequence=entries[-1]["sequence"])
                        done.append((gid,aid))
            return tuple(done)

    def observe_http_record_fixture(self, grant_id, attempt_id, *, status, raw, actor, command_id):
        """Governance-only synthetic record ingestion; no authenticated lookup yet."""
        _require(type(raw) is bytes and len(raw) <= 131072, "HTTP_BODY_BOUND")
        return self._http_event(grant_id, attempt_id, "record", actor=actor, command_id=command_id,
                                status=status, dataBase64=base64.b64encode(raw).decode())

    def reconcile_http_waits(self, *, actor, command_id):
        _require(actor[0] == "governance_kernel", "R0_STARTUP_AUTHORITY")
        with self.store.authority_section():
            state = self.store.load_state(STREAM) or {"phases": {}}
            done = []
            for gid, phase in state["phases"].items():
                for aid, a in phase["attempts"].items():
                    w = a.get("http", {}).get("wait")
                    n=a.get("http",{}).get("nativeRecordWait")
                    observation=None
                    if a["state"] == "record_wait" and w and self._now() >= w["cutoff_epoch"]:
                        observation="expire"
                    elif n and n["outcome"]=="pending" and self._now()>=n["ended_epoch"]+600:
                        observation="expire"
                    if observation:
                        self._http_event(gid, aid, observation, actor=actor,
                                         command_id=command_id+"-"+str(len(done)))
                        done.append((gid, aid))
            return tuple(done)

    def _settle_wire(self, grant_id, attempt_id, result, actor, command_id, recovery=False):
        outcome, tokens, cost, evidence, reason = result
        self._settle(grant_id, attempt_id, outcome=outcome, tokens=tokens, cost=cost,
                     evidence=evidence, reason=reason, actor=actor, command_id=command_id,
                     recovery=recovery)
        return self.store.require_state(STREAM)["phases"][grant_id]["attempts"][attempt_id]["receipt"]

    def execute_stream(self, grant_id, attempt_id, *, body, transport, actor, command_id,
                       local_timeout=None):
        """One offline pipe request, admitted before this worker can send."""
        _require(type(transport) is OfflinePipe and not transport.started and not transport.closed,
                 "WIRE_TRANSPORT_ONLY")
        owned = False
        try:
            phase = self.store.require_state(STREAM)["phases"][grant_id]
            _, plan = project(phase["manifestRaw"])
            call = plan.calls[attempt_id]
            if local_timeout is not None:
                _require(type(local_timeout) in {int, float} and 0 < local_timeout <= call.execution_seconds,
                         "WIRE_TIMEOUT")
            self.start(grant_id, attempt_id, body=body, actor=actor, command_id=command_id+"-start",
                       stream_mode="offline_pipe_sse_v2")
            with self._owned_streams_lock:
                self._owned_streams[(grant_id, attempt_id)] = transport
            owned = True
            return self._execute_started_stream(grant_id, attempt_id, body=body, transport=transport,
                actor=actor, command_id=command_id, timeout=local_timeout or call.execution_seconds)
        except Exception as primary:
            if not isinstance(primary, ManifestDenied):
                self._record_worker_fault(grant_id, actor, command_id, primary)
            raise
        finally:
            if owned:
                with self._owned_streams_lock:
                    self._owned_streams.pop((grant_id, attempt_id), None)
            close_transports((transport,))

    def _record_worker_fault(self, grant_id, actor, command_id, primary):
        self._storage_fenced.set()
        try:
            phase = self.store.require_state(STREAM)["phases"][grant_id]
            if not phase["paused"]:
                self._apply("offline_probe_worker_stop", actor, command_id+"-worker-stop", {
                    "eventType": "OfflineProbePaused", "grantId": grant_id,
                    "reason": "worker_fault", "nowEpoch": self._now()})
        except Exception as secondary:
            primary._r0_cleanup_errors = (*getattr(primary, "_r0_cleanup_errors", ()), type(secondary).__name__)
            return False
        return True

    def _settle_unsent(self, grant_id, attempt_id, transport, actor, command_id):
        # Only the original owner of this one-shot transport can assert this.
        # No restart path may use this witness; a failed send remains possible-send.
        with self._owned_streams_lock:
            _require(self._owned_streams.get((grant_id, attempt_id)) is transport
                     and not transport.started, "WIRE_UNSENT_PROOF")
        from .manifest_provider_transport import DirectHTTPSRequest
        if type(transport) in {OfflineHTTPRequest,DirectHTTPSRequest}:
            transport.close()
            self._http_event(grant_id, attempt_id, "unsent", actor=actor, command_id=command_id)
            return self.store.require_state(STREAM)["phases"][grant_id]["attempts"][attempt_id]["receipt"]
        phase = self.store.require_state(STREAM)["phases"][grant_id]
        m, plan = project(phase["manifestRaw"])
        state = phase["attempts"][attempt_id]["wire"]
        return self._settle_wire(grant_id, attempt_id,
            wire.decision(state, m, plan.calls[attempt_id], "send_not_attempted"),
            actor, command_id)

    def execute_burst_streams(self, grant_id, *, requests, actor, command_id):
        """Prestart the entire exact R0 burst before any peer can receive bytes.

        No partial start is resumed after failure. Holds remain conservative.
        This method is offline-only; request peers must be caller-owned pipes.
        """
        return self._execute_burst(grant_id, requests=requests, actor=actor, command_id=command_id, https=False)

    def execute_https_burst_fixture(self, grant_id, *, requests, actor, command_id):
        """Exact 96-wide local TLS burst; never a provider-enabled grant."""
        return self._execute_burst(grant_id, requests=requests, actor=actor, command_id=command_id, https=True)

    def _execute_burst(self, grant_id, *, requests, actor, command_id, https, provider=False):
        entries = tuple(requests)
        phase = self.store.require_state(STREAM)["phases"][grant_id]
        m, plan = project(phase["manifestRaw"])
        expected = tuple(c for c in sorted(plan.calls.values(), key=lambda c: c.sequence)
                         if c.role != "probe")
        _require(len(entries) == len(expected) == 96 and m["max_open"] == 96, "R0_BURST_SIZE")
        _require(all(type(entry) is tuple and len(entry) == 3 for entry in entries), "R0_BURST_ENTRY")
        from .manifest_provider_transport import DirectHTTPSRequest
        _require(provider==(m.get("mode")=="provider-only"),"R0_PROVIDER_STREAM_MODE")
        if provider:
            _require(https and all(type(t) is DirectHTTPSRequest and t._peer is not None
                                   for _,_,t in entries),"R0_PROVIDER_TRANSPORT_OWNER")
            with self._owned_streams_lock:
                _require(all(self._owned_streams.get((grant_id,i)) is t for i,_,t in entries),
                         "R0_PROVIDER_TRANSPORT_OWNER")
        else:
            _require(all(type(t) is OfflineHTTPRequest and t._tls and t._peer is None
                         if https else type(t) is OfflinePipe for _, _, t in entries),"WIRE_TRANSPORT_ONLY")
        _require(len({id(t) for _,_,t in entries})==len(entries),"WIRE_TRANSPORT_ONLY")
        owned_starts = set()
        try:
            _require(all(i == c.invocation_id and type(body) is bytes and digest(body) == c.request_hash
                         and phase["attempts"].get(i, {}).get("state") == "reserved"
                         and not t.started and not t.closed
                         for (i, body, t), c in zip(entries, expected)), "R0_BURST_BINDING")
            def fail_before_release(primary, stage):
                # Only the coordinator can release the barrier. Before release,
                # no worker can enter the send continuation, including a worker
                # queued by a submit() that itself raised.
                self._record_worker_fault(grant_id, actor, command_id+"-"+stage, primary)
                for (i, _, transport), c in zip(entries, expected):
                    if i not in owned_starts:
                        continue
                    try:
                        attempt = self.store.require_state(STREAM)["phases"][grant_id]["attempts"][i]
                        if attempt["state"] == "started":
                            self._settle_unsent(grant_id, i, transport, actor,
                                                command_id+"-unsent-"+str(c.sequence))
                    except Exception as secondary:
                        primary._r0_cleanup_errors = (*getattr(primary, "_r0_cleanup_errors", ()), type(secondary).__name__)

            try:
                if https and not provider:
                    # TLS handshakes only, with no request body before all
                    # connections are qualified and all starts are durable.
                    for (_, body, transport), c in zip(entries, expected):
                        request_header(len(body))
                        transport.qualify_tls(deadline=time.monotonic()+min(c.execution_seconds,5))
                for (i, body, transport), c in zip(entries, expected):
                    self.start(grant_id, i, body=body, actor=actor,
                               command_id=command_id+"-"+str(c.sequence)+"-start",
                               stream_mode=("provider_https_v1" if provider else
                                            "offline_https_request_v3" if https else "offline_pipe_sse_v2"))
                    with self._owned_streams_lock:
                        self._owned_streams[(grant_id, i)] = transport
                    owned_starts.add(i)
            except Exception as primary:
                fail_before_release(primary, "prestart")
                raise
            # Include the coordinator as a participant: even if a submit
            # enqueues work and then raises, the workers cannot send.
            release = Barrier(len(entries) + 1, timeout=30)
            stopped = Event()
            stop_lock = Lock()
            def worker(entry, call):
                i, body, transport = entry
                try:
                    release.wait()
                    continuation = self._execute_started_http_request if https else self._execute_started_stream
                    return continuation(
                        grant_id, i, body=body, transport=transport, actor=actor,
                        command_id=command_id+"-"+str(call.sequence), timeout=call.execution_seconds,
                        local_stop=stopped)
                except Exception as primary:
                    # Keep every sibling result. Never convert a worker error
                    # into a terminal ledger receipt or release possible-send
                    # liability. Fence new sends even if pause persistence fails.
                    stopped.set()
                    self._storage_fenced.set()
                    secondary = None
                    paused = False
                    receipt = None
                    with stop_lock:
                        try:
                            phase = self.store.require_state(STREAM)["phases"][grant_id]
                            if not phase["paused"]:
                                self._apply("offline_probe_worker_stop", actor,
                                    command_id+"-worker-stop-"+str(call.sequence), {
                                        "eventType":"OfflineProbePaused", "grantId":grant_id,
                                        "reason":"worker_fault", "nowEpoch":self._now()})
                            paused = True
                            attempt = self.store.require_state(STREAM)["phases"][grant_id]["attempts"][i]
                            if not transport.started and attempt["state"] == "started":
                                receipt = self._settle_unsent(grant_id, i, transport, actor,
                                    command_id+"-unsent-"+str(call.sequence))
                            else:
                                receipt = attempt["receipt"]
                        except Exception as exc:
                            secondary = type(exc).__name__
                    return {"attemptId":i, "status":"worker_fault", "probePassed":False,
                            "receipt":receipt, "errorType":type(primary).__name__,
                            "pauseRecorded":paused, "secondaryErrorType":secondary,
                            "cleanupErrorTypes":list(getattr(primary,"_r0_cleanup_errors",()))}

            launched = False
            try:
                with ThreadPoolExecutor(max_workers=len(entries)) as pool:
                    try:
                        tasks = [pool.submit(worker, entry, call) for entry, call in zip(entries, expected)]
                        # After this succeeds workers may send. Never use
                        # coordinator-level unsent proof beyond this boundary.
                        release.wait()
                        launched = True
                    except BaseException:
                        stopped.set()
                        self._storage_fenced.set()
                        release.abort()
                        raise
                    return tuple(task.result() for task in tasks)
            except Exception as primary:
                if not launched:
                    # Also covers executor construction failure, before any
                    # worker existed. Aborting is safe and idempotent.
                    release.abort()
                    fail_before_release(primary, "launch")
                else:
                    self._record_worker_fault(grant_id, actor, command_id+"-pool", primary)
                raise
        finally:
            with self._owned_streams_lock:
                for i in owned_starts:
                    self._owned_streams.pop((grant_id, i), None)
            close_transports(t for _, _, t in entries)

    def _execute_started_stream(self, grant_id, attempt_id, *, body, transport, actor, command_id, timeout,
                                local_stop=None):
        """Private single-owner continuation; never a public resume/send API."""
        try:
            phase = self.store.require_state(STREAM)["phases"][grant_id]
            m, plan = project(phase["manifestRaw"])
            call = plan.calls[attempt_id]
            deadline = time.monotonic() + timeout
            fault = None
            try:
                state = self.store.require_state(STREAM)
                phase = state["phases"][grant_id]
                fresh = self._now()
                self._guard_grant(grant_id, phase, fresh)
                _require(not _account_fenced(state, phase["accountId"]), "R0_ACCOUNT_FENCED")
                _require(fresh >= phase["lastEpoch"] and not phase["paused"] and phase["attempts"][attempt_id]["state"] == "started",
                         "R0_DISPATCH_FENCED")
            except ManifestDenied:
                fault = "dispatch_fenced"
            if fault == "dispatch_fenced" or self._storage_fenced.is_set() or (local_stop is not None and local_stop.is_set()):
                return self._settle_unsent(grant_id, attempt_id, transport, actor, command_id+"-unsent")
            if fault is None:
                try:
                    transport.send(body, deadline)
                except PipeDeadline:
                    fault = "deadline"
                except OSError:
                    fault = "connection_lost"
            while fault is None:
                state = self.store.require_state(STREAM)["phases"][grant_id]["attempts"][attempt_id]["wire"]
                if state["terminal"] is not None:
                    break
                remaining = state["byteLimit"] - state["bytes"]
                if state["sequence"] >= state["chunkLimit"] or remaining <= 0:
                    fault = "wire_bound"
                    break
                raw, pending_fault = transport.read_batch(deadline, min(wire.CHUNK_LIMIT, remaining))
                if not raw:
                    fault = pending_fault or "connection_lost"
                    break
                seq = state["sequence"] + 1
                # A storage exception propagates: possible-send hold remains for
                # recovery; never synthesize a terminal record on failed persistence.
                self._apply("offline_probe_wire_chunk", actor, command_id+"-chunk-"+str(seq), {
                    "eventType":"OfflineProbeWireChunk", "grantId":grant_id, "attemptId":attempt_id,
                    "nowEpoch":self._now(), "sequence":seq, "dataBase64":wire.encode(raw)})
                # A terminal event in the bytes already received beats a later
                # EOF or flush timeout. Decide only from durable parser state.
                state = self.store.require_state(STREAM)["phases"][grant_id]["attempts"][attempt_id]["wire"]
                if state["terminal"] is None:
                    fault = pending_fault
            phase = self.store.require_state(STREAM)["phases"][grant_id]
            state = phase["attempts"][attempt_id]["wire"]
            if self._now() < phase["lastEpoch"]:
                fault = "clock_disagreement"
            return self._settle_wire(grant_id, attempt_id, wire.decision(state,m,call,fault),
                                     actor, command_id+"-settle")
        finally:
            close_transports((transport,))

    def execute(self, grant_id, attempt_id, *, body, provider, actor, command_id):
        """Invoke exactly one synthetic provider callback after a fresh durable start.

        No general transport adapter is supplied. Host-side isolation and exclusive
        recovery authority are still qualification obligations.
        """
        self.start(grant_id, attempt_id, body=body, actor=actor, command_id=command_id+"-start")
        p = self.store.require_state(STREAM)["phases"][grant_id]
        m, plan = project(p["manifestRaw"])
        call = plan.calls[attempt_id]
        started = p["attempts"][attempt_id]["startedEpoch"]
        reason, outcome, tokens, cost, evidence = "connection_lost", "indeterminate", None, None, None
        try:
            # A started record is a conservative possible-send boundary.
            # Check again after commit before calling even the synthetic adapter.
            fresh = self._now()
            self._guard_grant(grant_id, p, fresh)
            state = self.store.require_state(STREAM)
            latest = state["phases"][grant_id]
            _require(not _account_fenced(state, latest["accountId"]), "R0_ACCOUNT_FENCED")
            _require(not latest["paused"] and latest["attempts"][attempt_id]["state"] == "started"
                     and fresh >= latest["lastEpoch"], "R0_DISPATCH_FENCED")
        except Exception:
            self._settle(grant_id, attempt_id, outcome="indeterminate", tokens=None, cost=None,
                         evidence=None, reason="dispatch_fenced", actor=actor,
                         command_id=command_id+"-settle")
            return self.store.require_state(STREAM)["phases"][grant_id]["attempts"][attempt_id]["receipt"]
        try:
            result = provider(body, call.execution_seconds)
            _require(isinstance(result, SyntheticResult), "R0_SYNTHETIC_RESULT")
            now = self._now()
            if now < started or now < self.store.require_state(STREAM)["phases"][grant_id]["lastEpoch"]:
                reason = "clock_disagreement"
            elif result.first_event == "deadline" or now - started >= call.execution_seconds:
                reason, outcome = "deadline", "failed"
            elif result.first_event == "connection_lost":
                reason = "connection_lost"
            elif result.first_event == "terminal_error":
                # A callback is not provider-side proof of zero. Positive
                # observations still establish that generation occurred.
                reason = "terminal_error"
                for value in (result.reported_tokens, result.reported_cost_units):
                    if value is not None:
                        _integer(value)
                outcome = "failed" if (result.reported_tokens or 0) > 0 or (result.reported_cost_units or 0) > 0 else "indeterminate"
                tokens, cost = result.reported_tokens, result.reported_cost_units
            elif result.first_event in {"complete", "price_or_route_refusal"}:
                evidence = digest(result.response)
                tokens, cost = result.reported_tokens, result.reported_cost_units
                for value in (tokens, cost):
                    if value is not None:
                        _integer(value)
                if result.first_event == "price_or_route_refusal":
                    reason, outcome = "price_or_route_refusal", "failed" if (tokens or 0) > 0 or (cost or 0) > 0 else "indeterminate"
                elif ((result.model is not None and result.model not in m["accepted_model_names"])
                      or (result.endpoint is not None and result.endpoint not in m["accepted_provider_names"])):
                    reason, outcome = "route_mismatch", "failed"
                elif tokens is None or cost is None:
                    reason, outcome = "unknown_usage", "failed"
                elif tokens == 0:
                    reason, outcome, tokens, cost = "zero_usage", "failed", None, None
                elif cost * call.token_limit > tokens * call.max_cost_units:
                    reason, outcome = "price_overrun", "failed"
                elif (result.model in m["accepted_model_names"] and result.endpoint in m["accepted_provider_names"]
                      and type(result.overhead_tokens) is int and 0 <= result.overhead_tokens <= call.overhead_tokens
                      and tokens <= call.token_limit and cost <= call.max_cost_units):
                    reason, outcome = "complete", "passed"
                else:
                    reason, outcome = "invalid_response", "failed"
            else:
                reason = "connection_lost"
        except Exception:
            # Unknown provider outcome, never leak arbitrary exception text.
            now = self._now()
            reason, outcome = ("deadline", "failed") if now - started >= call.execution_seconds else ("connection_lost", "indeterminate")
            tokens, cost, evidence = None, None, None
        self._settle(grant_id, attempt_id, outcome=outcome, tokens=tokens, cost=cost,
                     evidence=evidence, reason=reason, actor=actor, command_id=command_id+"-settle")
        return self.store.require_state(STREAM)["phases"][grant_id]["attempts"][attempt_id]["receipt"]
