"""Review of f8b2a08b against C7. Each test states what the spec asks for; a failure is a difference.
Run from a checkout:  python -m pytest -q -p no:cacheprovider test_p1a_endings_review.py  (copy it into tests/capt_runtime first)"""
import pytest
from capt_runtime import manifest_phase_wire as w
from capt_runtime.aggregates import manifest_phase as A
from capt_runtime.aggregates.manifest_phase import reduce_event
from test_manifest_execution_contract import load
from test_manifest_phase_wire import chunks, fold

PARTIAL = dict(finish=None, usage=False, done=False)


@pytest.mark.parametrize("fault", ["connection_lost", "worker_lost"])
@pytest.mark.parametrize("kw", [PARTIAL, dict(usage=False, done=False), dict(finish=None, done=False)],
                         ids=["text only", "finish only", "usage only"])
def test_lost_connection_after_output_is_indeterminate(fault, kw):
    """C7: a stream that stops with no end reported by the provider is a lost connection; it is indeterminate."""
    m = load(); c = m.calls["c1"]
    assert w.conclude(fold(m, chunks(m, **kw)), m, c, fault=fault).ending == "indeterminate"


@pytest.mark.parametrize("text", [True, False], ids=["after output", "before any output"])
def test_open_at_the_deadline_is_failed(text):
    """C7: if the connection is still open at the deadline, the call has failed."""
    m = load(); c = m.calls["c1"]
    state = fold(m, chunks(m, **PARTIAL)) if text else w.initial(c)
    assert w.conclude(state, m, c, fault="deadline").ending == "failed"


def pending(m, monkeypatch, *, closed):
    monkeypatch.setattr(A, "project", lambda s: m)
    state = fold(m, chunks(m))
    s = dict(grantId="g", attempts={}, paused=False, pauseReason=None, lastEpoch=1, wires={"c1": state})
    s["attempts"]["c1"] = A.asdict(A.Attempt("started", 1))
    if closed:
        s["wireCandidates"] = {"c1": A.asdict(w.conclude(state, m, m.calls["c1"]))}
    s["liability"] = A.asdict(A.liability(m, A.attempts(s), s["wires"]))
    return reduce_event(s, dict(eventType="ManifestPhaseRecovered", grantId="g", nowEpoch=2, recoveryPolicy=3))


def test_complete_answer_saved_before_its_close_event_is_not_lost(monkeypatch):
    """C7: a complete response is judged as usual. All its bytes are durable; only the close event is missing."""
    m = load()
    assert w.conclude(fold(m, chunks(m)), m, m.calls["c1"], fault="worker_lost").ending == "wire_complete"
    assert pending(m, monkeypatch, closed=False)["attempts"]["c1"]["state"] == "started"


def test_kirk_cannot_close_before_a_durable_failed_validation_attempt(monkeypatch):
    """C7 review addendum: until a real failed validation is durable, deny closure.

    The original positive closure test remains outstanding until the actual
    validator failure event exists; a synthetic failure claim is insufficient.
    """
    s = pending(load(), monkeypatch, closed=True)
    with pytest.raises(A.ManifestDenied,match="OPEN_LIABILITY"):
        reduce_event(s, dict(eventType="ManifestPhaseClosed", grantId="g", nowEpoch=3, logicalPolicy=2))


def test_closed_complete_answer_is_kept(monkeypatch):
    s = pending(load(), monkeypatch, closed=True)
    assert s["attempts"]["c1"]["state"] == "started" and s["paused"]


def test_cached_manifest_cannot_be_changed():
    m = load(); assert load() is m
    for change in (lambda: m.calls.update({}), lambda: m.rows.__setitem__("x", 1), lambda: setattr(m, "phase", "P2"),
                   lambda: m.attempts.pop("c1"), lambda: setattr(m.calls["c1"], "step", 9)):
        with pytest.raises((AttributeError, TypeError)):
            change()
    assert type(m.calls["c1"].parents) is tuple and type(m.calls["c1"].reissues) is tuple


