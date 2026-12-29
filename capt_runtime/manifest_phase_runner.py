"""P1a offline execution driver: deterministic, bounded, ledger-directed steps.

The planner does not grant authority. Each step is reselected against the
authoritative aggregate and passed through the existing RuntimeService
guards. It never creates grants, impersonates governance, starts a peer,
opens a network socket, retries an unresolved provider call, or loads a task
bank. A transport is handed in only for the exact selected wire/record step.
"""
from dataclasses import dataclass

from .aggregates.manifest_phase import (
    attempts, chain, closure, finalizer_not_required, liability, project,
    require_dispatch_row, require_no_validation_fault, row_stop_reason, stream_id, terminal_cost_context,
)
from .manifest_execution_admission import OPEN, REISSUABLE, evaluate_admission
from .manifest_execution_contract import ManifestDenied, _integer, _require
from .manifest_native_record_wait import CADENCE_SECONDS
from .manifest_phase_runtime import ManifestPhaseRuntime
from .manifest_phase_sources import verify_task
from .offline_probe_pipe import OfflinePipe
from .offline_probe_http import OfflineGenerationLookup,OfflineHTTPRequest

GOVERNANCE_STEPS=frozenset({"stop_row","omit_finalizer","close","recover","pause","abandon_cost"})
TRANSPORT_STEPS=frozenset({"dispatch","lookup_record","reconcile_cost","reconcile_expired"})


@dataclass(frozen=True,slots=True)
class Step:
    grant_id: str
    version: int
    action: str
    target: str|None=None
    wake_epoch: int|None=None
    reason: str|None=None


def choose(s,version,now,*,wire_only=False,owner_active=False,dispatch_ready=True):
    """Pure selection from a durable projection. No effect or permission."""
    _integer(now,1);m=project(s);records=attempts(s)
    _require(m.phase=="P1a" and now>=s["lastEpoch"],"MEA_RUNNER_SCOPE")
    def step(action,target=None,wake=None,reason=None):
        return Step(s["grantId"],version,action,target,wake,reason)
    if "closed" in s:return step("done",reason=s["closed"]["ending"])
    if owner_active:return step("wait",reason="host_owner_active")
    rows=sorted(m.rows.values(),key=lambda r:(r.task_sequence,r.row_sequence,r.row_id))
    calls=sorted(m.calls.values(),key=lambda c:(m.rows[c.row_id].task_sequence,
                m.rows[c.row_id].row_sequence,c.wave,c.call_sequence,c.invocation_id))
    aid_order=[i for c in calls for i in (c.invocation_id,*c.reissues)]
    if not dispatch_ready and not s["paused"]:
        return step("recover",reason="runtime_restart")
    if now>=m.expires_at_epoch and not s["paused"]:
        return step("pause",reason="grant_expired")
    # Complete durable observations before considering new reservations.
    wakes=[]
    blockers=[]
    for i in aid_order:
        if i not in records or records[i].state!="started":continue
        wait=s.get("recordWaits",{}).get(i)
        if wait is not None and wait["ending"] is None:
            if wait["inFlight"]:return step("recover",reason="abandoned_record_lookup")
            if now>=wait["cutoffEpoch"]:return step("expire_record",i)
            eligible=now if wait["lastStart"] is None else wait["lastStart"]+CADENCE_SECONDS
            if now>=eligible:return step("lookup_record",i)
            wakes.append(min(eligible,wait["cutoffEpoch"]))
            continue
        candidate=s.get("wireCandidates",{}).get(i)
        if candidate is None:return step("recover",reason="unclosed_started_attempt")
        if candidate["ending"]!="wire_complete":
            return step("blocked",i,reason="unsettled_wire")
        v=s.get("validations",{}).get(i,{})
        if v.get("status")=="tokenizer_fault":
            blockers.append("tokenizer_fault:"+i);continue
        if i not in s.get("artifactShapes",{}):return step("shape",i)
        if not v:return step("validate",i)
        if v["status"]=="valid":
            if s.get("checks",{}).get(i,{}).get("fault") is not None:
                blockers.append("checker_fault:"+i);continue
            return step("settle",i)
        return step("blocked",i,reason="unexpected_validation_state")
    for row in rows:
        if row.row_id not in s.get("stoppedRows",{}) and row_stop_reason(m,records,row.row_id,now):
            return step("stop_row",row.row_id)
    for i in aid_order:
        prior=s.get("lateRecordLookups",{}).get(i)
        if prior is not None:
            if prior["status"]=="started":return step("abandon_cost",i)
            continue
        if terminal_cost_context(s,i) is not None:return step("reconcile_cost",i)
        w=s.get("recordWaits",{}).get(i,{})
        if w.get("ending")=="indeterminate" and "originPeerDigest" in w and now>=w["cutoffEpoch"]:
            return step("reconcile_expired",i)
    if s["paused"] or not dispatch_ready:
        if any(a.state=="reserved" for a in records.values()):
            return step("recover",reason="paused_reservations")
        if blockers:return step("blocked",reason=",".join(blockers))
        if wakes:return step("wait",wake=min(wakes),reason="record_cadence")
        try:closure(m,records,s,now,logical_policy=3)
        except ManifestDenied as exc:return step("blocked",reason=str(exc))
        return step("close")
    for c in calls:
        if c.row_id in s.get("stoppedRows",{}):continue
        if not chain(c,records) and c.invocation_id not in s.get("omitted",{}) and finalizer_not_required(m,records,c):
            return step("omit_finalizer",c.invocation_id)
    for i in aid_order:
        if i not in records or records[i].state!="reserved":continue
        try:require_dispatch_row(s,m,records,i,now)
        except ManifestDenied as exc:
            blockers.append(str(exc));continue
        if not wire_only and i not in s.get("preparedRequests",{}):return step("prepare",i)
        return step("dispatch",i)
    for c in calls:
        if c.invocation_id in s.get("omitted",{}) or c.row_id in s.get("stoppedRows",{}):continue
        h=chain(c,records);ids=(c.invocation_id,*c.reissues)
        if len(h)>=len(ids) or (h and h[-1].state not in REISSUABLE):continue
        i=ids[len(h)]
        try:
            require_no_validation_fault(s,m,records,c.row_id)
            evaluate_admission(m,attempt_id=i,now_epoch=now,revoked=False,attempts=records,
                omitted=frozenset(s.get("omitted",{})),stopped_rows=frozenset(s.get("stoppedRows",{})),
                liability=liability(m,records,s.get("wires",{})))
        except ManifestDenied as exc:
            blockers.append(str(exc));continue
        return step("reserve",i)
    if wakes:return step("wait",wake=min(wakes),reason="record_cadence")
    if blockers:return step("blocked",reason=",".join(dict.fromkeys(blockers)))
    try:closure(m,records,s,now,logical_policy=3)
    except ManifestDenied as exc:return step("blocked",reason=str(exc))
    return step("close")


