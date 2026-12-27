"""R12 focused offline regression witnesses; actual ledger and one-shot pipes."""
from contextlib import closing
from decimal import Decimal

import pytest

from capt_runtime import offline_probe_sse as wire
from capt_runtime.manifest_execution_contract import Liability, ManifestDenied
from capt_runtime.manifest_probe_ipc import ProbeCommandBoundary
from capt_runtime.manifest_probe_runtime import STREAM
from capt_runtime.offline_probe_pipe import OfflinePipe
from capt_runtime.replay import full_replay
from capt_runtime.store import EventStore
from test_manifest_probe_runtime import Harness, EXEC, GOV
from test_manifest_probe_stream import Peer, frame, scratch_key, run


@pytest.mark.parametrize("cost, expected, passes", [
    (5.7535200000000004e-05, 575352, True),
    (0.0000575353, 575353, False),
])
def test_j19_float_noise_vs_real_overrun(cost, expected, passes):
    with closing(EventStore(":memory:")) as store:
        h = Harness(store); h.reserve(1)
        identity = {"id": "j19", "model": h.plan.model, "provider": h.plan.endpoint}
        raw = frame({**identity, "choices": [{"delta": {"content": "x"}, "finish_reason": "stop"}]})
        raw += frame({"choices": [], "usage": {"prompt_tokens": 900, "completion_tokens": 37,
                      "total_tokens": 937, "cost": cost}}) + b"data: [DONE]\n\n"
        r = run(h, [raw])
        assert r["reportedCostUnits"] == expected and r["probePassed"] is passes
        assert h.phase()["paused"] is not passes
        assert full_replay(store).aggregates[STREAM] == h.state()


def test_j19_legacy_parser_is_not_reinterpreted():
    value = Decimal("0.000057535200000000004")
    assert wire._cost_units(value) == 575353
    assert wire._cost_units(value, normalize=True) == 575352
    assert wire._cost_units(Decimal("0.00005753520001"), normalize=True) == 575353
    with closing(EventStore(":memory:")) as store:
        h = Harness(store); h.reserve(1)
        h.runtime.start(h.key, "fixture-1", body=h.body(1), actor=EXEC,
                        command_id="legacy-start", stream_mode="offline_pipe_sse")
        assert "costNormalization" not in h.phase()["attempts"]["fixture-1"]["wire"]
        ident = {"id": "old", "model": h.plan.model, "provider": h.plan.endpoint}
        raw = frame({**ident, "choices": [{"delta": {"content": "x"}, "finish_reason": "stop"}]})
        raw += frame({"choices": [], "usage": {"prompt_tokens": 900, "completion_tokens": 37,
                      "total_tokens": 937, "cost": 5.7535200000000004e-05}}) + b"data: [DONE]\n\n"
        h.runtime._apply("offline_probe_wire_chunk", EXEC, "old-chunk", {
            "eventType": "OfflineProbeWireChunk", "grantId": h.key, "attemptId": "fixture-1",
            "nowEpoch": h.now, "sequence": 1, "dataBase64": wire.encode(raw)})
        h.runtime.recover_abandoned(h.key, "fixture-1", actor=GOV, command_id="old-recover")
        assert h.phase()["attempts"]["fixture-1"]["receipt"]["reason"] == "price_overrun"
        assert full_replay(store).aggregates[STREAM] == h.state()


def test_j14_prestart_storage_failure_no_send_and_all_dispositions(monkeypatch):
    with closing(EventStore(":memory:")) as store:
        h = Harness(store); h.probes()
        peers = []
        try:
            for n in range(4, 100):
                h.reserve(n); peers.append(Peer([]))
            original = h.runtime.start
            def fail(grant, attempt, **kw):
                if attempt == "fixture-50":  # 47th start
                    raise OSError("start failed")
                return original(grant, attempt, **kw)
            monkeypatch.setattr(h.runtime, "start", fail)
            entries = [(f"fixture-{n}", h.body(n), p.transport) for n,p in zip(range(4,100),peers)]
            with pytest.raises(OSError, match="start failed"):
                h.runtime.execute_burst_streams(h.key, requests=entries, actor=EXEC, command_id="r12-prestart")
            for peer in peers:
                peer.close()
                assert not peer.received
            phase = h.phase()
            assert phase["paused"] and len(phase["dispositions"]) == 99
            assert all(phase["attempts"][f"fixture-{n}"]["receipt"]["reason"] == "send_not_attempted"
                       for n in range(4,50))
            assert all(phase["attempts"][f"fixture-{n}"]["receipt"]["reason"] == "reserved_without_start"
                       for n in range(50,100))
            assert h.liability() == Liability(300,300)
            assert full_replay(store).aggregates[STREAM] == h.state()
        finally:
            for peer in peers: peer.close()


