"""More endings from C7 for Syn's P1a code, beside test_p1a_endings_review.py. Made-up text only.
Copy into tests/capt_runtime/ and run:  python -m pytest -q -p no:cacheprovider test_p1a_endings_more.py"""
import os, threading, time
import pytest
from capt_runtime import manifest_phase_wire as w
from capt_runtime.offline_probe_pipe import OfflinePipe
from test_manifest_execution_contract import load
from test_manifest_phase_wire import chunks

TEXT = dict(finish=None, usage=False, done=False)
ERROR = b'data: {"error":{"code":502,"message":"made up"}}\n\n'
DONE = b"data: [DONE]\n\n"


def through_the_pipe(raw):
    """As execute_offline_fixture does it: a peer sends raw and closes; the loop stops at a terminal event."""
    m = load(); c = m.calls["c1"]; a, b = os.pipe(); r, s = os.pipe(); pipe = OfflinePipe(b, r)

    def peer():
        while os.read(a, 65536): pass
        os.write(s, raw); os.close(s)
    t = threading.Thread(target=peer); t.start(); deadline = time.monotonic() + 5; pipe.send(b"{}", deadline)
    state, fault, n = w.initial(c), None, 0
    while fault is None:
        data, fault = pipe.read_batch(deadline)
        if data:
            n += 1; state = w.ingest(state, data, n)
            if state["terminal"] is not None: break
    pipe.close(); t.join(); os.close(a)
    return w.conclude(state, m, c, fault=fault), fault


def test_error_after_output_stays_failed_when_the_close_comes_in_the_same_batch():
    """C7: the error is the first event, and output had arrived, so the call failed. The later close changes nothing."""
    got, fault = through_the_pipe(chunks(load(), **TEXT) + ERROR)
    assert fault == "connection_lost" and got.ending == "failed"


def test_error_before_output_waits_for_the_record_even_at_the_deadline():
    """C7: a deadline that passes after the error changes nothing. Without a record it is indeterminate, not failed."""
    m = load(); c = m.calls["c1"]
    assert w.conclude(w.ingest(w.initial(c), ERROR, 1), m, c, fault="deadline").ending == "indeterminate"


@pytest.mark.parametrize("tail", [b"data: {broken\n\n", DONE], ids=["unreadable line", "[DONE] with no end reported"])
def test_stream_that_ends_without_a_reported_end_is_indeterminate(tail):
    """C7: no finish reason and no usage. The loop stops here, often with no fault at all."""
    m = load(); c = m.calls["c1"]; state = w.ingest(w.initial(c), chunks(m, **TEXT) + tail, 1)
    assert state["terminal"] is not None and w.conclude(state, m, c, fault=None).ending == "indeterminate"


@pytest.mark.parametrize("tail", [b"data: [DO", b"data: [DONE]\n"], ids=["half of [DONE]", "[DONE] without its blank line"])
def test_complete_answer_cut_inside_done_is_complete(tail):
    """C7: finish reason and full usage had arrived, so the response is complete without [DONE]."""
    got, _ = through_the_pipe(chunks(load(), done=False) + tail)
    assert got.ending == "wire_complete" and got.visible == "héllo"
