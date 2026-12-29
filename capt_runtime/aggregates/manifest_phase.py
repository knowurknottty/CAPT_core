"""Pure reducer shared by transactional admission and ledger replay.

This incremental offline lifecycle contains no transport, scientific
settlement or externally authored zero proof. Recovery is deliberately
conservative: an unresolved start is indeterminate, reserved-only is zero.
"""
from copy import deepcopy
from dataclasses import asdict
import base64
from ..manifest_execution_contract import ManifestDenied, _require, _integer, _string, digest, load_manifest, Liability
from ..contracts import canonical_json
from .. import manifest_phase_wire as wire
from ..manifest_phase_settlement import canonical_artifact
from ..manifest_execution_admission import Attempt, evaluate_admission, OPEN, REISSUABLE, REISSUE_WINDOW_SECONDS

KIND_STREAM="manhattan_offline_phase"
EVENTS={
    "ManifestPhaseAttached":"manifest_phase_attach",
    "ManifestPhaseReserved":"manifest_phase_reserve",
    "ManifestPhaseStarted":"manifest_phase_start",
    "ManifestPhaseReservationReleased":"manifest_phase_release_unstarted",
    "ManifestPhaseWireChunk":"manifest_phase_observe",
    "ManifestPhaseWireClosed":"manifest_phase_observe",
    "ManifestPhaseArtifactShapeObserved":"manifest_phase_observe",
    "ManifestPhaseRecovered":"manifest_phase_recover",
    "ManifestPhasePaused":"manifest_phase_pause",
    "ManifestPhaseRowStopped":"manifest_phase_row_stop",
    "ManifestPhaseOmitted":"manifest_phase_omit",
    "ManifestPhaseClosed":"manifest_phase_close",
}
def stream_id(grant_id):
    return "manifest_phase-"+_string(grant_id)

def decode(value):
    raw=base64.b64decode(value,validate=True)
    _require(base64.b64encode(raw).decode()==value,"MEA_PHASE_ENCODING")
    return raw

def source_bytes(s):
    return tuple(decode(s[k]) for k in ("manifestBase64","scheduleBase64","callListBase64"))

def project(s):
    raw,schedule,call_list=source_bytes(s)
    return load_manifest(raw,expected_digest=s["manifestDigest"],running_commit=s["runningCommit"],
                         schedule_bytes=schedule,call_list_bytes=call_list)

def attempts(s):
    return {i:Attempt(**a) for i,a in s["attempts"].items()}

def fixture_body(s,attempt_id):
    """No scientific prompt or model request: a deterministic pipe witness."""
    return canonical_json({"kind":"manhattan-offline-wire-witness-v1",
        "manifestDigest":s["manifestDigest"],"grantId":s["grantId"],"attemptId":attempt_id}).encode()

def liability(m, records, wires=None):
    tokens=cost=0
    wires=wires or {}
    for i,a in records.items():
        c=m.calls[m.attempts[i]]
        if a.state in REISSUABLE:
            _require(a.reported_tokens==a.reported_cost_units==0,"MEA_PHASE_ZERO_PROOF")
            continue
        t=max(c.token_limit,a.reported_tokens or 0) if a.state in OPEN or a.state=="indeterminate" else (
            c.token_limit if a.reported_tokens is None else a.reported_tokens)
        u=max(c.max_cost_units,a.reported_cost_units or 0) if a.state in OPEN or a.state=="indeterminate" else (
            c.max_cost_units if a.reported_cost_units is None else a.reported_cost_units)
        observed=wires.get(i,{})
        tokens+=max(t,observed.get("observedTokens") or 0)
        cost+=max(u,observed.get("observedCostUnits") or 0)
    return Liability(tokens,cost)

def chain(call,records):
    return [records[i] for i in (call.invocation_id,*call.reissues) if i in records]

def row_stop_reason(m,records,row_id,now):
    histories=[(c,chain(c,records)) for c in m.calls.values() if c.row_id==row_id]
    if any(a.state=="indeterminate" for _,h in histories for a in h):return "indeterminate"
    if any(h and ((h[-1].state in REISSUABLE and (len(h)==1+len(c.reissues)
            or now>=h[0].reserved_at_epoch+REISSUE_WINDOW_SECONDS)) or
            (len(h)>1 and h[-1].state=="reserved"
             and now>=h[0].reserved_at_epoch+REISSUE_WINDOW_SECONDS))
            for c,h in histories):
        return "reissue_exhausted"
    return None