def test_j15_live_worker_vs_restart(monkeypatch):
    with closing(EventStore(":memory:")) as store:
        h = Harness(store); h.probes(); h.reserve(4); h.reserve(5)
        original = h.runtime.start
        def fenced_start(*args, **kw):
            result = original(*args, **kw)
            h.runtime._storage_fenced.set()
            return result
        monkeypatch.setattr(h.runtime, "start", fenced_start)
        peer = Peer([])
        try:
            r = h.runtime.execute_stream(h.key, "fixture-4", body=h.body(4),
                transport=peer.transport, actor=EXEC, command_id="same-process", local_timeout=1)
            assert r["reason"] == "send_not_attempted" and r["ending"] == "reissue_exhausted"
            assert r["reportedTokens"] == r["reportedCostUnits"] == 0
        finally:
            peer.close()
        assert not peer.received
        # Simulate a lost worker with a durable start, but no persisted bytes.
        another = h.svc.offline_probe_runtime(running_commit=h.runtime.running_commit, clock=lambda: h.now)
        another.start(h.key, "fixture-5", body=h.body(5), actor=EXEC,
                      command_id="abandoned-start", stream_mode="offline_pipe_sse_v2")
        restarted = h.svc.offline_probe_runtime(running_commit=h.runtime.running_commit, clock=lambda: h.now)
        with pytest.raises(ManifestDenied, match="WIRE_UNSENT_PROOF"):
            restarted._settle(h.key, "fixture-5", outcome="reissue_exhausted", tokens=0, cost=0,
                evidence=None, reason="send_not_attempted", actor=EXEC, command_id="forged-unsent")
        with pytest.raises(ManifestDenied, match="R0_IPC_RECOVERY_REQUIRED"):
            ProbeCommandBoundary(restarted, grant_id=h.key, actor_id=EXEC[1], compiled_plan=h.body_plan,
                                 transport_factory=lambda _: pytest.fail("no dispatch"))
        assert restarted.reconcile_startup(actor=GOV, command_id="startup") == ((h.key, "fixture-5"),)
        assert h.phase()["attempts"]["fixture-5"]["state"] == "indeterminate"
        assert h.phase()["pauseReason"] == "startup_recovery"
        call = h.plan.calls["fixture-5"]
        assert h.liability() == Liability(300 + call.token_limit, 300 + call.max_cost_units)
        assert full_replay(store).aggregates[STREAM] == h.state()


def test_m3_storage_error_is_primary_single_probe(monkeypatch):
    with closing(EventStore(":memory:")) as store:
        h = Harness(store); h.reserve(1)
        peer = Peer([frame({"choices": [{"delta": {"content": "x"}}]})])
        original_apply = h.runtime._apply
        original_close = OfflinePipe.close
        def broken_apply(action, *args):
            if action == "offline_probe_wire_chunk":
                raise OSError("storage primary")
            return original_apply(action, *args)
        def broken_close(self):
            original_close(self)
            raise RuntimeError("close secondary")
        monkeypatch.setattr(h.runtime, "_apply", broken_apply)
        monkeypatch.setattr(OfflinePipe, "close", broken_close)
        try:
            with pytest.raises(OSError, match="storage primary") as err:
                h.runtime.execute_stream(h.key, "fixture-1", body=h.body(1), transport=peer.transport,
                    actor=EXEC, command_id="m3")
            assert "RuntimeError" in err.value._r0_cleanup_errors
            assert h.phase()["paused"] and h.phase()["attempts"]["fixture-1"]["state"] == "started"
            assert h.liability() == Liability(3500,7686000)
        finally:
            monkeypatch.setattr(OfflinePipe, "close", original_close)
            peer.close()


def test_ipc_factory_failure_no_reservation():
    with closing(EventStore(":memory:")) as store:
        h = Harness(store)
        def bad(_): raise OSError("factory failure")
        b = ProbeCommandBoundary(h.runtime, grant_id=h.key, actor_id=EXEC[1], compiled_plan=h.body_plan,
                                 transport_factory=bad)
        before = store.head_sequence()
        with pytest.raises(OSError, match="factory failure"):
            b.dispatch({"op":"run_probe", "grantId":h.key, "callId":"fixture-1"})
        assert store.head_sequence() == before and h.liability() == Liability(0,0)


def test_j14_persistent_storage_failure_requires_startup_recovery(monkeypatch):
    with closing(EventStore(":memory:")) as store:
        h = Harness(store); h.probes()
        peers = []
        try:
            for n in range(4, 100):
                h.reserve(n)
                peers.append(Peer([frame({"choices": [{"delta": {"content": "x"}}]})]))
            original = h.runtime._apply
            def full(action, *args):
                if action in {"offline_probe_wire_chunk", "offline_probe_settle", "offline_probe_worker_stop"}:
                    raise OSError("storage unavailable")
                return original(action, *args)
            monkeypatch.setattr(h.runtime, "_apply", full)
            entries = [(f"fixture-{n}", h.body(n), p.transport) for n,p in zip(range(4,100),peers)]
            results = h.runtime.execute_burst_streams(h.key, requests=entries, actor=EXEC, command_id="persist-full")
            assert len(results) == 96 and all(r["status"] == "worker_fault" for r in results)
            assert not any(r["pauseRecorded"] for r in results)
            assert not h.phase()["paused"]
            assert all(h.phase()["attempts"][f"fixture-{n}"]["state"] == "started" for n in range(4,100))
            hold = h.liability()
            restarted = h.svc.offline_probe_runtime(running_commit=h.runtime.running_commit, clock=lambda: h.now)
            with pytest.raises(ManifestDenied, match="R0_IPC_RECOVERY_REQUIRED"):
                ProbeCommandBoundary(restarted, grant_id=h.key, actor_id=EXEC[1], compiled_plan=h.body_plan,
                                     transport_factory=lambda _: pytest.fail("no dispatch"))
            assert len(restarted.reconcile_startup(actor=GOV, command_id="recover-full")) == 96
            assert h.phase()["pauseReason"] == "startup_recovery"
            assert len(h.phase()["dispositions"]) == 99 and h.liability() == hold
            assert full_replay(store).aggregates[STREAM] == h.state()
        finally:
            for peer in peers: peer.close()
