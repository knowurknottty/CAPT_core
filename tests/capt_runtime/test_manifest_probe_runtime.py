"""R0 offline-only integration; actual RuntimeService/EventStore, synthetic provider."""
from __future__ import annotations

import base64
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from capt_runtime import commands, contracts
from capt_runtime.errors import ConcurrencyConflict, AuthorityViolation
from capt_runtime.manifest_execution_contract import ManifestDenied, Liability
from capt_runtime.manifest_probe_runtime import (
    STREAM, SyntheticResult, account_liability, phase_liability, project,
)
from capt_runtime.manifest_route_probe import compile_probe_plan
from capt_runtime.replay import full_replay
from capt_runtime.services import RuntimeService
from capt_runtime.store import EventStore
from test_manifest_probe_authority import fixture, issue, COMMIT, ISSUED, EXPIRES

EXEC = ("execution_plane", "exec-cvw")
GOV = ("governance_kernel", "gov-1")
HUMAN = ("human", "captain")


@pytest.fixture(autouse=True)
def scratch_key(monkeypatch):
    monkeypatch.setenv("CAPT_STATE_KEY_B64", base64.b64encode(os.urandom(32)).decode())


class Harness:
    def __init__(self, store, *, token_limit=1053100, cost_limit=2312607600, max_open=96):
        self.store = store
        self.svc, request, self.grant, self.inputs = fixture(store, max_open=max_open)
        issue(self.svc, request, self.grant, self.inputs)
        self.key = self.grant["grantId"]
        self.now = ISSUED
        self.runtime = self.svc.offline_probe_runtime(running_commit=COMMIT, clock=lambda: self.now)
        self.runtime.open_account(account_id=self.inputs["account_identity"], token_limit=token_limit,
                                  cost_limit=cost_limit, actor=GOV, command_id="account")
        args = {k: self.inputs[k] for k in ("call_bytes","prompt_bytes","settings_bytes",
                                            "model_key","provider_name","expected_precision")}
        self.runtime.attach(grant_id=self.key, manifest_raw=self.inputs["manifest_raw"],
                            actor_id=EXEC[1], actor=GOV, command_id="attach", **args)
        m, self.plan = project(self.inputs["manifest_raw"].decode())
        self.body_plan = compile_probe_plan(
            **args, expected_call_hash=m["call_source"], expected_prompt_hash=m["prompt_source"],
            expected_settings_hash=m["settings_source"])
        self.count = {}

    def reserve(self, n):
        return self.runtime.reserve(self.key, f"fixture-{n}", actor=EXEC, command_id=f"reserve-{n}")

    def body(self, n):
        return self.body_plan.calls[f"fixture-{n}"].request_bytes

    def provider(self, n, outcome="complete", tokens=100, cost=100, duration=0):
        def receive(body, timeout):
            assert body == self.body(n)
            assert timeout == self.plan.calls[f"fixture-{n}"].execution_seconds
            self.count[n] = self.count.get(n,0)+1
            self.now += duration
            return SyntheticResult(outcome, b"answer", self.plan.model, self.plan.endpoint,
                                   100, tokens, cost)
        return receive

    def run(self, n, **kwargs):
        return self.runtime.execute(self.key, f"fixture-{n}", body=self.body(n),
                                     provider=self.provider(n, **kwargs), actor=EXEC,
                                     command_id=f"execute-{n}")

    def state(self):
        return self.store.require_state(STREAM)

    def phase(self):
        return self.state()["phases"][self.key]

    def liability(self):
        return account_liability(self.state(), self.inputs["account_identity"])

    def probes(self):
        for n in range(1,4):
            self.reserve(n)
            assert self.run(n)["outcome"] == "passed"


