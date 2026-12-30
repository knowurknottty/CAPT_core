"""Trusted, offline-only lifecycle. No driver or transport entrypoint."""
import base64
import time
import http.client
from . import commands
from .aggregates import CapabilityAggregate, HumanApprovalAggregate
from .aggregates.manifest_phase import EVENTS,KIND_STREAM,stream_id,source_bytes,decode,reduce_event,fixture_body,project,attempts,require_dispatch_row,record_request
from .authority import require_authority
from .manifest_execution_contract import ManifestDenied,_require,digest,_integer
from .manifest_external_approval import ApprovalVerifier
from .manifest_phase_authority import verify_authority
from .manifest_probe_authority import utc_timestamp
from .store import AppendRequest
from .offline_probe_pipe import OfflinePipe,PipeDeadline
from .offline_probe_http import OfflineGenerationLookup,OfflineHTTPRequest,HTTPDeadline
from .manifest_validation_host import PinnedValidationHost, PinnedCheckerHost
from .manifest_phase_sources import verify_task
from .manifest_phase_settlement import canonical_artifact
from .manifest_prompt_host import prepare_prompt as compile_prompt
from .provider_http_evidence import RECORD_BODY_LIMIT
from .contracts import canonical_json
from .manifest_phase_account import AccountBudget,PhaseExposure,parse_budget,verify_budget,require_binding,capacity
from .manifest_execution_contract import Liability
from .aggregates.manifest_phase import liability,duplicate_claims
from dataclasses import asdict

ACTIVE={"ManifestPhaseAttached","ManifestPhaseReserved","ManifestPhaseStarted","ManifestPhaseReservationReleased","ManifestPhasePromptPrepared"}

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

ACCOUNT_ACTIVE={"ManifestPhaseAttached","ManifestPhaseReserved","ManifestPhaseStarted"}
ACCOUNT_FENCE={"wire_overrun","record_overrun","record_conflict","usage_overrun","route_mismatch","duplicate_generation_id","key_refusal","balance_refusal","request_refusal"}

def account_states(store):
    return [store.require_state(sid) for sid,kind,_ in store.all_aggregates() if kind==KIND_STREAM]

GENERATION_OBSERVATIONS={"ManifestPhaseWireClosed","ManifestPhaseRecordLookupObserved",
    "ManifestPhaseLateRecordLookupObserved","ManifestPhaseValidationObserved","ManifestPhaseArtifactSettled","ManifestPhaseRecovered"}

def account_duplicates(s,states):
    m=project(s)
    peers=[p for p in states if p["accountId"]==s["accountId"] or project(p).credential_identity==m.credential_identity]
    return duplicate_claims(peers)

def generation_conflicts(s,states):
    return sorted(i for g,i in account_duplicates(s,states) if g==s["grantId"])

def account_generation_risk(s,states):
    """Effective account census, including retroactive duplicate holds.

    Historical scientific receipts and closed phase projections are immutable.
    The account projection overlays duplicate holds even when the earlier
    grant is closed and has not itself appended a conflict observation.
    """
    m=project(s)
    peers=[p for p in states if p["accountId"]==s["accountId"] or project(p).credential_identity==m.credential_identity]
    duplicates=duplicate_claims(peers)
    totals=Liability(0,0);by_grant={}
    for p in peers:
        pm=project(p);records=attempts(p)
        actual=liability(pm,records,p.get("wires",{}))
        _require(asdict(actual)==p["liability"],"MEA_ACCOUNT_PROJECTION")
        overlay={i:dict(w) for i,w in p.get("wires",{}).items()}
        for g,i in duplicates:
            if g==p["grantId"]:overlay[i]["generationConflict"]=True
        effective=liability(pm,records,overlay)
        by_grant[p["grantId"]]=asdict(effective)
        totals=Liability(totals.tokens+effective.tokens,totals.cost_units+effective.cost_units)
    return {"fenced":bool(duplicates),"duplicateAttempts":[list(x) for x in sorted(duplicates)],
            "byGrant":by_grant,"liability":asdict(totals)}