def test_tokenizer_fault_closure_and_recovery_keep_full_hold(monkeypatch):
    from capt_runtime.manifest_execution_contract import digest, ManifestDenied
    import json
    from test_manifest_execution_contract import candidate
    obj=candidate();obj["phase"]="P1a";m=load(obj)
    monkeypatch.setattr(A,"project",lambda s:m)
    visible=json.dumps({"answers":{f"S{i}":None for i in range(1,9)},"notes":"synthetic"})
    wire=fold(m,chunks(m,content=visible))
    s=dict(grantId="g",attempts={"c1":A.asdict(A.Attempt("started",1))},paused=False,
           pauseReason=None,lastEpoch=1,wires={"c1":wire},
           wireCandidates={"c1":A.asdict(w.conclude(wire,m,m.calls["c1"]))})
    s["liability"]=A.asdict(A.liability(m,A.attempts(s),s["wires"]))
    # Synthetic ledger replay witness: not evidence of actual tokenizer I/O.
    e=dict(eventType="ManifestPhaseValidationObserved",grantId="g",attemptId="c1",nowEpoch=2,
           visibleDigest=digest(visible.encode()),validatorDigest=m.validator_hash,
           tokenizerDigest=m.tokenizer_hash,status="tokenizer_fault",artifactDigest=None,artifactTokens=None)
    with pytest.raises(ManifestDenied,match="BINDING"):
        reduce_event(s,e|{"tokenizerDigest":digest(b"wrong")})
    with pytest.raises(ManifestDenied,match="FAULT"):
        reduce_event(s,e|{"artifactTokens":1})
    s=reduce_event(s,e)
    assert s["attempts"]["c1"]["state"]=="started" and s["validations"]["c1"]["tries"]==1
    with pytest.raises(ManifestDenied,match="VALIDATION_PENDING"):
        A.require_dispatch_row(s,m,A.attempts(s),"c2",2)
    s=reduce_event(s,e|{"nowEpoch":3})
    assert s["validations"]["c1"]["tries"]==2
    s=reduce_event(s,dict(eventType="ManifestPhaseRecovered",grantId="g",nowEpoch=4,recoveryPolicy=3))
    assert s["attempts"]["c1"]["state"]=="started"
    old=s["liability"]
    s=reduce_event(s,dict(eventType="ManifestPhaseClosed",grantId="g",nowEpoch=5,logicalPolicy=3))
    assert s["closed"]["logicalDispositions"]["c1"]=="indeterminate"
    assert s["closed"]["ending"]=="halted" and s["liability"]==old


def test_validated_work_requires_exact_checker_and_finalizer_does_not(monkeypatch):
    from capt_runtime.manifest_execution_contract import digest, ManifestDenied
    from capt_runtime.manifest_phase_settlement import canonical_artifact
    from test_manifest_phase_sources import fixture
    from test_manifest_phase_settlement import VISIBLE, REPORT
    import json
    obj,_,_,_,_,task,slots=fixture()
    m=load(obj)
    monkeypatch.setattr(A,"project",lambda s:m)
    wire=fold(m,chunks(m,content=VISIBLE))
    s=dict(grantId="g",attempts={"c1":A.asdict(A.Attempt("started",1))},paused=False,
           pauseReason=None,lastEpoch=1,wires={"c1":wire},
           wireCandidates={"c1":A.asdict(w.conclude(wire,m,m.calls["c1"]))})
    s["liability"]=A.asdict(A.liability(m,A.attempts(s),s["wires"]))
    fingerprint=digest(canonical_artifact(VISIBLE).encode())
    e=dict(eventType="ManifestPhaseValidationObserved",grantId="g",attemptId="c1",nowEpoch=2,
           visibleDigest=digest(VISIBLE.encode()),validatorDigest=m.validator_hash,
           tokenizerDigest=m.tokenizer_hash,status="valid",artifactDigest=fingerprint,artifactTokens=2)
    # Replay fixtures exercise predicates, not actual tokenizer or peer I/O.
    s=reduce_event(s,e)
    assert s["attempts"]["c1"]["state"]=="started"
    close=dict(eventType="ManifestPhaseArtifactSettled",grantId="g",attemptId="c1",nowEpoch=3,
               artifactDigest=fingerprint,taskText=task,covered=list(slots),report=REPORT,fault=None)
    with pytest.raises(ManifestDenied,match="TASK_HASH"):
        reduce_event(s,close|{"taskText":task+" changed"})
    with pytest.raises(ManifestDenied):
        reduce_event(s,close|{"report":REPORT.replace("S3 blank","S3 fail")})
    with pytest.raises(ManifestDenied):
        reduce_event(s,close|{"report":None,"fault":None})
    waiting=reduce_event(s,close|{"report":None,"fault":"unreachable"})
    assert waiting["attempts"]["c1"]["state"]=="started" and waiting["liability"]==s["liability"]
    with pytest.raises(ManifestDenied,match="CHECK_PENDING"):
        A.require_dispatch_row(waiting,m,A.attempts(waiting),"c2",3)
    paused=reduce_event(s,close|{"report":None,"fault":"wrong_service"})
    assert paused["paused"] and paused["attempts"]["c1"]["state"]=="started"
    done=reduce_event(waiting,close|{"nowEpoch":4})
    assert done["attempts"]["c1"]["state"]=="succeeded" and done["liability"]==s["liability"]
    with pytest.raises(ManifestDenied,match="SETTLE_STATE"):
        reduce_event(done,close|{"nowEpoch":5})
    # Same valid artifact, separate finalizer role. No checker is permitted.
    # The manifest contract requires a finalizer at the last wave; use c2.
    obj,_,_,_,_,task,slots=fixture()
    obj["calls"][1].update(call_role="finalizer",role_id="finalizer",chain_index=0,step=1,artifact_order=["C1"])
    m=load(obj);monkeypatch.setattr(A,"project",lambda s:m)
    wire=w.ingest(w.initial(m.calls["c2"]),chunks(m,content=VISIBLE),1)
    t=dict(grantId="g",attempts={"c2":A.asdict(A.Attempt("started",1))},paused=False,
           pauseReason=None,lastEpoch=1,wires={"c2":wire},
           wireCandidates={"c2":A.asdict(w.conclude(wire,m,m.calls["c2"]))})
    t["liability"]=A.asdict(A.liability(m,A.attempts(t),t["wires"]))
    t=reduce_event(t,e|{"attemptId":"c2"})
    with pytest.raises(ManifestDenied,match="CHECK_FINALIZER"):
        reduce_event(t,close|{"attemptId":"c2"})
    settled=reduce_event(t,close|{"attemptId":"c2","taskText":None,"covered":None,"report":None})
    assert settled["attempts"]["c2"]["state"]=="succeeded" and settled["liability"]==t["liability"]


