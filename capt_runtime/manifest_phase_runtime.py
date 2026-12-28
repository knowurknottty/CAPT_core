"""Trusted, offline-only lifecycle. No driver or transport entrypoint."""
import base64
from . import commands
from .aggregates import CapabilityAggregate, HumanApprovalAggregate
from .aggregates.manifest_phase import EVENTS,KIND_STREAM,stream_id,source_bytes,decode,reduce_event
from .authority import require_authority
from .manifest_execution_contract import _require,digest,_integer
from .manifest_external_approval import ApprovalVerifier
from .manifest_phase_authority import verify_authority
from .manifest_probe_authority import utc_timestamp
from .store import AppendRequest

ACTIVE={"ManifestPhaseAttached","ManifestPhaseReserved","ManifestPhaseStarted"}

def encode(raw):
    _require(type(raw) is bytes,"MEA_PHASE_BYTES")
    return base64.b64encode(raw).decode()

def guard(s,load,verifier,commit,now):
    g=load(CapabilityAggregate.stream_id(s["grantId"]))
    _require(g is not None,"MEA_PHASE_GRANT")
    a=load(HumanApprovalAggregate.stream_id(g["approvalRequestId"]))
    _require(a is not None and verifier.key_digest==s["operatorKeyDigest"],"MEA_PHASE_OPERATOR_KEY")
    raw,schedule,calls=source_bytes(s)
    verify_authority(raw=raw,schedule=schedule,call_list=calls,grant=g,approval=a,verifier=verifier,
                     signature=s["signature"],running_commit=commit,actor_id=s["actorId"],
                     account_id=s["accountId"],now=now)
    return (CapabilityAggregate.stream_id(s["grantId"]),HumanApprovalAggregate.stream_id(g["approvalRequestId"]))

def validate_context(current,envelope,load):
    e=envelope["payload"]; typ=e["eventType"]; a=envelope["actor"]
    require_authority(EVENTS[typ],a["kind"])
    _require(envelope["streamId"]==stream_id(e["grantId"])
             and envelope["occurredAt"]==utc_timestamp(e["nowEpoch"]),"MEA_PHASE_ENVELOPE")
    s=e if typ=="ManifestPhaseAttached" else current
    if a["kind"]=="execution_plane":
        _require(a["actorId"]==s["actorId"],"MEA_PHASE_SUBJECT")
    if typ in ACTIVE:
        verifier=ApprovalVerifier(trusted_public_key=decode(s["operatorPublicKey"]),
                                  expected_key_digest=s["operatorKeyDigest"])
        guard(s,load,verifier,s["runningCommit"],e["nowEpoch"])

class ManifestPhaseRuntime:
    def __init__(self,service):
        self.service=service; self.store=service.store
        self.verifier=service._manifest_phase_verifier
        self.commit=service._manifest_phase_commit
        self.clock=service._manifest_phase_clock
        # A new process / runtime instance never inherits dispatch readiness.
        # Only successful attachment by this instance opens the offline lane.
        self._attached=set()
        self._storage_fenced=False
        _require(type(self.verifier) is ApprovalVerifier and callable(self.clock),"MEA_PHASE_HOST_NOT_CONFIGURED")

    def _apply(self,event,actor,command_id):
        typ=event["eventType"]; action=EVENTS[typ]
        require_authority(action,actor[0])
        with self.store.authority_section():
            now=_integer(self.clock(),1,253402300799)
            e=dict(event,nowEpoch=now)
            sid=stream_id(e["grantId"])
            current=self.store.load_state(sid); version=self.store.aggregate_version(sid)
            s=e if typ=="ManifestPhaseAttached" else current
            _require(s is not None,"MEA_PHASE_STATE")
            _require(s["operatorKeyDigest"]==self.verifier.key_digest and s["runningCommit"]==self.commit,
                     "MEA_PHASE_HOST_IDENTITY")
            if actor[0]=="execution_plane":
                _require(actor[1]==s["actorId"],"MEA_PHASE_SUBJECT")
                _require(not self._storage_fenced,"MEA_PHASE_STORAGE_FENCED")
                _require(e["grantId"] in self._attached,"MEA_PHASE_RECOVERY_REQUIRED")
            guards={}
            if typ in ACTIVE:
                guards={i:self.store.aggregate_version(i) for i in guard(s,self.store.load_state,self.verifier,self.commit,now)}
            nxt=reduce_event(current,e)
            meta=commands.command(command_id,command_id,commands.fingerprint(action,e),"manhattan-offline-phase",
                                  actor[1],actor[0],utc_timestamp(now))
            env=commands.envelope(command_id+"-ev1",sid,typ,e,meta,utc_timestamp(now))
            def precommit():
                # Strict timestamp equality avoids a commit beyond signed time.
                _require(self.clock()==now,"MEA_PHASE_CLOCK_CHANGED")
            try:
                result=self.service._commit([AppendRequest(sid,KIND_STREAM,version,env,nxt)],meta,
                        dispatch=False,expected_versions=guards,authority_precommit=precommit)
                _require(result["status"]=="applied" and not result["replayed"],"MEA_PHASE_COMMAND_REPLAY")
            except Exception:
                self._storage_fenced=True
                raise
            if typ=="ManifestPhaseAttached": self._attached.add(e["grantId"])
            if typ in {"ManifestPhasePaused","ManifestPhaseRecovered"}: self._attached.discard(e["grantId"])
            return result

    def attach(self,*,grant_id,manifest_raw,schedule,call_list,signature,account_id,actor_id,actor,command_id):
        return self._apply(dict(eventType="ManifestPhaseAttached",grantId=grant_id,actorId=actor_id,
            accountId=account_id,manifestBase64=encode(manifest_raw),scheduleBase64=encode(schedule),
            callListBase64=encode(call_list),manifestDigest=digest(manifest_raw),runningCommit=self.commit,
            operatorKeyDigest=self.verifier.key_digest,operatorPublicKey=encode(self.verifier.public_key_bytes),
            signature=signature),actor,command_id)

    def reserve(self,grant_id,attempt_id,*,actor,command_id):
        return self._apply(dict(eventType="ManifestPhaseReserved",grantId=grant_id,attemptId=attempt_id),actor,command_id)

    def start(self,grant_id,attempt_id,*,actor,command_id):
        return self._apply(dict(eventType="ManifestPhaseStarted",grantId=grant_id,attemptId=attempt_id),actor,command_id)

    def pause(self,grant_id,*,actor,command_id):
        return self._apply(dict(eventType="ManifestPhasePaused",grantId=grant_id),actor,command_id)

    def recover(self,grant_id,*,actor,command_id):
        return self._apply(dict(eventType="ManifestPhaseRecovered",grantId=grant_id),actor,command_id)