def lineage_guard(s,states):
    """Single-grant phase/model policy until explicit continuation is reviewed.

    Scope extends across accounts, credentials, price/route hashes and changed
    call lists in this ledger. A second grant could otherwise reset attempt
    IDs, the first-reservation clock and row dispositions. Do not silently
    treat a continuation or changed-settings restart as a new independent run.
    Historical events remain replayable under their original policy; current
    dispatch may not continue from overlapping historical lineages.
    """
    m=project(s)
    for prior in states:
        if prior["grantId"]==s["grantId"]:continue
        pm=project(prior)
        _require((pm.phase,pm.model)!=(m.phase,m.model),"MEA_PHASE_LINEAGE_CONTINUATION_REQUIRED")


def account_guard(s,event,states,load):
    """Recompute every relevant grant under storage transaction or replay."""
    typ=event["eventType"]
    _require(s.get("accountPolicy")==2,"MEA_ACCOUNT_MIGRATION_REQUIRED")
    m=project(s);b=parse_budget(decode(s["accountBudgetBase64"]))
    verify_budget(b,s["accountBudgetSignature"],decode(s["operatorPublicKey"]),s["operatorKeyDigest"])
    require_binding(b,m,s["accountId"],s["operatorKeyDigest"])
    if event.get("lineagePolicy")==1:lineage_guard(s,states)
    from .aggregates.offline_probe import STREAM as R0_STREAM,project as r0_project
    r0=load(R0_STREAM)
    if r0:
        _require(b.account_id not in r0["accounts"],"MEA_ACCOUNT_R0_OVERLAP")
        for phase in r0["phases"].values():
            rm,_=r0_project(phase["manifestRaw"])
            _require(rm.get("credential_identity")!=b.credential_identity,"MEA_ACCOUNT_R0_OVERLAP")
    if event.get("generationPolicy")==2:
        _require(not account_generation_risk(s,states)["fenced"],"MEA_ACCOUNT_DUPLICATE_GENERATION")
    exposures=[]
    for prior in states:
        pm=project(prior)
        if prior["accountId"]!=b.account_id and pm.credential_identity!=b.credential_identity:continue
        _require(prior.get("accountPolicy")==2,"MEA_ACCOUNT_MIGRATION_REQUIRED")
        pb=parse_budget(decode(prior["accountBudgetBase64"]))
        verify_budget(pb,prior["accountBudgetSignature"],decode(prior["operatorPublicKey"]),prior["operatorKeyDigest"])
        require_binding(pb,pm,prior["accountId"],prior["operatorKeyDigest"])
        amount=liability(pm,attempts(prior),prior.get("wires",{}))
        _require(asdict(amount)==prior["liability"],"MEA_ACCOUNT_PROJECTION")
        fenced=(prior.get("pauseReason") in ACCOUNT_FENCE or
                amount.tokens>pm.token_ceiling or amount.cost_units>pm.cost_ceiling_units
                or any(v.get("stop_phase") for v in prior.get("wireCandidates",{}).values())
                or any(w.get("recordConflict") for w in prior.get("recordWaits",{}).values())
                or any(w.get("terminalContext",{}).get("recordConflict") for w in prior.get("lateRecordLookups",{}).values())
                or any((a.reported_cost_units or 0)>pm.calls[pm.attempts[i]].max_cost_units
                       for i,a in attempts(prior).items()))
        exposures.append(PhaseExposure(prior["grantId"],prior["accountId"],pm.credential_identity,
            pb.commitment,amount,fenced))
    increment=Liability(0,0)
    if typ=="ManifestPhaseReserved":
        i=event["attemptId"];_require(i in m.attempts,"MEA_UNKNOWN_ATTEMPT")
        c=m.calls[m.attempts[i]];increment=Liability(c.token_limit,c.max_cost_units)
    return capacity(b,exposures,s["grantId"],increment,attach=typ=="ManifestPhaseAttached")

def deny_r0_overlap(event,states):
    typ=event["eventType"]
    if typ not in {"OfflineProbeAccountOpened","OfflineProbePhaseAttached","OfflineProbeAccountReopened"}:return
    credential=None
    if typ=="OfflineProbePhaseAttached":
        from .aggregates.offline_probe import project as r0_project
        m,_=r0_project(event["manifestRaw"]);account=m["account_identity"];credential=m.get("credential_identity")
    elif typ=="OfflineProbeAccountReopened":
        account=event["statement"]["accountId"];credential=event["statement"]["newCredentialIdentity"]
    else:account=event["accountId"]
    for prior in states:
        if prior.get("accountPolicy")!=2:continue
        _require(prior["accountId"]!=account and (credential is None or
                 project(prior).credential_identity!=credential),"MEA_ACCOUNT_R0_OVERLAP")