def test_invalid_artifact_is_failure_not_zero_cost_or_retry(monkeypatch):
    from capt_runtime.manifest_execution_contract import digest, ManifestDenied
    from test_manifest_phase_sources import fixture
    m=load(fixture()[0])
    monkeypatch.setattr(A,"project",lambda s:m)
    wire=fold(m,chunks(m,content="not JSON"))
    s=dict(grantId="g",attempts={"c1":A.asdict(A.Attempt("started",1))},paused=False,
           pauseReason=None,lastEpoch=1,wires={"c1":wire},
           wireCandidates={"c1":A.asdict(w.conclude(wire,m,m.calls["c1"]))})
    s["liability"]=A.asdict(A.liability(m,A.attempts(s),s["wires"]))
    e=dict(eventType="ManifestPhaseValidationObserved",grantId="g",attemptId="c1",nowEpoch=2,
           visibleDigest=digest(b"not JSON"),validatorDigest=m.validator_hash,
           tokenizerDigest=m.tokenizer_hash,status="invalid",artifactDigest=None,artifactTokens=None)
    with pytest.raises(ManifestDenied,match="VALIDATION_FAULT"):
        reduce_event(s,e|{"status":"tokenizer_fault"})
    t=reduce_event(s,e)
    assert t["attempts"]["c1"]["state"]=="failed" and t["liability"]==s["liability"]
    with pytest.raises(ManifestDenied,match="VALIDATION_STATE"):
        reduce_event(t,e|{"nowEpoch":3})


def test_recovery_policy4_retains_full_cutoff_liability(monkeypatch):
    m=load()
    monkeypatch.setattr(A,"project",lambda s:m)
    wire=fold(m,chunks(m,finish="length"))
    s=dict(grantId="g",attempts={"c1":A.asdict(A.Attempt("started",1))},paused=False,
           pauseReason=None,lastEpoch=1,wires={"c1":wire})
    s["liability"]=A.asdict(A.liability(m,A.attempts(s),s["wires"]))
    e=dict(eventType="ManifestPhaseRecovered",grantId="g",nowEpoch=2,recoveryPolicy=4)
    new=reduce_event(s,e);old=reduce_event(s,e|{"recoveryPolicy":3})
    assert new["attempts"]["c1"]["state"]==old["attempts"]["c1"]["state"]=="failed"
    assert new["liability"]==s["liability"]=={"tokens":10,"cost_units":100}
    assert old["liability"]=={"tokens":4,"cost_units":10}