def require_dispatch_row(s,m,records,attempt_id,now):
    """Reservation is not a permit: recheck row and window at start/write."""
    call=m.calls[m.attempts[attempt_id]]
    _require(call.row_id not in s.get("stoppedRows",{}),"MEA_PHASE_ROW_STOPPED")
    reason=row_stop_reason(m,records,call.row_id,now)
    _require(reason!="indeterminate","MEA_PHASE_ROW_INDETERMINATE")
    _require(reason!="reissue_exhausted","MEA_PHASE_ROW_REISSUE_EXHAUSTED")
    if attempt_id!=call.invocation_id:
        _require(now<chain(call,records)[0].reserved_at_epoch+REISSUE_WINDOW_SECONDS,
                 "MEA_PHASE_REISSUE_EXPIRED")

def finalizer_not_required(m,records,call):
    workers=[c for c in m.calls.values() if c.row_id==call.row_id and c.call_role=="work"]
    return call.call_role=="finalizer" and bool(workers) and all(
        (h:=chain(c,records)) and h[-1].state=="failed" for c in workers)

def closure(m,records,s,now,*,logical_policy=1):
    _require(type(logical_policy) is int and logical_policy in {1,2},"MEA_PHASE_CLOSURE_POLICY")
    _require(not any(a.state in OPEN for a in records.values()),"MEA_PHASE_OPEN_LIABILITY")
    logical={}
    stopped=s.get("stoppedRows",{})
    for i,c in m.calls.items():
        h=chain(c,records)
        if i in s.get("omitted",{}): logical[i]="not_required"
        elif h and h[-1].state in {"succeeded","failed","indeterminate"}:
            _require(h[-1].state!="indeterminate" or s["paused"] or c.row_id in stopped,
                     "MEA_PHASE_ROW_STOP_REQUIRED")
            logical[i]=h[-1].state
        elif logical_policy==2 and h and h[-1].state in REISSUABLE and (
                len(h)==1+len(c.reissues) or now>=h[0].reserved_at_epoch+REISSUE_WINDOW_SECONDS):
            _require(s["paused"] or c.row_id in stopped,"MEA_PHASE_ROW_STOP_REQUIRED")
            logical[i]="reissue_exhausted"
        elif c.row_id in stopped:
            logical[i]="not_sent_row_stopped" if logical_policy==2 or not h else h[-1].state
        elif s["paused"]:
            logical[i]="not_sent_phase_ended" if logical_policy==2 or not h else h[-1].state
        else: _require(False,"MEA_PHASE_UNFINISHED")
    complete=not s["paused"] and not stopped and all(
        v in {"succeeded","failed","not_required"} for v in logical.values())
    return {"ending":"complete" if complete else "halted","closedEpoch":now,"logicalDispositions":logical}