def test_exact_body_replay_and_restart(tmp_path):
    path = str(tmp_path / "ledger.db")
    store = EventStore(path)
    h = Harness(store)
    h.reserve(1)
    assert h.liability() == Liability(3500, 7686000)
    with pytest.raises(ManifestDenied, match="R0_REQUEST_DIGEST"):
        h.runtime.execute(h.key,"fixture-1",body=h.body(1)+b" ",provider=h.provider(1),
                          actor=EXEC,command_id="bad-body")
    assert h.count == {}
    receipt = h.run(1)
    assert receipt["outcome"] == "passed"
    assert h.liability() == Liability(100,100)
    assert h.count == {1:1}
    snapshot=h.state()
    store.close()
    store=EventStore(path)
    try:
        assert full_replay(store).aggregates[STREAM] == snapshot == store.require_state(STREAM)
        other=RuntimeService(store).offline_probe_runtime(running_commit=COMMIT, clock=lambda: ISSUED)
        with pytest.raises(ManifestDenied, match="R0_ALREADY_STARTED"):
            other.execute(h.key,"fixture-1",body=h.body(1),provider=h.provider(1),
                          actor=EXEC,command_id="replay-start")
        assert h.count == {1:1}
    finally:
        store.close()


@pytest.mark.parametrize("field,limit,error", [
    ("token_limit",3499,"MANIFEST_TOKEN_LIABILITY"),
    ("cost_limit",7685999,"MANIFEST_COST_LIABILITY"),
])
def test_account_capacity(field,limit,error):
    store=EventStore(":memory:")
    try:
        h=Harness(store,**{field:limit})
        head=store.head_sequence()
        with pytest.raises(ManifestDenied,match=error):
            h.reserve(1)
        assert store.head_sequence()==head
        assert h.liability()==Liability(0,0)
    finally:
        store.close()


def test_expiry_recheck_no_send():
    store=EventStore(":memory:")
    try:
        h=Harness(store)
        h.reserve(1)
        h.now=EXPIRES
        with pytest.raises(ManifestDenied,match="R0_EXPIRED"):
            h.run(1)
        assert h.count=={} and h.liability()==Liability(0,0)
    finally:
        store.close()


def test_pause_durable_holds_and_no_send():
    store=EventStore(":memory:")
    try:
        h=Harness(store)
        h.reserve(1)
        h.runtime.pause(h.key,actor=HUMAN,command_id="pause")
        with pytest.raises(ManifestDenied,match="PROBE_STOPPED"):
            h.run(1)
        assert h.count=={}
        assert h.liability()==Liability(0,0)
        assert h.phase()["dispositions"]["fixture-1"]=="reissue_exhausted"
        assert full_replay(store).aggregates[STREAM]==h.state()
    finally:
        store.close()


@pytest.mark.parametrize("outcome,expected,reason",[
    ("connection_lost","indeterminate","connection_lost"),
    ("terminal_error","indeterminate","terminal_error"),
    ("deadline","failed","deadline"),
    ("price_or_route_refusal","indeterminate","price_or_route_refusal"),
])
def test_conservative_outcome(outcome,expected,reason):
    store=EventStore(":memory:")
    try:
        h=Harness(store)
        h.reserve(1)
        r=h.run(1,outcome=outcome,tokens=None,cost=None)
        assert (r["outcome"],r["reason"])==(expected,reason)
        assert h.liability()==Liability(3500,7686000)
        with pytest.raises(ManifestDenied,match="PROBE_STOPPED"):
            h.reserve(2)
    finally:
        store.close()


def test_overrun_is_not_clipped():
    store=EventStore(":memory:")
    try:
        h=Harness(store)
        h.reserve(1)
        r=h.run(1,tokens=4000,cost=8000000)
        assert r["outcome"]=="failed" and h.phase()["overrun"]
        assert h.liability()==Liability(4000,8000000)
    finally:
        store.close()