class ManifestPhaseRunner:
    def __init__(self,runtime,grant_id,*,wire_only=False):
        _require(type(runtime) is ManifestPhaseRuntime and type(wire_only) is bool,"MEA_RUNNER_HOST")
        self.runtime=runtime;self.grant_id=grant_id;self.wire_only=wire_only
        self.sid=stream_id(grant_id)

    def plan(self):
        rt=self.runtime
        with rt.store.authority_section():
            s=rt.store.require_state(self.sid)
            _require(not rt._storage_fenced,"MEA_PHASE_STORAGE_FENCED")
            owners=any(k[0]==self.grant_id for k in (*rt._owners,*rt._validation_observations))
            return choose(s,rt.store.aggregate_version(self.sid),rt.clock(),wire_only=self.wire_only,
                          owner_active=owners,dispatch_ready=self.grant_id in rt._attached)

    def advance(self,expected,*,actor,command_id,transport=None,task_text=None,covered=None):
        """One transition; stale/extra input is refused before a peer is used.

        Governance steps require the separate governance actor. Task inputs
        enter only the relevant committed task's preparation/check. A caller
        owns an unused peer if a plan is rejected or does not select transport.
        """
        rt=self.runtime;g=self.grant_id
        _require(type(expected) is Step and expected==self.plan(),"MEA_RUNNER_STALE_PLAN")
        action=expected.action;i=expected.target
        _require(action not in {"done","wait","blocked"},"MEA_RUNNER_NO_TRANSITION")
        role="governance_kernel" if action in GOVERNANCE_STEPS else "execution_plane"
        _require(type(actor) is tuple and len(actor)==2 and actor[0]==role,"MEA_RUNNER_ACTOR")
        _require((type(transport) in {OfflinePipe,OfflineGenerationLookup}) if action=="lookup_record" else
                 ((type(transport) in {OfflinePipe,OfflineHTTPRequest}) if action=="dispatch" else
                  (type(transport) is OfflineGenerationLookup if action in {"reconcile_cost","reconcile_expired"} else transport is None)),
                 "MEA_RUNNER_TRANSPORT")
        s=rt.store.require_state(self.sid);m=project(s)
        need_task=action=="prepare" or (action=="settle" and m.calls[m.attempts[i]].call_role=="work")
        if need_task:verify_task(m,m.calls[m.attempts[i]].row_id,text=task_text,covered=covered)
        else:_require(task_text is None and covered is None,"MEA_RUNNER_EXTRA_TASK")
        kw=dict(actor=actor,command_id=command_id)
        if action=="reserve":return rt.reserve(g,i,**kw)
        if action=="prepare":return rt.prepare_prompt(g,i,task_text=task_text,covered=covered,**kw)
        if action=="dispatch":
            fn=rt.execute_offline_fixture if self.wire_only else rt.execute_prepared_offline_fixture
            return fn(g,i,transport=transport,**kw)
        if action=="lookup_record":return rt.lookup_record_offline_fixture(g,i,transport=transport,**kw)
        if action in {"reconcile_cost","reconcile_expired"}:
            return rt.lookup_record_offline_fixture(g,i,transport=transport,late=True,terminal=action=="reconcile_cost",**kw)
        if action=="abandon_cost":return rt.abandon_late_record(g,i,**kw)
        if action=="expire_record":return rt.expire_record_wait(g,i,**kw)
        if action=="shape":return rt.inspect_artifact_shape(g,i,**kw)
        if action=="validate":return rt.validate_artifact(g,i,**kw)
        if action=="settle":return rt.settle_validated(g,i,task_text=task_text,covered=covered,**kw)
        if action=="stop_row":return rt.stop_row(g,i,**kw)
        if action=="omit_finalizer":return rt.omit_finalizer(g,i,**kw)
        if action=="recover":return rt.recover(g,**kw)
        if action=="pause":return rt.pause(g,**kw)
        if action=="close":return rt.close_phase(g,**kw)
        raise ManifestDenied("MEA_RUNNER_ACTION")
