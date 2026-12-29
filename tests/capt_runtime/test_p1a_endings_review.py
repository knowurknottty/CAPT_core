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
