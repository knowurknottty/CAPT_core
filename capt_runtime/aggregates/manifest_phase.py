"""Pure reducer shared by transactional admission and ledger replay.

This incremental offline lifecycle contains no transport, scientific
settlement or externally authored zero proof. Recovery is deliberately
conservative: a started attempt is indeterminate, reserved-only is zero.
"""
from copy import deepcopy
from dataclasses import asdict
import base64
from ..manifest_execution_contract import _require, _integer, _string, digest, load_manifest, Liability
from ..manifest_execution_admission import Attempt, evaluate_admission, OPEN, REISSUABLE

KIND_STREAM="manhattan_offline_phase"
EVENTS={
    "ManifestPhaseAttached":"manifest_phase_attach",
    "ManifestPhaseReserved":"manifest_phase_reserve",
    "ManifestPhaseStarted":"manifest_phase_start",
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

def liability(m, records):
    tokens=cost=0
    for i,a in records.items():
        c=m.calls[m.attempts[i]]
        if a.state in REISSUABLE:
            _require(a.reported_tokens==a.reported_cost_units==0,"MEA_PHASE_ZERO_PROOF")
            continue
        tokens+=max(c.token_limit,a.reported_tokens or 0) if a.state in OPEN or a.state=="indeterminate" else (
            c.token_limit if a.reported_tokens is None else a.reported_tokens)
        cost+=max(c.max_cost_units,a.reported_cost_units or 0) if a.state in OPEN or a.state=="indeterminate" else (
            c.max_cost_units if a.reported_cost_units is None else a.reported_cost_units)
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
    _require(asdict(liability(m,records))==s["liability"],"MEA_PHASE_LIABILITY")
    if typ=="ManifestPhaseReserved":
        _require(not s["paused"],"MEA_PHASE_PAUSED")
        i=event["attemptId"]
        evaluate_admission(m,attempt_id=i,now_epoch=now,revoked=False,attempts=records,
                           omitted=frozenset(),stopped_rows=frozenset(),liability=liability(m,records))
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
             liability=asdict(liability(m,records)))
    return s
