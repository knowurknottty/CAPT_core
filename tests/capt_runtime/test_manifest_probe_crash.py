"""Real process-death witnesses, scratch ledgers and independent fake provider counter."""
from __future__ import annotations

import base64
import os
from pathlib import Path
import signal
import subprocess
import sys

import pytest

from capt_runtime.manifest_execution_contract import Liability, ManifestDenied
from capt_runtime.manifest_probe_runtime import STREAM, account_liability, SyntheticResult
from capt_runtime.replay import full_replay
from capt_runtime.services import RuntimeService
from capt_runtime.store import EventStore
from test_manifest_probe_runtime import Harness, EXEC, GOV
from test_manifest_probe_authority import COMMIT, ISSUED

CHILD = r"""
import os, signal, sys
sys.path.insert(0, sys.argv[1])
from capt_runtime.store import EventStore
from capt_runtime.services import RuntimeService
from capt_runtime.manifest_execution_contract import digest
from capt_runtime.manifest_route_probe import compile_probe_plan
from capt_runtime.manifest_probe_runtime import SyntheticResult
from test_manifest_route_probe import sources
def audit(event, args):
    if event.startswith("socket.") or event in {"subprocess.Popen","os.system","os.exec","os.posix_spawn"}:
        raise RuntimeError("offline child audit guard")
sys.addaudithook(audit)
db, counter, case, grant, commit, epoch = sys.argv[2:]
epoch = int(epoch)
def kill():
    os.kill(os.getpid(), signal.SIGKILL)
c,p,s=sources()
plan=compile_probe_plan(call_bytes=c,prompt_bytes=p,settings_bytes=s,
    expected_call_hash=digest(c),expected_prompt_hash=digest(p),expected_settings_hash=digest(s),
    model_key="FIX",provider_name="Fixture",expected_precision="fp8")
count=0
response_returned=False
def clock():
    global count
    count+=1
    if case=="before_reservation_commit" and count==3:
        kill()
    if case=="after_response_before_record" and response_returned:
        kill()
    return epoch
store=EventStore(db)
rt=RuntimeService(store).offline_probe_runtime(running_commit=commit,clock=clock)
actor=("execution_plane","exec-cvw")
if case=="burst_96":
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, Lock
    import time
    from capt_runtime.manifest_probe_runtime import STREAM
    def witness(n):
        with open(counter,"ab",buffering=0) as f:
            f.write(("fixture-"+str(n)+"\n").encode())
            os.fsync(f.fileno())
    def probe(n):
        def provider(body,timeout):
            witness(n)
            return SyntheticResult("complete",b"answer",plan.model,plan.endpoint,100,100,100)
        return provider
    for n in range(1,4):
        i="fixture-"+str(n)
        rt.reserve(grant,i,actor=actor,command_id="reserve-"+i)
        rt.execute(grant,i,body=plan.calls[i].request_bytes,provider=probe(n),actor=actor,command_id="execute-"+i)
    for n in range(4,100):
        i="fixture-"+str(n)
        rt.reserve(grant,i,actor=actor,command_id="reserve-"+i)
    forever=Event()
    all_open=Event()
    lock=Lock()
    open_count=0
    def run(n):
        i="fixture-"+str(n)
        def provider(body,timeout):
            global open_count
            witness(n)
            with lock:
                open_count+=1
                if open_count==96:
                    all_open.set()
            forever.wait()
            raise AssertionError("worker should die")
        rt.execute(grant,i,body=plan.calls[i].request_bytes,provider=provider,actor=actor,command_id="execute-"+i)
    pool=ThreadPoolExecutor(max_workers=96)
    for n in range(4,100):
        i="fixture-"+str(n)
        future=pool.submit(run,n)
        until=time.monotonic()+8
        while store.require_state(STREAM)["phases"][grant]["attempts"][i]["state"]!="started":
            if future.done():
                future.result()
            assert time.monotonic()<until
            time.sleep(0.002)
    assert all_open.wait(15)
    kill()
rt.reserve(grant,"fixture-1",actor=actor,command_id="child-reserve")
if case=="after_reservation":
    kill()
if case=="after_pause":
    rt.pause(grant,actor=("human","captain"),command_id="child-pause")
    kill()
body=plan.calls["fixture-1"].request_bytes
if case=="after_started_before_provider":
    rt.start(grant,"fixture-1",body=body,actor=actor,command_id="child-start")
    kill()
def provider(body,timeout):
    global response_returned
    # Independent provider witness, fsync before the child is killed.
    with open(counter,"ab",buffering=0) as f:
        f.write(b"fixture-1\n")
        os.fsync(f.fileno())
    if case=="provider_received":
        kill()
    if case=="midstream":
        # Synthetic provider has received the request and emitted a partial chunk.
        with open(counter+".partial","wb",buffering=0) as f:
            f.write(b"partial synthetic output")
            os.fsync(f.fileno())
        kill()
    response_returned=True
    return SyntheticResult("complete",b"synthetic answer",plan.model,plan.endpoint,100,100,100)
rt.execute(grant,"fixture-1",body=body,provider=provider,actor=actor,command_id="child-execute")
if case=="after_atomic_receipt":
    kill()
raise AssertionError("unreached crash point")
"""


