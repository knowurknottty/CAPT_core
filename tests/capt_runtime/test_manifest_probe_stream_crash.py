"""Actual process kill after partial/terminal raw evidence committed to EventStore."""
import base64
import os
from pathlib import Path
import signal
import subprocess
import sys

import pytest

from capt_runtime.manifest_execution_contract import Liability, ManifestDenied
from capt_runtime.manifest_probe_runtime import STREAM, account_liability
from capt_runtime.offline_probe_sse import decode
from capt_runtime.replay import full_replay
from capt_runtime.services import RuntimeService
from capt_runtime.store import EventStore
from test_manifest_probe_authority import COMMIT, ISSUED
from test_manifest_probe_runtime import Harness, GOV, EXEC

CHILD=r"""
import os,sys,signal,threading,time
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0,sys.argv[1])
from capt_runtime.store import EventStore
from capt_runtime.services import RuntimeService
from capt_runtime.manifest_probe_runtime import STREAM,project
from capt_runtime.manifest_route_probe import compile_probe_plan
from test_manifest_route_probe import sources
from test_manifest_probe_stream import Peer,frame,stream
from test_manifest_probe_authority import COMMIT,ISSUED
from test_manifest_probe_runtime import EXEC
def guard(event,args):
    if event.startswith("socket.") or event in {"subprocess.Popen","os.system","os.exec","os.posix_spawn"}:
        raise RuntimeError("child network/process guard")
sys.addaudithook(guard)
db,grant,counter,case=sys.argv[2:]
store=EventStore(db)
phase=store.require_state(STREAM)["phases"][grant]
m,plan=project(phase["manifestRaw"])
c,p,s=sources()
body=compile_probe_plan(call_bytes=c,prompt_bytes=p,settings_bytes=s,model_key="FIX",provider_name="Fixture",
 expected_precision="fp8",expected_call_hash=m["call_source"],expected_prompt_hash=m["prompt_source"],
 expected_settings_hash=m["settings_source"]).calls["fixture-1"].request_bytes
def clock():
    state=store.require_state(STREAM)["phases"][grant]["attempts"]["fixture-1"].get("wire")
    if state and state["sequence"] and case=="terminal" and state["terminal"]=="done":
        # Only a real durable event triggers kill. This is an injection at the
        # clock seam, not manufactured ledger or provider evidence.
        assert peer.received==[body]
        with open(counter,"ab",buffering=0) as f:
            f.write(b"fixture-1\n")
            os.fsync(f.fileno())
        os.kill(os.getpid(),signal.SIGKILL)
    return ISSUED
rt=RuntimeService(store).offline_probe_runtime(running_commit=COMMIT,clock=clock)
data=frame({"id":"gen-fixture-001","choices":[{"delta":{"content":"partial"},"finish_reason":None}]}) if case=="partial" else stream(SimpleNamespace(plan=plan))
peer=Peer([data],stall=10)
if case=="partial":
    def watch():
        deadline=time.monotonic()+5
        while time.monotonic()<deadline:
            state=store.require_state(STREAM)["phases"][grant]["attempts"]["fixture-1"].get("wire")
            if state and state["sequence"]:
                assert peer.received==[body]
                with open(counter,"ab",buffering=0) as f:
                    f.write(b"fixture-1\n")
                    os.fsync(f.fileno())
                os.kill(os.getpid(),signal.SIGKILL)
            time.sleep(0.005)
    threading.Thread(target=watch,daemon=True).start()
rt.execute_stream(grant,"fixture-1",body=body,transport=peer.transport,actor=EXEC,command_id="child-wire")
raise AssertionError("kill point not reached")
"""


@pytest.mark.parametrize("case",["partial","terminal"])
def test_kill_after_committed_wire_evidence(tmp_path,monkeypatch,case):
    key=base64.b64encode(os.urandom(32)).decode()
    monkeypatch.setenv("CAPT_STATE_KEY_B64",key)
    db=str(tmp_path/"ledger.db")
    counter=tmp_path/"request-witness.log"
    store=EventStore(db)
    h=Harness(store);h.reserve(1);grant=h.key
    store.close()
    env={"PATH":os.environ["PATH"],"HOME":str(tmp_path),"CAPT_STATE_KEY_B64":key,
         "PYTHONPATH":str(Path.cwd())}
    child=subprocess.run([sys.executable,"-c",CHILD,str(Path(__file__).parent),db,grant,str(counter),case],
                         env=env,capture_output=True,timeout=30)
    assert child.returncode==-signal.SIGKILL,child.stderr.decode(errors="replace")
    assert counter.read_bytes()==b"fixture-1\n"
    store=EventStore(db)
    try:
        snap=store.require_state(STREAM)
        a=snap["phases"][grant]["attempts"]["fixture-1"]
        assert a["state"]=="started" and a["receipt"] is None and a["wire"]["sequence"]>=1
        assert full_replay(store).aggregates[STREAM]==snap
        raw=b"".join(decode(e["payload"]["dataBase64"]) for e in store.read_stream(STREAM)
                     if e["eventType"]=="OfflineProbeWireChunk")
        assert (b"partial" in raw if case=="partial" else b"[DONE]" in raw)
        rt=RuntimeService(store).offline_probe_runtime(running_commit=COMMIT,clock=lambda:ISSUED)
        r=rt.recover_abandoned(grant,"fixture-1",actor=GOV,command_id="recover-wire")
        assert r["outcome"]==("indeterminate" if case=="partial" else "passed")
        final=store.require_state(STREAM)
        assert account_liability(final,snap["phases"][grant]["accountId"])==(
            Liability(3500,7686000) if case=="partial" else Liability(100,101))
        with pytest.raises(ManifestDenied):
            rt.reserve(grant,"fixture-1",actor=EXEC,command_id="no-resend")
        assert counter.read_bytes()==b"fixture-1\n"
        assert full_replay(store).aggregates[STREAM]==final
    finally:
        store.close()
