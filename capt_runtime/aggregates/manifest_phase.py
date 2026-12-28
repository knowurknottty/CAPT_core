"""Pure reducer shared by transactional admission and ledger replay.

This incremental offline lifecycle contains no transport, scientific
settlement or externally authored zero proof. Recovery is deliberately
conservative: a started attempt is indeterminate, reserved-only is zero.
"""
from copy import deepcopy
from dataclasses import asdict
import base64
from ..manifest_execution_contract import _require, _integer, _string, digest, load_manifest, Liability
from ..contracts import canonical_json
from .. import manifest_phase_wire as wire
from ..manifest_execution_admission import Attempt, evaluate_admission, OPEN, REISSUABLE

KIND_STREAM="manhattan_offline_phase"
EVENTS={
    "ManifestPhaseAttached":"manifest_phase_attach",
    "ManifestPhaseReserved":"manifest_phase_reserve",
    "ManifestPhaseStarted":"manifest_phase_start",
    "ManifestPhaseWireChunk":"manifest_phase_observe",
    "ManifestPhaseWireClosed":"manifest_phase_observe",
    "ManifestPhaseRecovered":"manifest_phase_recover",
    "ManifestPhasePaused":"manifest_phase_pause",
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
    _require(now>=s["lastEpoch"],"MEA_PHASE_CLOCK_BACKWARD")
    m=project(s); records=attempts(s)
    wires=s.get("wires",{})
    _require(asdict(liability(m,records,wires))==s["liability"],"MEA_PHASE_LIABILITY")
    if typ=="ManifestPhaseReserved":
        _require(not s["paused"],"MEA_PHASE_PAUSED")
        i=event["attemptId"]
        evaluate_admission(m,attempt_id=i,now_epoch=now,revoked=False,attempts=records,
                           omitted=frozenset(),stopped_rows=frozenset(),liability=liability(m,records,wires))
        records[i]=Attempt("reserved",now)
    elif typ=="ManifestPhaseStarted":
        _require(not s["paused"] and now<m.expires_at_epoch,"MEA_PHASE_INACTIVE")
        i=event["attemptId"]
        _require(i in records and records[i].state=="reserved","MEA_PHASE_NOT_RESERVED")
        c=m.calls[m.attempts[i]]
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
            candidate=wire.conclude(wires[i],m,c,fault=event["fault"])
            s.setdefault("wireCandidates",{})[i]=asdict(candidate)
            if candidate.ending!="wire_complete":
                proof=candidate.evidence_digest or digest(("offline-wire-close:"+s["grantId"]+":"+i+":"+str(now)).encode())
                records[i]=Attempt(candidate.ending,records[i].reserved_at_epoch,now,proof,candidate.tokens,candidate.cost_units)
            if candidate.stop_phase:s.update(paused=True,pauseReason=s["pauseReason"] or candidate.reason)
    elif typ=="ManifestPhasePaused":
        _require(not s["paused"],"MEA_PHASE_PAUSED")
        s.update(paused=True,pauseReason="operator_pause")
    elif typ=="ManifestPhaseRecovered":
        # No external observation is accepted. Evidence is mechanically
        # derived from the prior durable attempt state, not caller testimony.
        _require(not s["paused"] or any(a.state in OPEN for a in records.values()),"MEA_PHASE_RECOVERED")
        for i,a in records.items():
            if a.state not in OPEN: continue
            proof=digest(("offline-recovery-v1:"+s["grantId"]+":"+i+":"+a.state+":"+str(now)).encode())
            zero=a.state=="reserved"
            records[i]=Attempt("never_dispatched_proven" if zero else "indeterminate",
                               a.reserved_at_epoch,now,proof,0 if zero else None,0 if zero else None)
        s.update(paused=True,pauseReason=s["pauseReason"] or "startup_recovery")
    s.update(attempts={i:asdict(a) for i,a in records.items()},lastEpoch=now,
             liability=asdict(liability(m,records,s.get("wires",{}))))
    return s
