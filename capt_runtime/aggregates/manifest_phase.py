"""Pure reducer shared by transactional admission and ledger replay.

This incremental offline lifecycle contains no transport, scientific
settlement or externally authored zero proof. Recovery is deliberately
conservative: an unresolved start is indeterminate, reserved-only is zero.
"""
from copy import deepcopy
from dataclasses import asdict
import base64
import json
from ..manifest_execution_contract import ManifestDenied, _require, _integer, _string, digest, load_manifest, Liability
from ..contracts import canonical_json
from .. import manifest_phase_wire as wire
from ..provider_http_evidence import GENERATION_ID, WAIT_SECONDS, RECORD_BODY_LIMIT, parse_record, successful_record
from ..manifest_native_record_wait import CADENCE_SECONDS
from ..offline_probe_http import lookup_frame, request_header
from ..provider_http_evidence import capture_head, ERROR_BODY_LIMIT, HTTPHead, observe_error
from ..manifest_phase_settlement import canonical_artifact, artifact_receipt, ARTIFACT_TOKEN_CEILING, check_receipt, ArtifactReceipt
from ..manifest_phase_sources import verify_task
from ..manifest_phase_inputs import derive_prepared
from ..manifest_validation_host import CHECK_STOP, CHECK_FAULTS
from ..manifest_execution_admission import Attempt, evaluate_admission, OPEN, REISSUABLE, REISSUE_WINDOW_SECONDS