def reduce_event(current,event):
    typ=event["eventType"]
    now=_integer(event["nowEpoch"],1,253402300799)
    _require(typ in EVENTS,"MEA_PHASE_EVENT")
    if typ=="ManifestPhaseAttached":
        _require(current is None,"MEA_PHASE_ALREADY_ATTACHED")
        s={k:v for k,v in event.items() if k not in {"eventType","nowEpoch"}}
        m=project(s)
        _require(m.phase in {"P1a","P1b","P2"} and now<m.expires_at_epoch,"MEA_PHASE_KIND")
        s.update(attempts={},paused=False,pauseReason=None,lastEpoch=now,liability={"tokens":0,"cost_units":0})
        return s
    _require(current is not None and current["grantId"]==event["grantId"],"MEA_PHASE_STATE")
    s=deepcopy(current)
    _require("closed" not in s,"MEA_PHASE_CLOSED")
    _require(now>=s["lastEpoch"],"MEA_PHASE_CLOCK_BACKWARD")
    m=project(s); records=attempts(s)
    wires=s.get("wires",{})
    _require(asdict(liability(m,records,wires))==s["liability"],"MEA_PHASE_LIABILITY")
    if typ=="ManifestPhaseReserved":
        _require(not s["paused"],"MEA_PHASE_PAUSED")
        i=event["attemptId"]
        evaluate_admission(m,attempt_id=i,now_epoch=now,revoked=False,attempts=records,
                           omitted=frozenset(s.get("omitted",{})),stopped_rows=frozenset(s.get("stoppedRows",{})),liability=liability(m,records,wires))
        records[i]=Attempt("reserved",now)
    elif typ=="ManifestPhaseReservationReleased":
        i=event["attemptId"]
        _require(not s["paused"] and now<m.expires_at_epoch,"MEA_PHASE_INACTIVE")
        _require(i in records and records[i].state=="reserved" and i not in wires,
                 "MEA_PHASE_UNSTARTED_REQUIRED")
        _require(m.calls[m.attempts[i]].row_id not in s.get("stoppedRows",{}),"MEA_PHASE_ROW_STOPPED")
        proof=digest(("offline-unstarted-release-v1:"+s["grantId"]+":"+i+":"+str(now)).encode())
        records[i]=Attempt("never_dispatched_proven",records[i].reserved_at_epoch,now,proof,0,0)
    elif typ=="ManifestPhaseStarted":
        _require(not s["paused"] and now<m.expires_at_epoch,"MEA_PHASE_INACTIVE")
        i=event["attemptId"]
        _require(i in records and records[i].state=="reserved","MEA_PHASE_NOT_RESERVED")
        c=m.calls[m.attempts[i]]
        require_dispatch_row(s,m,records,i,now)
        for other,record in records.items():
            x=m.calls[m.attempts[other]]
            if x.row_id!=c.row_id: continue
            _require(record.state!="indeterminate","MEA_PHASE_ROW_INDETERMINATE")
            if x.wave==c.wave and x.call_sequence<c.call_sequence:
                _require(record.state!="reserved","MEA_PHASE_START_ORDER")
        records[i]=Attempt("started",records[i].reserved_at_epoch)
        if "fixtureRequestDigest" in event:
            _require(event["fixtureRequestDigest"]==digest(fixture_body(s,i)),"MEA_PHASE_FIXTURE_BINDING")
            s.setdefault("wires",{})[i]=wire.initial(c)
            s.setdefault("fixtureRequests",{})[i]=event["fixtureRequestDigest"]
    elif typ in {"ManifestPhaseWireChunk","ManifestPhaseWireClosed"}:
        i=event["attemptId"]
        _require(i in records and records[i].state=="started" and i in wires
                 and i not in s.get("wireCandidates",{}),"MEA_PHASE_WIRE_STATE")
        c=m.calls[m.attempts[i]]
        if typ=="ManifestPhaseWireChunk":
            wires[i]=wire.ingest(wires[i],decode(event["dataBase64"]),event["sequence"])
            observed=wires[i]
            if (observed["unboundedUsage"] or (observed["observedTokens"] or 0)>c.token_limit
                    or (observed["observedCostUnits"] or 0)>c.max_cost_units):
                s.update(paused=True,pauseReason=s["pauseReason"] or "wire_overrun")
        else:
            candidate=wire.conclude(wires[i],m,c,fault=event["fault"],ending_policy=event.get("endingPolicy",1))
            s.setdefault("wireCandidates",{})[i]=asdict(candidate)
            if candidate.ending!="wire_complete":
                proof=candidate.evidence_digest or digest(("offline-wire-close:"+s["grantId"]+":"+i+":"+str(now)).encode())
                records[i]=Attempt(candidate.ending,records[i].reserved_at_epoch,now,proof,candidate.tokens,candidate.cost_units)
            if candidate.stop_phase:s.update(paused=True,pauseReason=s["pauseReason"] or candidate.reason)
    elif typ=="ManifestPhaseArtifactShapeObserved":
        i=event["attemptId"]
        candidate=s.get("wireCandidates",{}).get(i)
        _require(i in records and records[i].state=="started" and candidate is not None
                 and candidate["ending"]=="wire_complete"
                 and i not in s.get("artifactShapes",{}),"MEA_PHASE_SHAPE_STATE")
        visible=candidate["visible"]
        _require(type(visible) is str and digest(visible.encode())==candidate["visible_digest"],
                 "MEA_PHASE_SHAPE_VISIBLE")
        # Only a mechanical shape observation. No tokenizer result or
        # checker receipt yet: even malformed shape remains pending until
        # the pinned validator settles it. Never reduce liability.
        try:
            artifact=canonical_artifact(visible)
        except ManifestDenied as exc:
            shape={"status":"structural_invalid","reason":str(exc),"artifactDigest":None}
        else:
            shape={"status":"structural_valid","reason":None,"artifactDigest":digest(artifact.encode())}
        shape.update(visibleDigest=candidate["visible_digest"],epoch=now)
        s.setdefault("artifactShapes",{})[i]=shape
    elif typ=="ManifestPhaseRowStopped":
        row=event["rowId"]
        _require(row in m.rows and row not in s.get("stoppedRows",{}),"MEA_PHASE_ROW_STOP_STATE")
        reason=row_stop_reason(m,records,row,now)
        _require(reason is not None,"MEA_PHASE_ROW_STOP_PREDICATE")
        s.setdefault("stoppedRows",{})[row]={"reason":reason,"epoch":now}
        for i,a in records.items():
            if a.state=="reserved" and m.calls[m.attempts[i]].row_id==row:
                proof=digest(("offline-row-stop-v1:"+s["grantId"]+":"+i+":"+str(now)).encode())
                records[i]=Attempt("never_dispatched_proven",a.reserved_at_epoch,now,proof,0,0)
    elif typ=="ManifestPhaseOmitted":
        i=event["invocationId"]
        _require(i in m.calls and i not in s.get("omitted",{}),"MEA_PHASE_OMISSION_STATE")
        c=m.calls[i]
        _require(not chain(c,records) and finalizer_not_required(m,records,c),"MEA_PHASE_OMISSION_PREDICATE")
        s.setdefault("omitted",{})[i]={"reason":"all_workers_failed","epoch":now}
    elif typ=="ManifestPhaseClosed":
        s["closed"]=closure(m,records,s,now,logical_policy=event.get("logicalPolicy",1))
    elif typ=="ManifestPhasePaused":
        _require(not s["paused"],"MEA_PHASE_PAUSED")
        s.update(paused=True,pauseReason="operator_pause")
    elif typ=="ManifestPhaseRecovered":
        # No external observation is accepted. Evidence is mechanically
        # derived from the prior durable attempt state, not caller testimony.
        policy=event.get("recoveryPolicy",1)
        _require(type(policy) is int and policy in {1,2,3},"MEA_PHASE_RECOVERY_POLICY")
        # Policy 2 preserves a durably closed complete wire for the local
        # validator/checker. It is NOT success and does not release liability.
        # Policy 1 remains available only for historical replay.
        pending={i for i,a in records.items() if policy in {2,3} and a.state=="started"
                 and s.get("wireCandidates",{}).get(i,{}).get("ending")=="wire_complete"}
        _require(not s["paused"] or any(a.state in OPEN and i not in pending
                     for i,a in records.items()),"MEA_PHASE_RECOVERED")
        if policy==3:
            # Reconstruct a missing close from already durable wire only. A
            # complete answer remains pending, even if the transport died.
            for i,a in records.items():
                if a.state!="started" or i not in wires or i in s.get("wireCandidates",{}): continue
                candidate=wire.conclude(wires[i],m,m.calls[m.attempts[i]],fault="worker_lost")
                s.setdefault("wireCandidates",{})[i]=asdict(candidate)
                if candidate.ending=="wire_complete":
                    pending.add(i)
                else:
                    proof=candidate.evidence_digest or digest(("offline-recovery-wire-v3:"+s["grantId"]+":"+i+":"+str(now)).encode())
                    records[i]=Attempt(candidate.ending,a.reserved_at_epoch,now,proof,candidate.tokens,candidate.cost_units)
        for i,a in records.items():
            if a.state not in OPEN or i in pending: continue
            proof=digest(("offline-recovery-v1:"+s["grantId"]+":"+i+":"+a.state+":"+str(now)).encode())
            zero=a.state=="reserved"
            records[i]=Attempt("never_dispatched_proven" if zero else "indeterminate",
                               a.reserved_at_epoch,now,proof,0 if zero else None,0 if zero else None)
        s.update(paused=True,pauseReason=s["pauseReason"] or "startup_recovery")
    s.update(attempts={i:asdict(a) for i,a in records.items()},lastEpoch=now,
             liability=asdict(liability(m,records,s.get("wires",{}))))
    return s
