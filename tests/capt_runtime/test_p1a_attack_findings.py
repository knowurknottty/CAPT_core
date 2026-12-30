"""Hermes's R61 attack findings F1 to F3, on the P1a path."""
from contextlib import closing
import pytest
from capt_runtime.store import EventStore
from capt_runtime.aggregates.manifest_phase import project, stream_id
from capt_runtime.manifest_execution_admission import Attempt, evaluate_admission
from capt_runtime.manifest_execution_contract import Liability, ManifestDenied
from test_manifest_execution_contract import H, load
from test_manifest_phase_runner import setup, advance
from test_manifest_phase_runtime import ACTOR, attach, issue, provision
from test_manifest_phase_wire import chunks
from test_manifest_probe_stream import Peer

NOW = 100000


@pytest.mark.parametrize("finish", ["length", "content_filter"])
def test_f1_cut_off_answer_with_zero_report_keeps_the_hold(finish):
    with closing(EventStore(":memory:")) as store:
        _, _, r, sid = setup(store); m = project(store.require_state(sid)); advance(r)
        raw = chunks(m, finish=finish)
        for old, new in ((b'"prompt_tokens": 2', b'"prompt_tokens": 0'), (b'"completion_tokens": 2', b'"completion_tokens": 0'),
                         (b'"total_tokens": 4', b'"total_tokens": 0'), (b'"cost": 1e-09', b'"cost": 0'),
                         (b'"reasoning_tokens": 1', b'"reasoning_tokens": 0')):
            for was, now in ((old, new), (old.replace(b": ", b":"), new.replace(b": ", b":"))):
                raw = raw.replace(was, now)
        assert b"1e-09" not in raw
        advance(r, raw); s = store.require_state(sid)
        assert s["attempts"]["c1"]["state"] == "failed"
        assert s["liability"] == {"tokens": 10, "cost_units": 100}


def admit_c3(first, liability):
    return evaluate_admission(load(), attempt_id="c3", now_epoch=NOW, revoked=False, attempts={"c1": first},
                              omitted=frozenset(), stopped_rows=frozenset(), liability=liability)


@pytest.mark.parametrize("first,understated", [
    (Attempt("succeeded", NOW-3, NOW-2, H, None, None), Liability(0, 0)),
    (Attempt("failed", NOW-3, NOW-2, H, None, 5), Liability(0, 5)),
    (Attempt("failed", NOW-3, NOW-2, H, 5, None), Liability(5, 0)),
    (Attempt("indeterminate", NOW-3, NOW-2, H, 1, 1), Liability(1, 1)),
])
def test_f2_unknown_or_partial_usage_is_never_admitted_as_spent(first, understated):
    with pytest.raises(ManifestDenied, match="MEA_LIABILITY_UNDERSTATED"):
        admit_c3(first, understated)


def test_f2_full_hold_is_admitted():
    assert admit_c3(Attempt("indeterminate", NOW-3, NOW-2, H, 1, 1), Liability(10, 100)).projected_liability == Liability(20, 200)


def test_f3_second_start_of_the_same_call_sends_nothing():
    with closing(EventStore(":memory:")) as store:
        svc, _, i, g, o = provision(store); issue(svc, i, g, o); rt = attach(svc, g, o); gid = g["grantId"]; sid = stream_id(gid)
        rt.reserve(gid, "c1", actor=ACTOR, command_id="r"); m = project(store.require_state(sid))
        for n in (1, 2):
            p = Peer([chunks(m)])
            try:
                if n == 1: rt.execute_offline_fixture(gid, "c1", transport=p.transport, actor=ACTOR, command_id="one"); assert len(p.received) == 1; continue
                head = store.head_sequence()
                with pytest.raises(ManifestDenied, match="MEA_PHASE_NOT_RESERVED"):
                    rt.execute_offline_fixture(gid, "c1", transport=p.transport, actor=ACTOR, command_id="two")
                assert store.head_sequence() == head and not p.received
            finally: p.close()