def validate_context(current,envelope,load,states=()):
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
    if "generationConflicts" in e:
        _require(typ in GENERATION_OBSERVATIONS and e["generationConflicts"]==generation_conflicts(s,states),
                 "MEA_GENERATION_CONFLICT_BINDING")
    if typ in ACCOUNT_ACTIVE and (e.get("accountPolicy")==2 or s.get("accountPolicy")==2):
        _require(e.get("accountPolicy")==2,"MEA_ACCOUNT_POLICY_REQUIRED")
        account_guard(s,e,states,load)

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
        self.validation_host=service._manifest_validation_host
        self.checker_host=service._manifest_checker_host
        with self.store.authority_section():
            if not hasattr(self.store,"_manifest_validation_observations"):
                self.store._manifest_validation_observations={}
        self._validation_observations=self.store._manifest_validation_observations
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
            if typ=="ManifestPhaseStarted":
                _require((e["grantId"],e["attemptId"]) not in self._validation_observations,"MEA_PHASE_WORKER_ACTIVE")
            if typ in {"ManifestPhaseWireChunk","ManifestPhaseWireClosed"} or (
                    typ=="ManifestPhaseStarted" and ("fixtureRequestDigest" in e or "preparedRequestDigest" in e)):
                owner=self._owners.get((e["grantId"],e["attemptId"]))
                _require(type(owner) in {OfflinePipe,OfflineHTTPRequest} and (typ!="ManifestPhaseWireChunk" or owner.started),
                         "MEA_PHASE_WIRE_OWNER")
            if typ=="ManifestPhaseHTTPHeadObserved" or (typ=="ManifestPhaseWireClosed" and "httpComplete" in e):
                _require(self._validation_observations.get((e["grantId"],e["attemptId"]))==event,"MEA_HTTP_OBSERVATION_OWNER")
            if typ in {"ManifestPhaseValidationObserved","ManifestPhaseArtifactSettled","ManifestPhasePromptPrepared","ManifestPhaseRecordLookupStarted","ManifestPhaseRecordLookupObserved","ManifestPhaseLateRecordLookupStarted","ManifestPhaseLateRecordLookupObserved"}:
                _require(self._validation_observations.get((e["grantId"],e["attemptId"]))==event,
                         "MEA_VALIDATION_OWNER")
            if typ=="ManifestPhaseReservationReleased":
                _require((e["grantId"],e["attemptId"]) not in self._owners
                         and (e["grantId"],e["attemptId"]) not in self._validation_observations,"MEA_PHASE_WORKER_ACTIVE")
            if typ=="ManifestPhaseLateRecordLookupAbandoned":
                _require((e["grantId"],e["attemptId"]) not in self._validation_observations,"MEA_RECORD_LOOKUP_ACTIVE")
            if typ in {"ManifestPhaseRecovered","ManifestPhaseClosed"}:
                _require(not any(k[0]==e["grantId"] for k in self._owners)
                         and not any(k[0]==e["grantId"] for k in self._validation_observations),
                         "MEA_PHASE_WORKER_ACTIVE")
            guards={}
            if typ in ACTIVE:
                guards={i:self.store.aggregate_version(i) for i in guard(s,self.store.load_state,self.verifier,self.commit,now)}
            if typ in GENERATION_OBSERVATIONS:e["generationConflicts"]=generation_conflicts(s,account_states(self.store))
            if typ in ACCOUNT_ACTIVE:e.update(generationPolicy=2,lineagePolicy=1)
            nxt=reduce_event(current,e)
            if typ in ACCOUNT_ACTIVE:account_guard(s,e,account_states(self.store),self.store.load_state)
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

    def account_generation_risk(self,grant_id):
        with self.store.authority_section():
            s=self.store.require_state(stream_id(grant_id))
            return account_generation_risk(s,account_states(self.store))

    def attach(self,*,grant_id,manifest_raw,schedule,call_list,signature,account_id,actor_id,actor,command_id,account_budget,account_budget_signature):
        _require(type(account_budget) is AccountBudget,"MEA_ACCOUNT_BUDGET")
        return self._apply(dict(eventType="ManifestPhaseAttached",grantId=grant_id,actorId=actor_id,
            accountId=account_id,manifestBase64=encode(manifest_raw),scheduleBase64=encode(schedule),
            callListBase64=encode(call_list),manifestDigest=digest(manifest_raw),runningCommit=self.commit,
            operatorKeyDigest=self.verifier.key_digest,operatorPublicKey=encode(self.verifier.public_key_bytes),
            signature=signature,accountPolicy=2,accountBudgetBase64=encode(account_budget.message()),
            accountBudgetSignature=account_budget_signature),actor,command_id)

    def reserve(self,grant_id,attempt_id,*,actor,command_id):
        return self._apply(dict(eventType="ManifestPhaseReserved",grantId=grant_id,attemptId=attempt_id,accountPolicy=2),actor,command_id)

    def start(self,grant_id,attempt_id,*,actor,command_id):
        return self._apply(dict(eventType="ManifestPhaseStarted",grantId=grant_id,attemptId=attempt_id,accountPolicy=2),actor,command_id)

    def pause(self,grant_id,*,actor,command_id):
        return self._apply(dict(eventType="ManifestPhasePaused",grantId=grant_id),actor,command_id)

    def recover(self,grant_id,*,actor,command_id):
        return self._apply(dict(eventType="ManifestPhaseRecovered",grantId=grant_id,recoveryPolicy=7),actor,command_id)

    def prepare_prompt(self,grant_id,attempt_id,*,task_text,covered,actor,command_id):
        """Prepare exact provider-shaped bytes, but do not send them."""
        require_authority("manifest_phase_observe",actor[0])
        _require(type(self.validation_host) is PinnedValidationHost,"MEA_PROMPT_HOST_NOT_CONFIGURED")
        key=(grant_id,attempt_id)
        with self.store.authority_section():
            s=self.store.require_state(stream_id(grant_id));m=project(s)
            _require(actor[1]==s["actorId"] and not self._storage_fenced
                     and s["runningCommit"]==self.commit and s["operatorKeyDigest"]==self.verifier.key_digest,
                     "MEA_VALIDATION_SUBJECT")
            _require(grant_id in self._attached and not s["paused"] and "closed" not in s,
                     "MEA_PHASE_INACTIVE")
            _require(key not in self._owners and key not in self._validation_observations,"MEA_VALIDATION_OWNER")
            _require(attempt_id in attempts(s) and attempts(s)[attempt_id].state=="reserved"
                     and attempt_id not in s.get("preparedRequests",{}),"MEA_INPUT_PREPARE_STATE")
            now=self.clock()
            guard(s,self.store.load_state,self.verifier,self.commit,now)
            require_dispatch_row(s,m,attempts(s),attempt_id,now)
            self._validation_observations[key]=None
        try:
            observation=compile_prompt(self.validation_host,m,s,attempt_id,task_text,covered)
            event=dict(eventType="ManifestPhasePromptPrepared",grantId=grant_id,attemptId=attempt_id,**observation)
            with self.store.authority_section():
                self._validation_observations[key]=event
                return self._apply(event,actor,command_id)
        finally:
            with self.store.authority_section():self._validation_observations.pop(key,None)

    def execute_prepared_offline_fixture(self,grant_id,attempt_id,*,transport,actor,command_id,local_timeout=5):
        """Send ledger-prepared bytes over a local pipe or AF_UNIX TLS fixture.

        No external HTTPS transport, provider credential or study execution
        is authorized here. Use only explicitly authorized synthetic tasks.
        """
        return self._execute_fixture(grant_id,attempt_id,transport=transport,actor=actor,
                                     command_id=command_id,local_timeout=local_timeout,prepared=True)

    def execute_offline_fixture(self,grant_id,attempt_id,*,transport,actor,command_id,local_timeout=5):
        return self._execute_fixture(grant_id,attempt_id,transport=transport,actor=actor,
                                     command_id=command_id,local_timeout=local_timeout,prepared=False)

    def _execute_fixture(self,grant_id,attempt_id,*,transport,actor,command_id,local_timeout,prepared):
        """One bounded local fixture, never an external model call.

        No arbitrary request body, callback, network or credential is accepted.
        The complete visible wire candidate is retained for later validation;
        it is never marked succeeded here. Recovery is blocked while the
        in-process transport owner exists. Cross-process service ownership
        is a separate qualification requirement.
        """
        is_http=type(transport) is OfflineHTTPRequest
        _require((type(transport) is OfflinePipe or (is_http and transport._tls))
                 and not transport.started and not transport.closed,"MEA_PHASE_PIPE_ONLY")
        key=(grant_id,attempt_id); owned=False; started=False
        try:
            with self.store.authority_section():
                s=self.store.require_state(stream_id(grant_id)); m=project(s)
                _require(attempt_id in m.attempts,"MEA_PHASE_ATTEMPT")
                c=m.calls[m.attempts[attempt_id]]
                _require(type(local_timeout) in {float,int} and 0<local_timeout<=min(5,c.execution_seconds),
                         "MEA_PHASE_FIXTURE_TIMEOUT")
                _require(key not in self._owners and key not in self._validation_observations,"MEA_PHASE_WIRE_OWNER")
                self._owners[key]=transport; owned=True
                if prepared:
                    receipt=s.get("preparedRequests",{}).get(attempt_id)
                    _require(receipt is not None,"MEA_INPUT_NOT_PREPARED")
                    body=decode(receipt["requestBase64"])
                    _require(digest(body)==receipt["requestDigest"],"MEA_INPUT_START_BINDING")
                    binding={"preparedRequestDigest":receipt["requestDigest"]}
                else:
                    body=fixture_body(s,attempt_id);binding={"fixtureRequestDigest":digest(body)}
                self._apply(dict(eventType="ManifestPhaseStarted",grantId=grant_id,attemptId=attempt_id,
                                 accountPolicy=2,**binding,**({"transportKind":"local_tls"} if is_http else {})),actor,command_id+"-start")
                started=True
            deadline=time.monotonic()+local_timeout
            fault=None
            if is_http:
                return self._execute_http_started(grant_id,attempt_id,transport,body,deadline,actor,command_id)
            try:
                # Recheck authority as close to the first possible write as
                # possible. The local pipe is bounded to five seconds.
                with self.store.authority_section():
                    s=self.store.require_state(stream_id(grant_id))
                    _require(not s["paused"] and not self._storage_fenced,"MEA_PHASE_DISPATCH_FENCED")
                    now=self.clock()
                    guard(s,self.store.load_state,self.verifier,self.commit,now)
                    require_dispatch_row(s,project(s),attempts(s),attempt_id,now)
                    account_guard(s,{"eventType":"ManifestPhaseStarted","generationPolicy":2,"lineagePolicy":1},account_states(self.store),self.store.load_state)
                    _require(s["fixtureRequests"][attempt_id]==digest(body),"MEA_INPUT_SEND_BINDING")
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
                                     sequence=sequence,dataBase64=encode(raw),recordPolicy=3),actor,command_id+"-chunk-"+str(sequence))
                    state=self.store.require_state(stream_id(grant_id))["wires"][attempt_id]
                    if state["terminal"] is not None: break
            self._apply(dict(eventType="ManifestPhaseWireClosed",grantId=grant_id,attemptId=attempt_id,
                             fault=fault,endingPolicy=2,accountingPolicy=2,recordPolicy=2),actor,command_id+"-close")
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

    def _execute_http_started(self,g,i,transport,body,deadline,actor,command_id):
        """Local TLS only; durable request/head binding before body interpretation."""
        key=(g,i);fault=None;complete=False;error=None;response=None
        def observe(event,suffix):
            with self.store.authority_section():
                self._validation_observations[key]=event
                try:self._apply(event,actor,command_id+suffix)
                finally:self._validation_observations.pop(key,None)
        try:
            try:transport.qualify_tls(deadline=deadline)
            except (ManifestDenied,OSError):fault="connection_lost"
            if fault is None:
                try:
                    with self.store.authority_section():
                        s=self.store.require_state(stream_id(g));now=self.clock()
                        _require(not s["paused"] and not self._storage_fenced,"MEA_PHASE_DISPATCH_FENCED")
                        guard(s,self.store.load_state,self.verifier,self.commit,now)
                        require_dispatch_row(s,project(s),attempts(s),i,now)
                        account_guard(s,{"eventType":"ManifestPhaseStarted","generationPolicy":2,"lineagePolicy":1},account_states(self.store),self.store.load_state)
                        _require(s["fixtureRequests"][i]==digest(body),"MEA_INPUT_SEND_BINDING")
                        transport.begin(body,deadline=deadline)
                except ManifestDenied:fault="dispatch_fenced"
                except OSError:fault="connection_lost"
            if fault is None:
                try:
                    proof=transport.finish();response=transport.response()
                    h=response.read_head(clock=self.clock)
                except TimeoutError:fault="deadline" if time.monotonic()>=deadline else "connection_lost"
                except (ManifestDenied,OSError,http.client.HTTPException):fault="connection_lost"
            if fault is None:
                observe(dict(eventType="ManifestPhaseHTTPHeadObserved",grantId=g,attemptId=i,
                    headBase64=encode(canonical_json(asdict(h)).encode()),
                    requestProofBase64=encode(canonical_json(proof).encode())),"-http-head")
                if h.status!=200:
                    error,complete=response.read_bounded_body()
                else:
                    sequence=0
                    while True:
                        # C7: a passed deadline fails the call; a broken body is a
                        # lost connection. Neither undoes a complete answer.
                        try:raw=response.read_chunk()
                        except TimeoutError:
                            fault="deadline" if time.monotonic()>=deadline else "connection_lost";break
                        except (ManifestDenied,OSError,http.client.HTTPException):
                            fault="connection_lost";break
                        if not raw:complete=True;break
                        state=self.store.require_state(stream_id(g))["wires"][i]
                        if state["terminal"] is not None:
                            fault="wire_bound";break
                        sequence+=1
                        self._apply(dict(eventType="ManifestPhaseWireChunk",grantId=g,attemptId=i,
                            sequence=sequence,dataBase64=encode(raw),recordPolicy=3),actor,command_id+"-chunk-"+str(sequence))
                        if self.store.require_state(stream_id(g))["wires"][i]["terminal"]=="malformed":
                            fault="wire_bound";break
        finally:
            if response is not None:response.close()
        observe(dict(eventType="ManifestPhaseWireClosed",grantId=g,attemptId=i,fault=fault,
                     endingPolicy=2,accountingPolicy=2,recordPolicy=2,httpComplete=complete,httpEndingPolicy=2,recordBindingPolicy=2,
                     **({"httpErrorBase64":encode(error)} if error is not None else {})),"-close")
        candidate=self.store.require_state(stream_id(g))["wireCandidates"][i]
        if candidate["ending"]=="wire_complete":
            self.inspect_artifact_shape(g,i,actor=actor,command_id=command_id+"-shape")
        return candidate

    def expire_record_wait(self,grant_id,attempt_id,*,actor,command_id):
        with self.store.authority_section():
            _require((grant_id,attempt_id) not in self._validation_observations,"MEA_RECORD_LOOKUP_ACTIVE")
            return self._apply(dict(eventType="ManifestPhaseRecordWaitExpired",grantId=grant_id,
                attemptId=attempt_id),actor,command_id)

    def lookup_record_offline_fixture(self,grant_id,attempt_id,*,transport,actor,command_id,local_timeout=5,late=False,terminal=False):
        """Synthetic generation-record witness: local TLS GET or anonymous pipe.
        Local TLS validates a fixture certificate and exact GET framing. No
        external endpoint, credentials, caller verdict or real provider proof.
        """
        require_authority("manifest_phase_observe",actor[0])
        _require(type(late) is bool and type(terminal) is bool and (not terminal or late),"MEA_LATE_RECORD_MODE")
        _require(type(transport) in {OfflinePipe,OfflineGenerationLookup} and not transport.started and not transport.closed,
                 "MEA_PHASE_PIPE_ONLY")
        _require(type(local_timeout) in {int,float} and 0<local_timeout<=5,"MEA_PHASE_FIXTURE_TIMEOUT")
        tls=type(transport) is OfflineGenerationLookup
        kind={"transportKind":"local_tls"} if tls else {}
        key=(grant_id,attempt_id); owned=False; started=False
        try:
            with self.store.authority_section():
                s=self.store.require_state(stream_id(grant_id))
                _require(actor[1]==s["actorId"] and not self._storage_fenced,"MEA_VALIDATION_SUBJECT")
                _require(key not in self._owners and key not in self._validation_observations,
                         "MEA_RECORD_LOOKUP_ACTIVE")
                body=record_request(s,attempt_id,transport_kind=kind.get("transportKind"),terminal=terminal)
                event=dict(eventType="ManifestPhaseLateRecordLookupStarted" if late else "ManifestPhaseRecordLookupStarted",grantId=grant_id,
                    attemptId=attempt_id,requestDigest=digest(body),**kind,**({"terminalPolicy":2} if terminal else {}))
                self._validation_observations[key]=event; owned=True
                self._apply(event,actor,command_id+"-start"); started=True
                latest=self.store.require_state(stream_id(grant_id))
                last=(latest["lateRecordLookups"][attempt_id]["startEpoch"] if late else latest["recordWaits"][attempt_id]["lastStart"])
            deadline=time.monotonic()+local_timeout
            raw=bytearray(); complete=False;peer_digest=None
            if tls:
                receiver=None
                try:
                    transport.qualify_tls(deadline=deadline)
                    peer_digest=transport._tls_proof["tlsPeerDigest"]
                    wait=(latest["lateRecordLookups"][attempt_id]["terminalContext"] if terminal else latest["recordWaits"][attempt_id])
                    _require("originPeerDigest" not in wait or wait["originPeerDigest"]==peer_digest,
                             "MEA_RECORD_TLS_PEER_MISMATCH")
                    generation=wait["generationId"]
                    transport.begin_lookup(generation,deadline=deadline)
                    transport.finish()
                    receiver=transport.response()
                    head=receiver.read_head(clock=self.clock)
                    payload,complete=receiver.read_bounded_body()
                    raw.extend(str(head.status).encode("ascii")+payload)
                except (OSError,HTTPDeadline,http.client.HTTPException,ManifestDenied):
                    complete=False
                finally:
                    if receiver is not None:receiver.close()
            else:
                try:
                    transport.send(body,deadline)
                    while len(raw)<=RECORD_BODY_LIMIT+3:
                        block=transport.read(deadline, min(65536, RECORD_BODY_LIMIT+4-len(raw)))
                        if not block:
                            complete=True; break
                        raw.extend(block)
                except (OSError,PipeDeadline):
                    pass
            if len(raw)>RECORD_BODY_LIMIT+3:
                complete=False; del raw[RECORD_BODY_LIMIT+3:]
            event=dict(eventType="ManifestPhaseLateRecordLookupObserved" if late else "ManifestPhaseRecordLookupObserved",grantId=grant_id,
                attemptId=attempt_id,lastStart=last,responseBase64=encode(bytes(raw)),complete=complete,
                **({} if late else {"zeroPolicy":2}),**kind,**({"tlsPeerDigest":peer_digest} if peer_digest is not None else {}))
            with self.store.authority_section():
                self._validation_observations[key]=event
                return self._apply(event,actor,command_id+"-observe")
        except BaseException:
            if started:self._storage_fenced=True
            raise
        finally:
            try:transport.close()
            finally:
                if owned:
                    with self.store.authority_section(): self._validation_observations.pop(key,None)

    def abandon_late_record(self,grant_id,attempt_id,*,actor,command_id):
        """One bounded late witness; after a crash, mark abandoned without reissue."""
        with self.store.authority_section():
            s=self.store.require_state(stream_id(grant_id))
            prior=s.get("lateRecordLookups",{}).get(attempt_id,{})
            _require(prior.get("status")=="started","MEA_LATE_RECORD_STATE")
            return self._apply(dict(eventType="ManifestPhaseLateRecordLookupAbandoned",
                grantId=grant_id,attemptId=attempt_id,lastStart=prior["startEpoch"]),actor,command_id)

    def inspect_artifact_shape(self,grant_id,attempt_id,*,actor,command_id):
        """Re-derive deterministic shape from durable wire; no caller verdict."""
        return self._apply(dict(eventType="ManifestPhaseArtifactShapeObserved",grantId=grant_id,
                                attemptId=attempt_id),actor,command_id)

    def validate_artifact(self,grant_id,attempt_id,*,actor,command_id):
        """Invoke the exact local validator, never accept caller counts or verdicts."""
        require_authority("manifest_phase_observe",actor[0])
        _require(type(self.validation_host) is PinnedValidationHost,"MEA_VALIDATOR_HOST_NOT_CONFIGURED")
        with self.store.authority_section():
            state=self.store.require_state(stream_id(grant_id));m=project(state)
            _require(actor[1]==state["actorId"] and not self._storage_fenced,"MEA_VALIDATION_SUBJECT")
            _require(state["runningCommit"]==self.commit and state["operatorKeyDigest"]==self.verifier.key_digest,
                     "MEA_PHASE_HOST_IDENTITY")
            key=(grant_id,attempt_id)
            _require(key not in self._owners and key not in self._validation_observations,"MEA_VALIDATION_OWNER")
            candidate=state.get("wireCandidates",{}).get(attempt_id)
            _require("closed" not in state and candidate is not None and candidate["ending"]=="wire_complete"
                     and attempts(state)[attempt_id].state=="started"
                     and state.get("validations",{}).get(attempt_id,{}).get("status")!="valid",
                     "MEA_VALIDATION_STATE")
            self._validation_observations[key]=None
        try:
            # No EventStore lock held across local child process execution.
            result=self.validation_host.observe(m,candidate["visible"])
            event=dict(eventType="ManifestPhaseValidationObserved",grantId=grant_id,attemptId=attempt_id,
                       visibleDigest=candidate["visible_digest"],validatorDigest=m.validator_hash,
                       tokenizerDigest=m.tokenizer_hash,status=result["status"],
                       artifactDigest=digest(result["artifact"].encode()) if type(result["artifact"]) is str else None,
                       artifactTokens=result["tokens"])
            with self.store.authority_section():
                self._validation_observations[key]=event
                return self._apply(event,actor,command_id)
        finally:
            with self.store.authority_section():self._validation_observations.pop(key,None)

    def settle_validated(self,grant_id,attempt_id,*,actor,command_id,task_text=None,covered=None):
        """Settle only a durable validated artifact; work requires authenticated check."""
        require_authority("manifest_phase_observe",actor[0])
        with self.store.authority_section():
            s=self.store.require_state(stream_id(grant_id));m=project(s)
            _require(actor[1]==s["actorId"] and not self._storage_fenced
                     and s["runningCommit"]==self.commit and s["operatorKeyDigest"]==self.verifier.key_digest,
                     "MEA_VALIDATION_SUBJECT")
            key=(grant_id,attempt_id)
            _require(key not in self._owners and key not in self._validation_observations,"MEA_VALIDATION_OWNER")
            v=s.get("validations",{}).get(attempt_id,{})
            _require("closed" not in s and v.get("status")=="valid"
                     and attempts(s)[attempt_id].state=="started","MEA_SETTLE_STATE")
            c=m.calls[m.attempts[attempt_id]]
            artifact=canonical_artifact(s["wireCandidates"][attempt_id]["visible"])
            if c.call_role=="work":
                _require(type(self.checker_host) is PinnedCheckerHost and
                         self.checker_host.validation==self.validation_host,"MEA_CHECK_HOST_NOT_CONFIGURED")
                verify_task(m,c.row_id,text=task_text,covered=covered)
            else:
                _require(task_text is None and covered is None,"MEA_CHECK_FINALIZER")
            self._validation_observations[key]=None
        try:
            if c.call_role=="work":
                out=self.checker_host.ask(m,c.invocation_id,m.rows[c.row_id].task_id,artifact)
            else:out={"report":None,"fault":None}
            event=dict(eventType="ManifestPhaseArtifactSettled",grantId=grant_id,attemptId=attempt_id,
                       artifactDigest=v["artifactDigest"],taskText=task_text,covered=list(covered) if covered is not None else None,
                       report=out["report"],fault=out["fault"])
            with self.store.authority_section():
                self._validation_observations[key]=event
                return self._apply(event,actor,command_id)
        finally:
            with self.store.authority_section():self._validation_observations.pop(key,None)

    def stop_row(self,grant_id,row_id,*,actor,command_id):
        return self._apply(dict(eventType="ManifestPhaseRowStopped",grantId=grant_id,rowId=row_id),actor,command_id)

    def omit_finalizer(self,grant_id,invocation_id,*,actor,command_id):
        return self._apply(dict(eventType="ManifestPhaseOmitted",grantId=grant_id,invocationId=invocation_id),actor,command_id)

    def close_phase(self,grant_id,*,actor,command_id):
        return self._apply(dict(eventType="ManifestPhaseClosed",grantId=grant_id,logicalPolicy=3),actor,command_id)

    def release_unstarted(self,grant_id,attempt_id,*,actor,command_id):
        """Only a durable reserved attempt with no transport owner can release."""
        return self._apply(dict(eventType="ManifestPhaseReservationReleased",grantId=grant_id,
                                attemptId=attempt_id),actor,command_id)
