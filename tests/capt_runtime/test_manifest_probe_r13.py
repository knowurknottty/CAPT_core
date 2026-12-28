"""R13: coordinator-owned launch fence and pre-send liability conservation."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier, Event
import time

import pytest

from capt_runtime import manifest_probe_runtime as runtime
from capt_runtime.manifest_execution_contract import Liability
from capt_runtime.replay import full_replay
from capt_runtime.store import EventStore
from test_manifest_probe_runtime import Harness, EXEC
from test_manifest_probe_stream import Peer


@pytest.mark.parametrize("stage", ["constructor", 1, 47, 96, "after_enqueue_96"])
def test_launch_failure_never_releases_send_barrier(monkeypatch, stage):
    released = Event()
    barriers = []

    class WitnessBarrier(Barrier):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            barriers.append(self)

        def wait(self, *args, **kwargs):
            result = super().wait(*args, **kwargs)
            released.set()
            return result

    monkeypatch.setattr(runtime, "Barrier", WitnessBarrier)

    class FaultPool(ThreadPoolExecutor):
        def __init__(self, *args, **kwargs):
            if stage == "constructor":
                raise OSError("launch fault")
            super().__init__(*args, **kwargs)
            self.count = 0

        def submit(self, *args, **kwargs):
            self.count += 1
            if self.count == stage:
                raise OSError("launch fault")
            task = super().submit(*args, **kwargs)
            if stage == "after_enqueue_96" and self.count == 96:
                # Wait for an actual barrier observation, not a scheduling
                # guess: all workers are waiting or one has escaped release.
                deadline = time.monotonic() + 5
                while not released.is_set() and barriers[0].n_waiting != 96:
                    if time.monotonic() >= deadline:
                        pytest.fail("barrier witness not reached")
                    time.sleep(0.001)
                raise OSError("launch fault")
            return task

    monkeypatch.setattr(runtime, "ThreadPoolExecutor", FaultPool)
    with closing(EventStore(":memory:")) as store:
        h = Harness(store)
        h.probes()
        peers = []
        try:
            for n in range(4, 100):
                h.reserve(n)
                peers.append(Peer([]))
            entries = [(f"fixture-{n}", h.body(n), p.transport)
                       for n, p in zip(range(4, 100), peers)]
            with pytest.raises(OSError, match="launch fault"):
                h.runtime.execute_burst_streams(h.key, requests=entries, actor=EXEC,
                                                command_id="r13-launch")
            for p in peers:
                p.close()
            assert not released.is_set()
            assert all(p.received == [] and not p.transport.started for p in peers)
            phase = h.phase()
            assert phase["paused"] and phase["pauseReason"] == "worker_fault"
            assert len(phase["dispositions"]) == 99
            assert all(phase["attempts"][f"fixture-{n}"]["receipt"]["reason"] == "send_not_attempted"
                       for n in range(4, 100))
            assert h.liability() == Liability(300, 300)
            assert not h.runtime._owned_streams
            assert full_replay(store).aggregates[runtime.STREAM] == h.state()
        finally:
            for p in peers:
                p.close()


def test_launch_and_persistent_ledger_fault_reopen_preserves_holds(monkeypatch, tmp_path):
    import os
    from capt_runtime.manifest_probe_ipc import ProbeCommandBoundary
    from capt_runtime.manifest_execution_contract import ManifestDenied
    from capt_runtime.services import RuntimeService
    from test_manifest_probe_runtime import GOV

    path = str(tmp_path / "r13.sqlite")
    key = os.urandom(32)
    with closing(EventStore(path, explicit_state_key=key)) as store:
        h = Harness(store)
        h.probes()
        grant, commit, now = h.key, h.runtime.running_commit, h.now
        peers = []
        try:
            for n in range(4, 100):
                h.reserve(n)
                peers.append(Peer([]))
            held = h.liability()
            original_apply = h.runtime._apply

            def storage_failure(action, *args):
                if action in {"offline_probe_worker_stop", "offline_probe_settle"}:
                    raise OSError("ledger unavailable")
                return original_apply(action, *args)

            def pool_failure(*args, **kw):
                raise RuntimeError("executor unavailable")

            monkeypatch.setattr(h.runtime, "_apply", storage_failure)
            monkeypatch.setattr(runtime, "ThreadPoolExecutor", pool_failure)
            entries = [(f"fixture-{n}", h.body(n), p.transport)
                       for n, p in zip(range(4, 100), peers)]
            with pytest.raises(RuntimeError, match="executor unavailable") as primary:
                h.runtime.execute_burst_streams(grant, requests=entries, actor=EXEC,
                                                command_id="r13-double-fault")
            assert "OSError" in primary.value._r0_cleanup_errors
            for p in peers:
                p.close()
            assert all(not p.received and not p.transport.started for p in peers)
            assert not h.phase()["paused"] and h.liability() == held
            assert all(h.phase()["attempts"][f"fixture-{n}"]["state"] == "started"
                       for n in range(4, 100))
            assert full_replay(store).aggregates[runtime.STREAM] == h.state()
            compiled = h.body_plan
        finally:
            for p in peers:
                p.close()

    # No in-memory worker/transport witness survives this store reopen.
    with closing(EventStore(path, explicit_state_key=key)) as reopened:
        rt = RuntimeService(reopened).offline_probe_runtime(running_commit=commit, clock=lambda: now)
        with pytest.raises(ManifestDenied, match="R0_IPC_RECOVERY_REQUIRED"):
            ProbeCommandBoundary(rt, grant_id=grant, actor_id=EXEC[1], compiled_plan=compiled,
                                 transport_factory=lambda _: pytest.fail("no dispatch"))
        assert len(rt.reconcile_startup(actor=GOV, command_id="r13-reopen")) == 96
        final = reopened.require_state(runtime.STREAM)
        phase = final["phases"][grant]
        assert phase["pauseReason"] == "startup_recovery"
        assert len(phase["dispositions"]) == 99
        assert all(phase["attempts"][f"fixture-{n}"]["state"] == "indeterminate"
                   for n in range(4, 100))
        assert runtime.account_liability(final, phase["accountId"]) == held
        assert full_replay(reopened).aggregates[runtime.STREAM] == final