@pytest.mark.parametrize("started",[False,True])
def test_abandoned_attempt_recovery(started):
    store=EventStore(":memory:")
    try:
        h=Harness(store)
        h.reserve(1)
        if started:
            h.runtime.start(h.key,"fixture-1",body=h.body(1),actor=EXEC,command_id="start")
        h.runtime.recover_abandoned(h.key,"fixture-1",actor=GOV,command_id="recover")
        assert h.phase()["attempts"]["fixture-1"]["receipt"]["outcome"]==("indeterminate" if started else "reissue_exhausted")
        assert h.liability()==(Liability(3500,7686000) if started else Liability(0,0))
        with pytest.raises(ManifestDenied,match="PROBE_STOPPED"):
            h.run(1)
        assert h.count=={}
        assert full_replay(store).aggregates[STREAM]==h.state()
    finally:
        store.close()


def test_all_99_calls_and_long_deadline():
    store=EventStore(":memory:")
    try:
        h=Harness(store)
        h.probes()
        for n in range(4,100):
            h.reserve(n)
        assert sum(a["state"]=="reserved" for a in h.phase()["attempts"].values())==96
        assert h.body_plan.calls["fixture-4"].execution_seconds==7208
        # Long call runs > old 3600s limit in synthetic clock.
        assert h.run(4,duration=7207)["outcome"]=="passed"
        for n in range(5,100):
            assert h.run(n)["outcome"]=="passed"
        assert sum(h.count.values())==99 and max(h.count.values())==1
        assert h.liability()==Liability(9900,9900)
        assert full_replay(store).aggregates[STREAM]==h.state()
    finally:
        store.close()


def test_same_attempt_race_separate_connections(tmp_path):
    path=str(tmp_path/"ledger.db")
    first=EventStore(path)
    other=EventStore(path)
    try:
        h=Harness(first)
        r=RuntimeService(other).offline_probe_runtime(running_commit=COMMIT,clock=lambda:ISSUED)
        barrier=Barrier(2)
        def run(rt, cid):
            barrier.wait(timeout=5)
            try:
                rt.reserve(h.key,"fixture-1",actor=EXEC,command_id=cid)
                return True
            except (ManifestDenied,ConcurrencyConflict):
                return False
        with ThreadPoolExecutor(max_workers=2) as pool:
            a=pool.submit(run,h.runtime,"race-a")
            b=pool.submit(run,r,"race-b")
            assert sorted([a.result(timeout=10),b.result(timeout=10)])==[False,True]
        assert h.liability()==Liability(3500,7686000)
    finally:
        other.close()
        first.close()


def add_phase(h, *, namespace, same_ids=False, max_open=96):
    from test_manifest_route_probe import sources
    raw = sources()
    if not same_ids:
        raw = (raw[0].replace(b"fixture-",b"other-"),raw[1].replace(b"fixture-",b"other-"),raw[2])
    svc, req, grant, inputs = fixture(h.store, raw_sources=raw, namespace=namespace,
                                     max_open=max_open)
    issue(svc, req, grant, inputs, name="grant"+namespace)
    h.runtime.attach(grant_id=grant["grantId"], manifest_raw=inputs["manifest_raw"],
                      actor_id=EXEC[1],actor=GOV,command_id="attach"+namespace,
                      **{k:inputs[k] for k in ("call_bytes","prompt_bytes","settings_bytes",
                                             "model_key","provider_name","expected_precision")})
    return grant["grantId"]


def test_cross_grant_budget_and_global_attempt_id():
    store=EventStore(":memory:")
    try:
        h=Harness(store,token_limit=3500,cost_limit=7686000)
        second=add_phase(h,namespace="-two")
        duplicate=add_phase(h,namespace="-three",same_ids=True)
        h.reserve(1)
        with pytest.raises(ManifestDenied,match="MANIFEST_TOKEN_LIABILITY"):
            h.runtime.reserve(second,"other-1",actor=EXEC,command_id="other-reserve")
        with pytest.raises(ManifestDenied,match="PROBE_ATTEMPT"):
            h.runtime.reserve(duplicate,"fixture-1",actor=EXEC,command_id="duplicate-reserve")
        # Settling first call releases only the unused portion; 100 remain.
        h.run(1)
        with pytest.raises(ManifestDenied,match="MANIFEST_TOKEN_LIABILITY"):
            h.runtime.reserve(second,"other-1",actor=EXEC,command_id="other-reserve-2")
        assert h.liability()==Liability(100,100)
    finally:
        store.close()


