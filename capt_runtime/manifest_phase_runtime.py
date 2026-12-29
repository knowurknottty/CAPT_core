"""Trusted, offline-only lifecycle. No driver or transport entrypoint."""
import base64
import time
from . import commands
from .aggregates import CapabilityAggregate, HumanApprovalAggregate
from .aggregates.manifest_phase import EVENTS,KIND_STREAM,stream_id,source_bytes,decode,reduce_event,fixture_body,project,attempts,require_dispatch_row
from .authority import require_authority
from .manifest_execution_contract import ManifestDenied,_require,digest,_integer
from .manifest_external_approval import ApprovalVerifier
from .manifest_phase_authority import verify_authority
from .manifest_probe_authority import utc_timestamp
from .store import AppendRequest
from .offline_probe_pipe import OfflinePipe,PipeDeadline

ACTIVE={"ManifestPhaseAttached","ManifestPhaseReserved","ManifestPhaseStarted","ManifestPhaseReservationReleased"}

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
        with self.store.authority_section():
            if not hasattr(self.store,"_manifest_phase_owners"):
                self.store._manifest_phase_owners={}
        self._owners=self.store._manifest_phase_owners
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
                if typ in ACTIVE:
                    _require(e["grantId"] in self._attached,"MEA_PHASE_RECOVERY_REQUIRED")
            if typ in {"ManifestPhaseWireChunk","ManifestPhaseWireClosed"} or (
                    typ=="ManifestPhaseStarted" and "fixtureRequestDigest" in e):
                owner=self._owners.get((e["grantId"],e["attemptId"]))
                _require(type(owner) is OfflinePipe and (typ!="ManifestPhaseWireChunk" or owner.started),
                         "MEA_PHASE_WIRE_OWNER")
            if typ=="ManifestPhaseReservationReleased":
                _require((e["grantId"],e["attemptId"]) not in self._owners,"MEA_PHASE_WORKER_ACTIVE")
            if typ in {"ManifestPhaseRecovered","ManifestPhaseClosed"}:
                _require(not any(k[0]==e["grantId"] for k in self._owners),"MEA_PHASE_WORKER_ACTIVE")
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
            if typ in {"ManifestPhasePaused","ManifestPhaseRecovered","ManifestPhaseClosed"}: self._attached.discard(e["grantId"])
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
        return self._apply(dict(eventType="ManifestPhaseRecovered",grantId=grant_id,recoveryPolicy=3),actor,command_id)

    def execute_offline_fixture(self,grant_id,attempt_id,*,transport,actor,command_id,local_timeout=5):
        """One deterministic local pipe witness, never a study/model prompt.

        No arbitrary request body, callback, network or credential is accepted.
        The complete visible wire candidate is retained for later validation;
        it is never marked succeeded here. Recovery is blocked while the
        in-process transport owner exists. Cross-process service ownership
        is a separate qualification requirement.
        """
        _require(type(transport) is OfflinePipe and not transport.started and not transport.closed,
                 "MEA_PHASE_PIPE_ONLY")
        key=(grant_id,attempt_id); owned=False; started=False
        try:
            with self.store.authority_section():
                s=self.store.require_state(stream_id(grant_id)); m=project(s)
                _require(attempt_id in m.attempts,"MEA_PHASE_ATTEMPT")
                c=m.calls[m.attempts[attempt_id]]
                _require(type(local_timeout) in {float,int} and 0<local_timeout<=min(5,c.execution_seconds),
                         "MEA_PHASE_FIXTURE_TIMEOUT")
                _require(key not in self._owners,"MEA_PHASE_WIRE_OWNER")
                self._owners[key]=transport; owned=True
                body=fixture_body(s,attempt_id)
                self._apply(dict(eventType="ManifestPhaseStarted",grantId=grant_id,attemptId=attempt_id,
                                 fixtureRequestDigest=digest(body)),actor,command_id+"-start")
                started=True
            deadline=time.monotonic()+local_timeout
            fault=None
            try:
                # Recheck authority as close to the first possible write as
                # possible. The local pipe is bounded to five seconds.
                with self.store.authority_section():
                    s=self.store.require_state(stream_id(grant_id))
                    _require(not s["paused"] and not self._storage_fenced,"MEA_PHASE_DISPATCH_FENCED")
                    now=self.clock()
                    guard(s,self.store.load_state,self.verifier,self.commit,now)
                    require_dispatch_row(s,project(s),attempts(s),attempt_id,now)
                    transport.send(body,deadline)
            except ManifestDenied:
                fault="dispatch_fenced"
            except PipeDeadline:
                fault="connection_lost"  # request write did not complete
            except OSError:
                fault="connection_lost"
            sequence=0
            while fault is None:
                raw,fault=transport.read_batch(deadline)
                if raw:
                    sequence+=1
                    self._apply(dict(eventType="ManifestPhaseWireChunk",grantId=grant_id,attemptId=attempt_id,
                                     sequence=sequence,dataBase64=encode(raw)),actor,command_id+"-chunk-"+str(sequence))
                    state=self.store.require_state(stream_id(grant_id))["wires"][attempt_id]
                    if state["terminal"] is not None: break
            self._apply(dict(eventType="ManifestPhaseWireClosed",grantId=grant_id,attemptId=attempt_id,
                             fault=fault,endingPolicy=2),actor,command_id+"-close")
            candidate=self.store.require_state(stream_id(grant_id))["wireCandidates"][attempt_id]
            if candidate["ending"]=="wire_complete":
                self.inspect_artifact_shape(grant_id,attempt_id,actor=actor,command_id=command_id+"-shape")
            return candidate
        except BaseException:
            if started:self._storage_fenced=True
            raise
        finally:
            try:transport.close()
            except BaseException:
                if started:self._storage_fenced=True
                raise
            finally:
                if owned:
                    with self.store.authority_section():self._owners.pop(key,None)

    def inspect_artifact_shape(self,grant_id,attempt_id,*,actor,command_id):
        """Re-derive deterministic shape from durable wire; no caller verdict."""
        return self._apply(dict(eventType="ManifestPhaseArtifactShapeObserved",grantId=grant_id,
                                attemptId=attempt_id),actor,command_id)

    def stop_row(self,grant_id,row_id,*,actor,command_id):
        return self._apply(dict(eventType="ManifestPhaseRowStopped",grantId=grant_id,rowId=row_id),actor,command_id)

    def omit_finalizer(self,grant_id,invocation_id,*,actor,command_id):
        return self._apply(dict(eventType="ManifestPhaseOmitted",grantId=grant_id,invocationId=invocation_id),actor,command_id)

    def close_phase(self,grant_id,*,actor,command_id):
        return self._apply(dict(eventType="ManifestPhaseClosed",grantId=grant_id,logicalPolicy=2),actor,command_id)

    def release_unstarted(self,grant_id,attempt_id,*,actor,command_id):
        """Only a durable reserved attempt with no transport owner can release."""
        return self._apply(dict(eventType="ManifestPhaseReservationReleased",grantId=grant_id,
                                attemptId=attempt_id),actor,command_id)