KIND_STREAM="manhattan_offline_phase"
EVENTS={
    "ManifestPhaseAttached":"manifest_phase_attach",
    "ManifestPhaseReserved":"manifest_phase_reserve",
    "ManifestPhasePromptPrepared":"manifest_phase_observe",
    "ManifestPhaseStarted":"manifest_phase_start",
    "ManifestPhaseReservationReleased":"manifest_phase_release_unstarted",
    "ManifestPhaseHTTPHeadObserved":"manifest_phase_observe",
    "ManifestPhaseWireChunk":"manifest_phase_observe",
    "ManifestPhaseWireClosed":"manifest_phase_observe",
    "ManifestPhaseRecordLookupStarted":"manifest_phase_observe",
    "ManifestPhaseRecordLookupObserved":"manifest_phase_observe",
    "ManifestPhaseRecordWaitExpired":"manifest_phase_observe",
    "ManifestPhaseLateRecordLookupStarted":"manifest_phase_observe",
    "ManifestPhaseLateRecordLookupObserved":"manifest_phase_observe",
    "ManifestPhaseLateRecordLookupAbandoned":"manifest_phase_recover",
    "ManifestPhaseArtifactShapeObserved":"manifest_phase_observe",
    "ManifestPhaseValidationObserved":"manifest_phase_observe",
    "ManifestPhaseArtifactSettled":"manifest_phase_observe",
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

def generation_claims(s):
    """Durable valid provider IDs, deduplicated within each attempt."""
    claims={}
    for i,w in s.get("wires",{}).items():
        head=s.get("httpHeads",{}).get(i,{}).get("head",{})
        ids={w.get("generationId"),head.get("generation_id")}
        claims[i]=frozenset(g for g in ids if type(g) is str and GENERATION_ID.fullmatch(g))
    return claims


def duplicate_claims(phases):
    owners={}
    for s in phases:
        for i,ids in generation_claims(s).items():
            for g in ids:owners.setdefault(g,set()).add((s["grantId"],i))
    return frozenset(owner for group in owners.values() if len(group)>1 for owner in group)


def liability(m, records, wires=None):
    tokens=cost=0
    wires=wires or {}
    for i,a in records.items():
        c=m.calls[m.attempts[i]]
        observed=wires.get(i,{})
        if observed.get("generationConflict"):
            # A duplicate invalidates financial certainty, not a previously
            # committed scientific receipt. Reinstate the conservative hold.
            tokens+=max(c.token_limit,a.reported_tokens or 0,observed.get("observedTokens") or 0)
            cost+=max(c.max_cost_units,a.reported_cost_units or 0,observed.get("observedCostUnits") or 0)
            continue
        if a.state in REISSUABLE:
            _require(a.reported_tokens==a.reported_cost_units==0,"MEA_PHASE_ZERO_PROOF")
            continue
        t=max(c.token_limit,a.reported_tokens or 0) if a.state in OPEN or a.state=="indeterminate" else (
            c.token_limit if a.reported_tokens is None else a.reported_tokens)
        u=max(c.max_cost_units,a.reported_cost_units or 0) if a.state in OPEN or a.state=="indeterminate" else (
            c.max_cost_units if a.reported_cost_units is None else a.reported_cost_units)
        observed=wires.get(i,{})
        if "fixtureCostSettlement" in observed:
            # Simulation only: this ledger is cap.manhattan.phase.offline.
            # This is an exact local-peer record, never a provider credential
            # or authority to release a live account's liability.
            u=observed["fixtureCostSettlement"]["costUnits"]
            _require(a.state in {"failed","indeterminate","succeeded"} and a.reported_cost_units==u,"MEA_FIXTURE_COST_SETTLEMENT")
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

def require_no_validation_fault(s,m,records,row_id):
    _require(not any(records[i].state=="started" and w["ending"] is None
                     and m.calls[m.attempts[i]].row_id==row_id
                     for i,w in s.get("recordWaits",{}).items()),"MEA_PHASE_ROW_RECORD_PENDING")
    _require(not any(records[i].state=="started" and v["status"]=="tokenizer_fault"
                     and m.calls[m.attempts[i]].row_id==row_id
                     for i,v in s.get("validations",{}).items()),"MEA_PHASE_ROW_VALIDATION_PENDING")
    _require(not any(records[i].state=="started" and v.get("fault") is not None
                     and m.calls[m.attempts[i]].row_id==row_id
                     for i,v in s.get("checks",{}).items()),"MEA_PHASE_ROW_CHECK_PENDING")


def require_dispatch_row(s,m,records,attempt_id,now):
    """Reservation is not a permit: recheck row and window at start/write."""
    call=m.calls[m.attempts[attempt_id]]
    require_no_validation_fault(s,m,records,call.row_id)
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
    _require(type(logical_policy) is int and logical_policy in {1,2,3},"MEA_PHASE_CLOSURE_POLICY")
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
        elif logical_policy in {2,3} and h and h[-1].state in REISSUABLE and (
                len(h)==1+len(c.reissues) or now>=h[0].reserved_at_epoch+REISSUE_WINDOW_SECONDS):
            _require(s["paused"] or c.row_id in stopped,"MEA_PHASE_ROW_STOP_REQUIRED")
            logical[i]="reissue_exhausted"
        elif c.row_id in stopped:
            logical[i]="not_sent_row_stopped" if logical_policy in {2,3} or not h else h[-1].state
        elif s["paused"]:
            logical[i]="not_sent_phase_ended" if logical_policy in {2,3} or not h else h[-1].state
        else: _require(False,"MEA_PHASE_UNFINISHED")
    complete=not s["paused"] and not stopped and all(
        v in {"succeeded","failed","not_required"} for v in logical.values())
    return {"ending":"complete" if complete else "halted","closedEpoch":now,"logicalDispositions":logical}


def record_wait(s,i,candidate,now,*,bind_tls=False):
    """Only a durable, ID-correlated provider error opens an offline wait."""
    if (candidate.ending!="indeterminate" or candidate.reason!="provider_error"
            or candidate.stop_phase or not candidate.generation_id
            or not GENERATION_ID.fullmatch(candidate.generation_id)):
        return False
    w=s["wires"][i]
    if (any(other!=i and prior.get("generationId")==candidate.generation_id
           for other,prior in s["wires"].items()) or
        any(other!=i and prior["head"]["generation_id"]==candidate.generation_id
            for other,prior in s.get("httpHeads",{}).items())):
        s.update(paused=True,pauseReason=s["pauseReason"] or "duplicate_generation_id")
        return False
    if w["refusal"] or w["unboundedUsage"]:return False
    ended=s.get("errorEpochs",{}).get(i)
    if ended is None:return False
    s.setdefault("recordWaits",{})[i]={"generationId":candidate.generation_id,
        "errorEpoch":ended,"cutoffEpoch":ended+WAIT_SECONDS,"lastStart":None,
        "inFlight":False,"observations":[],"ending":None}
    if bind_tls and i in s.get("httpRequests",{}):
        _require(i in s.get("httpHeads",{}),"MEA_RECORD_TLS_ORIGIN")
        s["recordWaits"][i]["originPeerDigest"]=s["httpHeads"][i]["requestProof"]["tlsPeerDigest"]
    return True


def resolve_record(s,records,i,now,ending,proof,*,cost=None,tokens=None):
    wait=s["recordWaits"][i]
    wait.update(ending=ending,inFlight=False,settledEpoch=now)
    a=records[i]
    records[i]=Attempt(ending,a.reserved_at_epoch,now,proof,tokens,cost)


def terminal_cost_context(s,i):
    """An exact terminal local TLS origin, never a new inference/reissue.

    No inference deadline or scientific state can be changed by this lookup.
    Existing error waits use their original bounded protocol instead.
    """
    a=s["attempts"].get(i,{})
    if a.get("state") not in {"succeeded","failed","indeterminate"}:return None
    if i in s.get("recordWaits",{}):return None
    if i in s.get("wires",{}) and ("fixtureCostSettlement" in s["wires"][i] or s["wires"][i].get("generationConflict")):return None
    h=s.get("httpHeads",{}).get(i);candidate=s.get("wireCandidates",{}).get(i)
    if not h or not candidate or candidate["stop_phase"]:return None
    generation=candidate["generation_id"] or h["head"]["generation_id"]
    if not generation or not GENERATION_ID.fullmatch(generation):return None
    if h["head"]["generation_id"] not in {None,generation}:return None
    if (any(j!=i and w.get("generationId")==generation for j,w in s["wires"].items())
        or any(j!=i and x["head"]["generation_id"]==generation for j,x in s.get("httpHeads",{}).items())):
        return None
    return {"generationId":generation,"originPeerDigest":h["requestProof"]["tlsPeerDigest"],
            "scientificEnding":a["state"],"scientificReceipt":a["evidence_hash"]}


def record_request(s,i,*,transport_kind=None,terminal=False):
    if terminal:
        w=terminal_cost_context(s,i)
        _require(w is not None and transport_kind=="local_tls","MEA_TERMINAL_COST_SCOPE")
    else:
        w=s.get("recordWaits",{}).get(i)
        _require(w is not None,"MEA_RECORD_WAIT_STATE")
    if transport_kind=="local_tls":return lookup_frame(w["generationId"])
    _require("originPeerDigest" not in w,"MEA_RECORD_TLS_REQUIRED")
    _require(transport_kind is None,"MEA_RECORD_TRANSPORT_KIND")
    return canonical_json({"kind":"manhattan-offline-generation-record-v1",
        "grantId":s["grantId"],"attemptId":i,"generationId":w["generationId"]}).encode()


def apply_tls_receipt(event,receipt):
    if event.get("transportKind")=="local_tls":
        peer=event.get("tlsPeerDigest")
        _require(peer is None or (type(peer) is str and len(peer)==71 and peer.startswith("sha256:")
                 and all(c in "0123456789abcdef" for c in peer[7:])),"MEA_RECORD_TLS_PEER")
        _require(not event["complete"] or peer is not None,"MEA_RECORD_TLS_PEER")
        receipt.update(transportKind="local_tls",tlsPeerDigest=peer)
    else:_require("tlsPeerDigest" not in event,"MEA_RECORD_TRANSPORT_KIND")


def bound_record(s,i,w,receipt,r):
    """Merge same-peer fixture facts; conflicting known fields never refund."""
    if "originPeerDigest" not in w:return r
    if receipt.get("tlsPeerDigest")!=w["originPeerDigest"]:
        receipt["status"]="wrong_peer"
        return None
    if r is None:return None
    prior=w.setdefault("recordFacts",{})
    fields=("native_prompt","native_completion","native_reasoning","normalized_completion","cost_units")
    conflict=any(getattr(r,k) is not None and k in prior and prior[k]!=getattr(r,k) for k in fields)
    observed=s["wires"][i]
    conflict=conflict or (r.zero_proven and bool(observed["contentBytes"] or observed["reasoningBytes"]
        or observed["observedTokens"] or observed["observedCostUnits"] or prior.get("outputPositive")))
    conflict=conflict or (r.cost_units is not None and (observed["observedCostUnits"] or 0)>r.cost_units)
    if "scientificEnding" in w:
        candidate=s["wireCandidates"][i]
        # Complete stream usage is an independent exact observation; partial
        # usage is only a floor. Never silently replace a contradictory cost.
        if candidate["tokens"] is not None and candidate["cost_units"] is not None and r.cost_units is not None:
            conflict=conflict or candidate["cost_units"]!=r.cost_units
        usage=observed.get("usage") or {}
        if r.normalized_completion is not None and candidate["tokens"] is not None and usage.get("completion") is not None:
            conflict=conflict or r.normalized_completion!=usage["completion"]
    for k in fields:
        v=getattr(r,k)
        if v is not None:prior[k]=max(prior.get(k,v),v)
    prior["outputPositive"]=prior.get("outputPositive",False) or r.output_positive
    if conflict or w.get("recordConflict"):
        w["recordConflict"]=True
        observed.pop("fixtureCostSettlement",None)
        receipt["status"]="conflict"
        s.update(paused=True,pauseReason=s["pauseReason"] or "record_conflict")
    return r


def fixture_cost(s,i,w,r):
    if ("originPeerDigest" not in w or w.get("recordConflict") or s["wires"][i].get("generationConflict")
            or r is None or r.cost_units is None):
        return None
    s["wires"][i]["fixtureCostSettlement"]={"costUnits":r.cost_units,
        "recordDigest":r.evidence_digest,"tlsPeerDigest":w["originPeerDigest"]}
    return r.cost_units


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
    late=typ in {"ManifestPhaseLateRecordLookupStarted","ManifestPhaseLateRecordLookupObserved","ManifestPhaseLateRecordLookupAbandoned"}
    _require("closed" not in s or late,"MEA_PHASE_CLOSED")
    _require(now>=s["lastEpoch"],"MEA_PHASE_CLOCK_BACKWARD")
    m=project(s); records=attempts(s)
    wires=s.get("wires",{})
    _require(asdict(liability(m,records,wires))==s["liability"],"MEA_PHASE_LIABILITY")
    conflicts=event.get("generationConflicts",[])
    _require(type(conflicts) is list and conflicts==sorted(set(conflicts)) and all(i in wires for i in conflicts),
             "MEA_GENERATION_CONFLICT_SET")
    if conflicts:
        s.update(paused=True,pauseReason=s["pauseReason"] or "duplicate_generation_id")
        for i in conflicts:
            wires[i]["generationConflict"]=True
            w=s.get("recordWaits",{}).get(i)
            if w is not None:w["recordConflict"]=True
    if typ=="ManifestPhaseReserved":
        _require(not s["paused"],"MEA_PHASE_PAUSED")
        i=event["attemptId"]
        _require(i in m.attempts,"MEA_UNKNOWN_ATTEMPT")
        require_no_validation_fault(s,m,records,m.calls[m.attempts[i]].row_id)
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
    elif typ=="ManifestPhasePromptPrepared":
        i=event["attemptId"]
        _require(not s["paused"] and now<m.expires_at_epoch,"MEA_PHASE_INACTIVE")
        _require(i in records and records[i].state=="reserved" and i not in s.get("preparedRequests",{}),
                 "MEA_INPUT_PREPARE_STATE")
        require_dispatch_row(s,m,records,i,now)
        s.setdefault("preparedRequests",{})[i]=derive_prepared(m,s,event)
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
        prepared=s.get("preparedRequests",{}).get(i)
        _require(("preparedRequestDigest" in event)==(prepared is not None)
                 and not ("fixtureRequestDigest" in event and prepared is not None),
                 "MEA_INPUT_START_BINDING")
        records[i]=Attempt("started",records[i].reserved_at_epoch)
        if prepared is not None:
            _require(event["preparedRequestDigest"]==prepared["requestDigest"]==digest(decode(prepared["requestBase64"])),
                     "MEA_INPUT_START_BINDING")
            s.setdefault("wires",{})[i]=wire.initial(c)
            s.setdefault("fixtureRequests",{})[i]=event["preparedRequestDigest"]
        if "fixtureRequestDigest" in event:
            _require(event["fixtureRequestDigest"]==digest(fixture_body(s,i)),"MEA_PHASE_FIXTURE_BINDING")
            s.setdefault("wires",{})[i]=wire.initial(c)
            s.setdefault("fixtureRequests",{})[i]=event["fixtureRequestDigest"]
        if "transportKind" in event:
            _require(event["transportKind"]=="local_tls" and i in s.get("fixtureRequests",{}),"MEA_HTTP_TRANSPORT")
            s.setdefault("httpRequests",{})[i]="local_tls"
    elif typ=="ManifestPhaseHTTPHeadObserved":
        i=event["attemptId"]
        _require(s.get("httpRequests",{}).get(i)=="local_tls" and records[i].state=="started"
                 and i not in s.get("httpHeads",{}) and i not in s.get("wireCandidates",{}),"MEA_HTTP_HEAD_STATE")
        head_raw=decode(event["headBase64"]);proof_raw=decode(event["requestProofBase64"])
        h=json.loads(head_raw);p=json.loads(proof_raw)
        _require(canonical_json(h).encode()==head_raw and canonical_json(p).encode()==proof_raw,"MEA_HTTP_CANONICAL")
        _require(set(h)=={"status","observed_epoch","generation_id","content_type"},"MEA_HTTP_HEAD")
        projected=capture_head(h["status"],[(k,v) for k,v in (("x-generation-id",h["generation_id"]),("content-type",h["content_type"])) if v is not None],h["observed_epoch"])
        _require(asdict(projected)==h and h["observed_epoch"]<=now,"MEA_HTTP_HEAD")
        body=decode(s["preparedRequests"][i]["requestBase64"]) if i in s.get("preparedRequests",{}) else fixture_body(s,i)
        header=request_header(len(body))
        _require(set(p)=={"requestDigest","requestBytes","headerDigest","frameDigest","tlsPeerDigest","tlsVersion","tlsHost"}
                 and p["requestDigest"]==digest(body)==s["fixtureRequests"][i] and p["requestBytes"]==len(body)
                 and p["headerDigest"]==digest(header) and p["frameDigest"]==digest(header+body)
                 and p["tlsHost"]=="fixture.invalid" and p["tlsVersion"] in {"TLSv1.2","TLSv1.3"},"MEA_HTTP_REQUEST_PROOF")
        peer=p["tlsPeerDigest"]
        _require(type(peer) is str and len(peer)==71 and peer.startswith("sha256:") and all(c in "0123456789abcdef" for c in peer[7:]),"MEA_HTTP_PEER")
        s.setdefault("httpHeads",{})[i]={"head":h,"requestProof":p}
    elif typ in {"ManifestPhaseWireChunk","ManifestPhaseWireClosed"}:
        i=event["attemptId"]
        _require(i in records and records[i].state=="started" and i in wires
                 and i not in s.get("wireCandidates",{}),"MEA_PHASE_WIRE_STATE")
        c=m.calls[m.attempts[i]]
        is_http=i in s.get("httpRequests",{})
        head=s.get("httpHeads",{}).get(i,{}).get("head")
        if typ=="ManifestPhaseWireChunk":
            _require(not is_http or (head is not None and head["status"]==200),"MEA_HTTP_STREAM_HEAD")
            if event.get("recordPolicy")==3:wires[i]["usagePolicy"]=2
            wires[i]=wire.ingest(wires[i],decode(event["dataBase64"]),event["sequence"])
            observed=wires[i]
            if event.get("recordPolicy") in {2,3} and observed["terminal"]=="error":
                s.setdefault("errorEpochs",{}).setdefault(i,now)
            if (observed["unboundedUsage"] or (observed["observedTokens"] or 0)>c.token_limit
                    or (observed["observedCostUnits"] or 0)>c.max_cost_units):
                s.update(paused=True,pauseReason=s["pauseReason"] or "wire_overrun")
        else:
            candidate=wire.conclude(wires[i],m,c,fault=event["fault"],ending_policy=event.get("endingPolicy",1))
            if is_http:
                _require(type(event.get("httpComplete")) is bool,"MEA_HTTP_CLOSE")
                # Policy 2 (C7): finish and full usage arrived in time, so an
                # untidy end of the HTTP body stays a recorded observation.
                _require(type(event.get("httpEndingPolicy",1)) is int and event.get("httpEndingPolicy",1) in {1,2},"MEA_HTTP_CLOSE")
                complete=event["httpComplete"]
                error=decode(event["httpErrorBase64"]) if "httpErrorBase64" in event else None
                _require((error is None or (head is not None and head["status"]!=200 and len(error)<=ERROR_BODY_LIMIT))
                         and (not complete or head is not None),"MEA_HTTP_CLOSE")
                s.setdefault("httpClosures",{})[i]={"complete":complete,"errorBase64":event.get("httpErrorBase64")}
                if head is not None and head["status"]!=200:
                    # No HTTP status or synthetic error body alone can release liability.
                    reason="http_error";stop=False
                    if 400<=head["status"]<=599:
                        report=observe_error(HTTPHead(**head),error or b"",observed_epoch=now,
                            body_complete=complete,output_observed=False,policy_v2=True)
                        stop=report.stop_scope is not None
                        reason=report.stop_scope or "provider_error"
                        s.setdefault("errorEpochs",{})[i]=head["observed_epoch"]
                    candidate=wire.WireCandidate("indeterminate",reason,None,None,head["generation_id"],
                        digest(error) if error is not None else None,None,None,stop)
                elif not complete and event.get("httpEndingPolicy",1)==1 and candidate.ending=="wire_complete":
                    candidate=wire.WireCandidate("indeterminate","http_incomplete",None,None,candidate.generation_id,
                        candidate.evidence_digest,None,None,candidate.stop_phase)
                elif head is not None and head["generation_id"] is not None and candidate.generation_id is not None and head["generation_id"]!=candidate.generation_id:
                    candidate=wire.WireCandidate("indeterminate","route_mismatch",None,None,candidate.generation_id,
                        candidate.evidence_digest,None,None,True)
            else:_require("httpComplete" not in event and "httpErrorBase64" not in event,"MEA_HTTP_TRANSPORT")
            if wires[i].get("generationConflict"):
                candidate=wire.WireCandidate("indeterminate","duplicate_generation_id",None,None,candidate.generation_id,
                    candidate.evidence_digest,None,None,True)
            s.setdefault("wireCandidates",{})[i]=asdict(candidate)
            if candidate.ending!="wire_complete" and not (event.get("recordPolicy")==2 and record_wait(s,i,candidate,now,bind_tls=event.get("recordBindingPolicy")==2)):
                proof=candidate.evidence_digest or digest(("offline-wire-close:"+s["grantId"]+":"+i+":"+str(now)).encode())
                accounting=event.get("accountingPolicy",1)
                _require(type(accounting) is int and accounting in {1,2},"MEA_PHASE_ACCOUNTING_POLICY")
                # Streamed usage remains evidence/lower bound, not permission
                # to release either charter-token or cost hold.
                records[i]=Attempt(candidate.ending,records[i].reserved_at_epoch,now,proof,
                                   candidate.tokens if accounting==1 else None,
                                   candidate.cost_units if accounting==1 else None)
            if candidate.stop_phase:s.update(paused=True,pauseReason=s["pauseReason"] or candidate.reason)
    elif typ in {"ManifestPhaseRecordLookupStarted","ManifestPhaseRecordLookupObserved","ManifestPhaseRecordWaitExpired"}:
        i=event["attemptId"]; w=s.get("recordWaits",{}).get(i)
        _require(w is not None and w["ending"] is None and records[i].state=="started","MEA_RECORD_WAIT_STATE")
        if typ=="ManifestPhaseRecordWaitExpired":
            _require(now>=w["cutoffEpoch"],"MEA_RECORD_WAIT_EARLY")
            proof=digest(canonical_json({"kind":"offline-record-timeout-v1","wait":w,"epoch":now}).encode())
            resolve_record(s,records,i,now,"indeterminate",proof)
        elif typ=="ManifestPhaseRecordLookupStarted":
            _require(not w["inFlight"] and now<w["cutoffEpoch"] and
                (w["lastStart"] is None or now>=w["lastStart"]+CADENCE_SECONDS),"MEA_RECORD_LOOKUP_CADENCE")
            _require(event["requestDigest"]==digest(record_request(s,i,transport_kind=event.get("transportKind"))),"MEA_RECORD_REQUEST_BINDING")
            w.update(lastStart=now,inFlight=True)
            if event.get("transportKind")=="local_tls":w["lookupTransportKind"]="local_tls"
            else:w.pop("lookupTransportKind",None)
        else:
            _require(w["inFlight"] and event["lastStart"]==w["lastStart"],"MEA_RECORD_LOOKUP_OWNER")
            raw=decode(event["responseBase64"])
            _require(len(raw)<=RECORD_BODY_LIMIT+3 and type(event["complete"]) is bool,"MEA_RECORD_LOOKUP_BOUND")
            w["inFlight"]=False
            _require(event.get("transportKind")==w.get("lookupTransportKind"),"MEA_RECORD_TRANSPORT_KIND")
            receipt={"epoch":now,"digest":digest(raw),"complete":event["complete"],"status":"unknown"}
            apply_tls_receipt(event,receipt)
            w["observations"].append(receipt)
            r=None
            if event["complete"] and len(raw)>=3 and raw[:3].isdigit():
                try:r=parse_record(int(raw[:3]),raw[3:],w["generationId"],policy_v2=True)
                except ManifestDenied:pass
            if r is not None:receipt.update(status="parsed",record=asdict(r))
            r=bound_record(s,i,w,receipt,r)
            c=m.calls[m.attempts[i]]
            cost=max(c.max_cost_units,r.cost_units or 0) if r is not None else None
            if cost is not None and cost>c.max_cost_units:
                s.update(paused=True,pauseReason=s["pauseReason"] or "record_overrun")
            if now>=w["cutoffEpoch"]:
                receipt["status"]="late"
                exact=fixture_cost(s,i,w,r)
                resolve_record(s,records,i,now,"indeterminate",receipt["digest"],cost=cost if exact is None else exact)
            elif w.get("recordConflict"):
                resolve_record(s,records,i,now,"indeterminate",receipt["digest"],cost=cost)
            elif r is not None:
                if r.output_positive or (r.cost_units or 0)>0:
                    # Native counts are not charter counts. Retain token hold.
                    exact=fixture_cost(s,i,w,r)
                    resolve_record(s,records,i,now,"failed",r.evidence_digest,cost=cost if exact is None else exact)
                elif r.zero_proven and (event.get("zeroPolicy")==2 or r.native_prompt==0) and not (s["wires"][i]["observedTokens"] or 0):
                    # C7 policy 2: native prompt count is evidence, not output.
                    # Policy 1 is retained for previously written records.
                    resolve_record(s,records,i,now,"refused_zero_proven",r.evidence_digest,cost=0,tokens=0)
    elif late:
        i=event["attemptId"];w=s.get("recordWaits",{}).get(i)
        a=records.get(i);history=s.setdefault("lateRecordLookups",{})
        terminal=(event.get("terminalPolicy")==2 if typ=="ManifestPhaseLateRecordLookupStarted"
                  else "terminalContext" in history.get(i,{}))
        if terminal:
            w=terminal_cost_context(s,i) if typ=="ManifestPhaseLateRecordLookupStarted" else history[i]["terminalContext"]
            _require(w is not None and a is not None and a.state==w["scientificEnding"]
                     and a.evidence_hash==w["scientificReceipt"],"MEA_TERMINAL_COST_SCOPE")
        else:
            _require(w is not None and w["ending"]=="indeterminate" and a is not None and
                     a.state=="indeterminate" and now>=w["cutoffEpoch"],"MEA_LATE_RECORD_STATE")
        if typ=="ManifestPhaseLateRecordLookupStarted":
            _require(i not in history and event["requestDigest"]==digest(record_request(s,i,transport_kind=event.get("transportKind"),terminal=terminal)),
                     "MEA_LATE_RECORD_ONCE")
            history[i]={"startEpoch":now,"status":"started"}
            if terminal:history[i]["terminalContext"]=w
            if event.get("transportKind")=="local_tls":history[i]["transportKind"]="local_tls"
        else:
            prior=history.get(i,{})
            _require(prior.get("status")=="started" and event["lastStart"]==prior["startEpoch"],
                     "MEA_LATE_RECORD_OWNER")
            if typ=="ManifestPhaseLateRecordLookupAbandoned":
                prior.update(status="abandoned",observedEpoch=now)
            else:
                raw=decode(event["responseBase64"])
                _require(len(raw)<=RECORD_BODY_LIMIT+3 and type(event["complete"]) is bool,
                         "MEA_RECORD_LOOKUP_BOUND")
                _require(event.get("transportKind")==prior.get("transportKind"),"MEA_RECORD_TRANSPORT_KIND")
                prior.update(status="unknown",observedEpoch=now,digest=digest(raw),complete=event["complete"])
                apply_tls_receipt(event,prior)
                r=None
                if event["complete"] and len(raw)>=3 and raw[:3].isdigit():
                    try:r=parse_record(int(raw[:3]),raw[3:],w["generationId"],policy_v2=True)
                    except ManifestDenied:pass
                if r is not None:
                    prior.update(status="parsed",record=asdict(r))
                    if terminal:
                        candidate=s["wireCandidates"][i]
                        exact_usage=candidate["tokens"] is not None and candidate["cost_units"] is not None
                        try:
                            comparison=successful_record(int(raw[:3]),raw[3:],w["generationId"],
                                stream_usage=(s["wires"][i].get("usage") or {}) if exact_usage else {},
                                stream_cost=candidate["cost_units"] if exact_usage else None)
                        except ManifestDenied:
                            prior["status"]="invalid_record";r=None
                        else:
                            prior["comparisons"]=comparison["comparisons"]
                            if "mismatch" in comparison["comparisons"].values():w["recordConflict"]=True
                r=bound_record(s,i,w,prior,r)
                if wires[i].get("generationConflict"):prior["status"]="duplicate_generation_id"
                if r is not None:
                    if r.cost_units is not None:
                        c=m.calls[m.attempts[i]]
                        # An offline witness can raise exposure, not release the
                        # hold. Scientific state and first ending receipt stay fixed.
                        cost=max(c.max_cost_units,a.reported_cost_units or 0,r.cost_units)
                        exact=fixture_cost(s,i,w,r)
                        if exact is not None:cost=exact
                        records[i]=Attempt(a.state,a.reserved_at_epoch,a.settled_at_epoch,
                            a.evidence_hash,a.reported_tokens,cost)
                        if cost>c.max_cost_units:s.update(paused=True,pauseReason=s["pauseReason"] or "record_overrun")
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
    elif typ=="ManifestPhaseValidationObserved":
        i=event["attemptId"]; candidate=s.get("wireCandidates",{}).get(i)
        prior=s.get("validations",{}).get(i,{})
        _require(m.phase=="P1a" and i in records and records[i].state=="started"
                 and candidate is not None and candidate["ending"]=="wire_complete"
                 and prior.get("status") in {None,"tokenizer_fault"},"MEA_VALIDATION_STATE")
        visible=candidate["visible"]
        _require(type(visible) is str and digest(visible.encode())==candidate["visible_digest"]==event["visibleDigest"]
                 and event["validatorDigest"]==m.validator_hash
                 and event["tokenizerDigest"]==m.tokenizer_hash,"MEA_VALIDATION_BINDING")
        status=event["status"]; count=event["artifactTokens"]; fingerprint=event["artifactDigest"]
        try: artifact=canonical_artifact(visible)
        except ManifestDenied: artifact=None
        evidence={k:event[k] for k in ("visibleDigest","validatorDigest","tokenizerDigest","status","artifactDigest","artifactTokens")}
        evidence.update(epoch=now,tries=prior.get("tries",0)+1)
        if status=="tokenizer_fault":
            _require(artifact is not None and count is None and fingerprint is None,"MEA_VALIDATION_FAULT")
        elif status=="invalid":
            _require(fingerprint is None and ((artifact is None and count is None)
                     or (artifact is not None and type(count) is int and count>ARTIFACT_TOKEN_CEILING)),
                     "MEA_VALIDATION_INVALID")
            # Score and accounting are separate: never release provider hold
            # on a validator result. No reissue on a confirmed invalid reply.
            records[i]=Attempt("failed",records[i].reserved_at_epoch,now,digest(canonical_json(evidence).encode()),None,None)
        elif status=="valid":
            _require(artifact is not None and fingerprint==digest(artifact.encode()),"MEA_VALIDATION_ARTIFACT")
            receipt=artifact_receipt(m,attempt_id=i,visible=visible,artifact=artifact,counted_tokens=count)
            evidence["receipt"]=asdict(receipt)
            # Still started: a work artifact needs an authenticated report.
            # Finalizer settlement also remains a distinct authoritative act.
        else:_require(False,"MEA_VALIDATION_STATUS")
        s.setdefault("validations",{})[i]=evidence
    elif typ=="ManifestPhaseArtifactSettled":
        i=event["attemptId"]; v=s.get("validations",{}).get(i,{})
        _require(m.phase=="P1a" and i in records and records[i].state=="started"
                 and v.get("status")=="valid" and event["artifactDigest"]==v["artifactDigest"],
                 "MEA_SETTLE_STATE")
        c=m.calls[m.attempts[i]];visible=s["wireCandidates"][i]["visible"]
        artifact=canonical_artifact(visible)
        receipt=artifact_receipt(m,attempt_id=i,visible=visible,artifact=artifact,counted_tokens=v["artifactTokens"])
        _require(receipt==ArtifactReceipt(**v["receipt"]),"MEA_SETTLE_RECEIPT")
        evidence={"artifactReceipt":asdict(receipt),"epoch":now}
        fault=event["fault"]
        if c.call_role=="work":
            covered=event["covered"]
            _require(type(covered) is list,"MEA_CHECK_SLOTS")
            covered=tuple(covered)
            verify_task(m,c.row_id,text=event["taskText"],covered=covered)
            if fault is not None:
                _require(fault in CHECK_FAULTS and event["report"] is None,"MEA_CHECK_FAULT")
                s.setdefault("checks",{})[i]={"fault":fault,"epoch":now,
                    "tries":s.get("checks",{}).get(i,{}).get("tries",0)+1}
                if fault in CHECK_STOP:s.update(paused=True,pauseReason=s["pauseReason"] or "checker_fault")
            else:
                checked=check_receipt(m,receipt=receipt,visible=visible,artifact=artifact,
                    task_text=event["taskText"],covered=covered,report=event["report"])
                evidence["checkReceipt"]=asdict(checked)
                s.setdefault("checks",{})[i]={"fault":None,"report":event["report"],"receipt":asdict(checked),"epoch":now}
        else:
            _require(all(event[k] is None for k in ("taskText","covered","report","fault")),"MEA_CHECK_FINALIZER")
        if fault is None:
            s.setdefault("settlements",{})[i]=evidence
            # User-provided answer keys remain outside CAPT. Scientific
            # success here means valid artifact eligibility, not correctness.
            # Provider accounting is still a separate hold/reconciliation.
            records[i]=Attempt("succeeded",records[i].reserved_at_epoch,now,digest(canonical_json(evidence).encode()),None,None)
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
        logical_policy=event.get("logicalPolicy",1)
        if logical_policy==3:
            # Only an actual last tokenizer fault permits this conversion.
            # A merely pending/unvalidated answer cannot be discarded.
            for i,a in records.items():
                observation=s.get("validations",{}).get(i,{})
                if a.state!="started" or observation.get("status")!="tokenizer_fault": continue
                proof=digest(canonical_json({"kind":"operator-tokenizer-fault-close-v3",
                    "grantId":s["grantId"],"attemptId":i,"observation":observation,"epoch":now}).encode())
                records[i]=Attempt("indeterminate",a.reserved_at_epoch,now,proof,None,None)
                row=m.calls[m.attempts[i]].row_id
                s.setdefault("stoppedRows",{}).setdefault(row,{"reason":"indeterminate","epoch":now})
            # Reserved-only siblings remain explicitly open until their own
            # release or recovery; closure may not silently erase them.
        s["closed"]=closure(m,records,s,now,logical_policy=logical_policy)
    elif typ=="ManifestPhasePaused":
        _require(not s["paused"],"MEA_PHASE_PAUSED")
        s.update(paused=True,pauseReason="operator_pause")
    elif typ=="ManifestPhaseRecovered":
        # No external observation is accepted. Evidence is mechanically
        # derived from the prior durable attempt state, not caller testimony.
        policy=event.get("recoveryPolicy",1)
        _require(type(policy) is int and policy in {1,2,3,4,5,6,7},"MEA_PHASE_RECOVERY_POLICY")
        # Policy 2 preserves a durably closed complete wire for the local
        # validator/checker. It is NOT success and does not release liability.
        # Policy 1 remains available only for historical replay.
        pending={i for i,a in records.items() if policy in {2,3,4,5,6,7} and a.state=="started"
                 and s.get("wireCandidates",{}).get(i,{}).get("ending")=="wire_complete"}
        _require(not s["paused"] or any(a.state in OPEN and i not in pending
                     for i,a in records.items()) or any(i in conflicts and a.state=="started" for i,a in records.items()) or (policy in {5,6,7} and any(w["inFlight"] for w in s.get("recordWaits",{}).values())),"MEA_PHASE_RECOVERED")
        if policy in {5,6,7}:
            for i,w in s.get("recordWaits",{}).items():
                if records[i].state!="started" or w["ending"] is not None:continue
                if now>=w["cutoffEpoch"]:
                    resolve_record(s,records,i,now,"indeterminate",digest(canonical_json(w).encode()))
                else:
                    if w["inFlight"]:
                        w["observations"].append({"epoch":now,"status":"abandoned"})
                        w["inFlight"]=False
                    pending.add(i)
        if policy in {3,4,5,6,7}:
            # Reconstruct a missing close from already durable wire only. A
            # complete answer remains pending, even if the transport died.
            for i,a in records.items():
                if a.state!="started" or i not in wires or i in s.get("wireCandidates",{}): continue
                candidate=wire.conclude(wires[i],m,m.calls[m.attempts[i]],fault="worker_lost")
                http_head=s.get("httpHeads",{}).get(i,{}).get("head")
                kept=(policy==7 and http_head is not None and http_head["status"]==200
                      and candidate.ending=="wire_complete"
                      and (http_head["generation_id"] is None or candidate.generation_id is None
                           or http_head["generation_id"]==candidate.generation_id))
                if kept:
                    # C7: the saved bytes hold finish and full usage. The lost
                    # close is recorded; the answer is judged as usual.
                    s.setdefault("httpClosures",{})[i]={"complete":False,"errorBase64":None,"recovered":True}
                elif policy in {6,7} and i in s.get("httpRequests",{}):
                    # SSE terminal/usage cannot prove HTTP framing completed.
                    # On missing durable HTTP closure, never reconstruct a
                    # scientific artifact or a zero-reissuable disposition.
                    head=s.get("httpHeads",{}).get(i,{}).get("head")
                    refusal={401:"key_refusal",402:"balance_refusal"}.get(head["status"]) if head else None
                    candidate=wire.WireCandidate("indeterminate",refusal or "http_close_not_durable",None,None,
                        candidate.generation_id or (head["generation_id"] if head else None),
                        candidate.evidence_digest,None,None,candidate.stop_phase or refusal is not None)
                    s.setdefault("httpClosures",{})[i]={"complete":False,"errorBase64":None,"recovered":True}
                    if candidate.stop_phase:s.update(paused=True,pauseReason=s["pauseReason"] or candidate.reason)
                s.setdefault("wireCandidates",{})[i]=asdict(candidate)
                if candidate.ending=="wire_complete" or (policy in {5,6,7} and record_wait(s,i,candidate,now)):
                    if i in s.get("recordWaits",{}) and now>=s["recordWaits"][i]["cutoffEpoch"]:
                        resolve_record(s,records,i,now,"indeterminate",digest(canonical_json(s["recordWaits"][i]).encode()))
                    else:pending.add(i)
                else:
                    proof=candidate.evidence_digest or digest(("offline-recovery-wire-v3:"+s["grantId"]+":"+i+":"+str(now)).encode())
                    records[i]=Attempt(candidate.ending,a.reserved_at_epoch,now,proof,
                                       candidate.tokens if policy==3 else None,
                                       candidate.cost_units if policy==3 else None)
        for i,a in records.items():
            if a.state not in OPEN or i in pending: continue
            proof=digest(("offline-recovery-v1:"+s["grantId"]+":"+i+":"+a.state+":"+str(now)).encode())
            zero=a.state=="reserved"
            records[i]=Attempt("never_dispatched_proven" if zero else "indeterminate",
                               a.reserved_at_epoch,now,proof,0 if zero else None,0 if zero else None)
        s.update(paused=True,pauseReason=s["pauseReason"] or "startup_recovery")
    if typ in {"ManifestPhaseValidationObserved","ManifestPhaseArtifactSettled","ManifestPhaseRecovered"}:
        affected=conflicts if typ=="ManifestPhaseRecovered" else [event["attemptId"]]
        for i in affected:
            if not wires.get(i,{}).get("generationConflict") or current["attempts"][i]["state"]!="started":continue
            a=records[i]
            proof=digest(canonical_json({"kind":"duplicate-generation-v1","attemptId":i,"epoch":now}).encode())
            records[i]=Attempt("indeterminate",a.reserved_at_epoch,now,proof,None,None)
            s.get("settlements",{}).pop(i,None)
            w=s.get("recordWaits",{}).get(i)
            if w is not None and w["ending"] is None:
                w.update(ending="indeterminate",inFlight=False,settledEpoch=now)
    s.update(attempts={i:asdict(a) for i,a in records.items()},lastEpoch=now,
             liability=asdict(liability(m,records,s.get("wires",{}))))
    return s