def test_cross_grant_unknown_hold_blocks_other_grant():
    store=EventStore(":memory:")
    try:
        h=Harness(store,token_limit=3500,cost_limit=7686000)
        second=add_phase(h,namespace="-two")
        h.reserve(1)
        h.run(1,outcome="connection_lost",tokens=None,cost=None)
        with pytest.raises(ManifestDenied,match="MANIFEST_TOKEN_LIABILITY"):
            h.runtime.reserve(second,"other-1",actor=EXEC,command_id="other-reserve")
        assert h.liability()==Liability(3500,7686000)
        assert h.phase()["dispositions"]["fixture-2"]=="not_sent_gate_failed"
        assert len(h.phase()["dispositions"])==99
    finally:
        store.close()


def test_wrong_actor_and_revoked_grant_before_send():
    store=EventStore(":memory:")
    try:
        h=Harness(store)
        with pytest.raises(ManifestDenied,match="R0_EXECUTION_SUBJECT"):
            h.runtime.reserve(h.key,"fixture-1",actor=("execution_plane","other"),command_id="wrong")
        h.reserve(1)
        when="2026-09-28T03:00:20Z"
        revoked_by={"actorId":"captain","kind":"human"}
        obj={"schemaVersion":"1.0.0","revocationId":"revoke-r0","targetKind":"grant",
             "targetId":h.key,"reason":"fixture revoke","revokedBy":revoked_by,"revokedAt":when}
        metadata=commands.command("revoke","revoke",contracts.digest(obj),"r0","captain","human",when)
        h.svc.revoke(h.key,obj,metadata)
        with pytest.raises(ManifestDenied,match="R0_GRANT_INACTIVE"):
            h.run(1)
        assert h.count=={} and h.liability()==Liability(0,0)
    finally:
        store.close()


def test_checkpoint_represents_open_and_indeterminate_attempts():
    from capt_runtime.checkpoint import create_checkpoint
    from capt_runtime.replay import checkpoint_replay
    store=EventStore(":memory:")
    try:
        h=Harness(store)
        h.reserve(1)
        h.runtime.start(h.key,"fixture-1",body=h.body(1),actor=EXEC,command_id="checkpoint-start")
        checkpoint=create_checkpoint(store,"cp-r0","2026-09-28T03:00:20Z",contracts.digest({"policy":"offline"}))
        assert checkpoint["offlineProbeVersions"][0]["streamId"]==STREAM
        assert checkpoint["recoveryState"]["kind"]=="awaiting_reconciliation"
        assert "offline-probe-fixture-1" in checkpoint["activeReservationIds"]
        h.runtime.recover_abandoned(h.key,"fixture-1",actor=GOV,command_id="recovered")
        assert checkpoint_replay(store,checkpoint).aggregates[STREAM]==h.state()
        later=create_checkpoint(store,"cp-r0-b","2026-09-28T03:00:20Z",contracts.digest({"policy":"offline"}))
        assert later["recoveryState"]["kind"]=="awaiting_reconciliation"
    finally:
        store.close()