@pytest.mark.parametrize("case,seen,state", [
    ("before_reservation_commit",0,None),
    ("after_reservation",0,"reserved"),
    ("after_pause",0,"reissue_exhausted"),
    ("after_started_before_provider",0,"started"),
    ("provider_received",1,"started"),
    ("midstream",1,"started"),
    ("after_response_before_record",1,"started"),
    ("after_atomic_receipt",1,"passed"),
])
def test_untrappable_process_death(tmp_path,monkeypatch,case,seen,state):
    key=base64.b64encode(os.urandom(32)).decode()
    monkeypatch.setenv("CAPT_STATE_KEY_B64",key)
    db=str(tmp_path/"ledger.db")
    counter=tmp_path/"independent-provider.log"
    store=EventStore(db)
    h=Harness(store)
    grant=h.key
    store.close()
    env={"PATH":os.environ["PATH"],"HOME":str(tmp_path),
         "CAPT_STATE_KEY_B64":key,"PYTHONPATH":str(Path.cwd())}
    child=subprocess.run([sys.executable,"-c",CHILD,str(Path(__file__).parent),db,
                          str(counter),case,grant,COMMIT,str(ISSUED)],env=env,
                         capture_output=True,timeout=30)
    assert child.returncode==-signal.SIGKILL,child.stderr.decode(errors="replace")
    def received():
        return len(counter.read_bytes().splitlines()) if counter.exists() else 0
    assert received()==seen
    store=EventStore(db)
    try:
        snap=store.require_state(STREAM)
        assert full_replay(store).aggregates[STREAM]==snap
        p=snap["phases"][grant]
        actual=p["attempts"].get("fixture-1")
        assert (actual["state"] if actual else None)==state
        if case=="after_pause":
            assert p["paused"] and p["pauseReason"]=="operator_pause"
        rt=RuntimeService(store).offline_probe_runtime(running_commit=COMMIT,clock=lambda:ISSUED)
        if state is None:
            assert account_liability(snap,p["accountId"])==Liability(0,0)
            rt.reserve(grant,"fixture-1",actor=EXEC,command_id="parent-reserve")
            def provider(body,timeout):
                with counter.open("ab",buffering=0) as f:
                    f.write(b"fixture-1\n")
                    os.fsync(f.fileno())
                return SyntheticResult("complete",b"answer",h.plan.model,h.plan.endpoint,100,100,100)
            assert rt.execute(grant,"fixture-1",body=h.body(1),provider=provider,
                              actor=EXEC,command_id="parent-execute")["outcome"]=="passed"
            assert received()==1
        elif state == "reissue_exhausted":
            assert account_liability(snap,p["accountId"])==Liability(0,0)
            assert p["dispositions"]["fixture-1"]=="reissue_exhausted"
            with pytest.raises(ManifestDenied):
                rt.reserve(grant,"fixture-1",actor=EXEC,command_id="forbidden-resend")
            assert received()==0
        elif state in {"reserved","started"}:
            assert account_liability(snap,p["accountId"])==Liability(3500,7686000)
            rt.recover_abandoned(grant,"fixture-1",actor=GOV,command_id="parent-recovery")
            final=store.require_state(STREAM)
            assert account_liability(final,p["accountId"])==(Liability(3500,7686000) if state=="started" else Liability(0,0))
            assert final["phases"][grant]["attempts"]["fixture-1"]["state"]==("indeterminate" if state=="started" else "reissue_exhausted")
            with pytest.raises(ManifestDenied):
                rt.reserve(grant,"fixture-1",actor=EXEC,command_id="forbidden-resend")
            assert received()==seen
        else:
            assert actual["receipt"]["outcome"]=="passed"
            assert account_liability(snap,p["accountId"])==Liability(100,100)
            with pytest.raises(ManifestDenied):
                rt.execute(grant,"fixture-1",body=h.body(1),provider=lambda *_:pytest.fail("duplicate"),
                           actor=EXEC,command_id="forbidden-resend")
            assert received()==seen
        assert full_replay(store).aggregates[STREAM]==store.require_state(STREAM)
    finally:
        store.close()


def test_kill_all_96_open_callbacks(tmp_path,monkeypatch):
    key=base64.b64encode(os.urandom(32)).decode()
    monkeypatch.setenv("CAPT_STATE_KEY_B64",key)
    db=str(tmp_path/"ledger.db")
    counter=tmp_path/"independent-burst.log"
    store=EventStore(db)
    h=Harness(store)
    grant=h.key
    store.close()
    env={"PATH":os.environ["PATH"],"HOME":str(tmp_path),
         "CAPT_STATE_KEY_B64":key,"PYTHONPATH":str(Path.cwd())}
    child=subprocess.run([sys.executable,"-c",CHILD,str(Path(__file__).parent),db,
                          str(counter),"burst_96",grant,COMMIT,str(ISSUED)],env=env,
                         capture_output=True,timeout=60)
    assert child.returncode==-signal.SIGKILL,child.stderr.decode(errors="replace")
    seen=counter.read_bytes().splitlines()
    assert len(seen)==len(set(seen))==99
    store=EventStore(db)
    try:
        snap=store.require_state(STREAM)
        assert full_replay(store).aggregates[STREAM]==snap
        phase=snap["phases"][grant]
        assert sum(a["state"]=="started" for a in phase["attempts"].values())==96
        expected=Liability(h.plan.token_ceiling-3*3500+300,
                           h.plan.cost_ceiling_units-3*7686000+300)
        assert account_liability(snap,phase["accountId"])==expected
        rt=RuntimeService(store).offline_probe_runtime(running_commit=COMMIT,clock=lambda:ISSUED)
        for n in range(4,100):
            rt.recover_abandoned(grant,f"fixture-{n}",actor=GOV,command_id=f"recover-{n}")
        final=store.require_state(STREAM)
        assert account_liability(final,phase["accountId"])==expected
        assert len(final["phases"][grant]["dispositions"])==99
        assert sum(a["state"]=="indeterminate" for a in final["phases"][grant]["attempts"].values())==96
        assert full_replay(store).aggregates[STREAM]==final
        assert counter.read_bytes().splitlines()==seen
    finally:
        store.close()