@pytest.mark.parametrize("pause", [False, True])
def test_96_simultaneous_synthetic_callbacks(pause):
    from threading import Lock, Event
    store=EventStore(":memory:")
    try:
        h=Harness(store)
        h.probes()
        for n in range(4,100):
            h.reserve(n)
        all_open=Event()
        release=Event()
        guard=Lock()
        active=0
        peak=0

        def run(n):
            def provider(body, timeout):
                nonlocal active, peak
                assert body==h.body(n)
                with guard:
                    active+=1
                    peak=max(peak,active)
                    h.count[n]=h.count.get(n,0)+1
                    if active==96:
                        all_open.set()
                assert release.wait(40)
                with guard:
                    active-=1
                return SyntheticResult("complete",b"answer",h.plan.model,h.plan.endpoint,100,100,100)
            return h.runtime.execute(h.key,f"fixture-{n}",body=h.body(n),provider=provider,
                                     actor=EXEC,command_id=f"concurrent-{n}")
        # Commit starts in sequence, then callbacks may overlap. Submitting in
        # order does not guarantee lock acquisition order, so wait for the
        # preceding start to become durable before submitting the next.
        import time
        with ThreadPoolExecutor(max_workers=96) as pool:
            tasks=[]
            for n in range(4,100):
                tasks.append(pool.submit(run,n))
                deadline=time.monotonic()+5
                while h.phase()["attempts"][f"fixture-{n}"]["startedEpoch"] is None:
                    assert time.monotonic()<deadline
                    if tasks[-1].done():
                        tasks[-1].result()
                    time.sleep(0.002)
            try:
                assert all_open.wait(15)
                if pause:
                    h.runtime.pause(h.key,actor=HUMAN,command_id="pause-open-wave")
            finally:
                release.set()
            assert all(t.result(timeout=45)["outcome"]=="passed" for t in tasks)
        assert h.phase()["paused"] is pause
        assert peak==96 and len(h.count)==99 and max(h.count.values())==1
        assert len(h.phase()["dispositions"])==99
        assert h.liability()==Liability(9900,9900)
    finally:
        store.close()


def test_concurrency_limit_and_no_skip():
    store=EventStore(":memory:")
    try:
        h=Harness(store,max_open=1)
        with pytest.raises(ManifestDenied,match="PROBE_GATE"):
            h.reserve(2)
        h.probes()
        with pytest.raises(ManifestDenied,match="PROBE_ORDER"):
            h.reserve(5)
        h.reserve(4)
        with pytest.raises(ManifestDenied,match="PROBE_CONCURRENCY"):
            h.reserve(5)
        assert h.run(4)["outcome"]=="passed"
        h.reserve(5)
    finally:
        store.close()


def test_clock_and_expiry_in_write_transaction():
    store=EventStore(":memory:")
    try:
        h=Harness(store)
        h.reserve(1)
        ticks=iter([ISSUED,ISSUED,EXPIRES])
        rt=h.svc.offline_probe_runtime(running_commit=COMMIT,clock=lambda:next(ticks))
        with pytest.raises(ManifestDenied,match="R0_PRECOMMIT_TIME"):
            rt.start(h.key,"fixture-1",body=h.body(1),actor=EXEC,command_id="late-start")
        assert h.phase()["attempts"]["fixture-1"]["state"]=="reserved"
        h.now=ISSUED-1
        with pytest.raises(ManifestDenied):
            h.run(1)
        assert h.count=={}
        assert h.liability()==Liability(3500,7686000)
    finally:
        store.close()


def test_atomic_starts_race_no_second_provider(tmp_path):
    path=str(tmp_path/"ledger.db")
    first=EventStore(path)
    other=EventStore(path)
    try:
        h=Harness(first)
        h.reserve(1)
        r=RuntimeService(other).offline_probe_runtime(running_commit=COMMIT,clock=lambda:ISSUED)
        barrier=Barrier(2)
        def run(rt,cid):
            barrier.wait(timeout=5)
            try:
                rt.execute(h.key,"fixture-1",body=h.body(1),provider=h.provider(1),
                           actor=EXEC,command_id=cid)
                return True
            except (ManifestDenied,ConcurrencyConflict):
                return False
        with ThreadPoolExecutor(max_workers=2) as pool:
            a=pool.submit(run,h.runtime,"race-a")
            b=pool.submit(run,r,"race-b")
            assert sorted([a.result(timeout=10),b.result(timeout=10)])==[False,True]
        assert h.count=={1:1} and h.liability()==Liability(100,100)
    finally:
        other.close()
        first.close()
