"""T9 checkpoint witnesses: real local TLS, durable peer receipt, SIGKILL/reopen."""
import base64
import os
from pathlib import Path
from contextlib import closing
import signal
import subprocess
import sys

import pytest

from capt_runtime.manifest_execution_contract import Liability, ManifestDenied
from capt_runtime.manifest_probe_runtime import STREAM, account_liability
from capt_runtime.replay import full_replay
from capt_runtime.services import RuntimeService
from capt_runtime.store import EventStore
from test_manifest_probe_authority import COMMIT, ISSUED
from test_manifest_probe_runtime import Harness, GOV, EXEC, scratch_key

CHILD = r"""
import os,sys,signal,time,threading,socket
from pathlib import Path
from contextlib import closing
from types import SimpleNamespace
sys.path.insert(0,sys.argv[1])
from capt_runtime.store import EventStore
from capt_runtime.services import RuntimeService
from capt_runtime.manifest_probe_runtime import STREAM,project
from capt_runtime.manifest_route_probe import compile_probe_plan
from capt_runtime.offline_probe_http import OfflineHTTPRequest
from test_manifest_route_probe import sources
from test_manifest_probe_runtime import EXEC
from test_manifest_probe_authority import COMMIT,ISSUED
from test_manifest_probe_stream import frame,stream
from test_manifest_https_fixture import contexts
def guard(event,args):
    if event in {"socket.connect","socket.bind"} and args[0].family != socket.AF_UNIX:
        raise RuntimeError("child network guard")
    if event in {"socket.getaddrinfo","socket.gethostbyname","socket.gethostbyaddr","subprocess.Popen","os.system","os.exec","os.posix_spawn"}:
        raise RuntimeError("child network/process guard")
sys.addaudithook(guard)
db,grant,witness,case,certdir=sys.argv[2:]
store=EventStore(db)
phase=store.require_state(STREAM)["phases"][grant]
m,plan=project(phase["manifestRaw"])
c,p,s=sources()
body=compile_probe_plan(call_bytes=c,prompt_bytes=p,settings_bytes=s,model_key="FIX",provider_name="Fixture",
 expected_precision="fp8",expected_call_hash=m["call_source"],expected_prompt_hash=m["prompt_source"],
 expected_settings_hash=m["settings_source"]).calls["fixture-1"].request_bytes
def kill():
    os.kill(os.getpid(),signal.SIGKILL)
if case=="reserved":
    kill()
client,server,_=contexts(Path(certdir))
transport,raw=OfflineHTTPRequest.pair_tls(client)
data=frame({"id":"gen-fixture-001","choices":[{"delta":{"content":"partial"},"finish_reason":None}]}) if case=="partial" else stream(SimpleNamespace(plan=plan))
reply=b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nX-Generation-Id: gen-fixture-001\r\n"+f"Content-Length: {len(data)}\r\n\r\n".encode()+data
seen=threading.Event()
def peer():
    raw.settimeout(8)
    with server.wrap_socket(raw,server_side=True) as sock:
        with sock.makefile("rb") as reader:
            first=reader.readline(1024)
            assert first==b"POST /api/v1/chat/completions HTTP/1.1\r\n"
            headers={}
            while True:
                line=reader.readline(1024)
                assert line
                if line==b"\r\n":break
                k,v=line.decode().strip().split(":",1); assert k not in headers; headers[k]=v.strip()
            assert headers["Host"]=="fixture.invalid" and headers["Accept-Encoding"]=="identity"
            payload=reader.read(int(headers["Content-Length"]))
            assert payload==body
            with open(witness,"ab",buffering=0) as f:
                f.write(b"fixture-1\n"); os.fsync(f.fileno())
            seen.set()
            sock.sendall(reply)
threading.Thread(target=peer,daemon=True).start()
rt=RuntimeService(store).offline_probe_runtime(running_commit=COMMIT,clock=lambda:ISSUED)
orig=rt._apply
def apply(action,actor,command_id,event):
    typ=event["eventType"]; obs=event.get("observation")
    if case=="sent_no_receipt" and obs=="request":
        assert seen.wait(5); kill()
    result=orig(action,actor,command_id,event)
    if case=="started" and typ=="OfflineProbeStarted":
        assert not transport.started and not seen.is_set(); kill()
    if case=="request" and obs=="request" or case=="head" and obs=="head":
        assert seen.wait(5); kill()
    if typ=="OfflineProbeWireChunk" and case in {"partial","terminal"}:
        w=store.require_state(STREAM)["phases"][grant]["attempts"]["fixture-1"]["wire"]
        if case=="partial" or w["terminal"]=="done":
            assert seen.wait(5); kill()
    if case=="settled" and typ=="OfflineProbeSettled":
        assert seen.wait(5); kill()
    return result
rt._apply=apply
rt.execute_http_request_fixture(grant,"fixture-1",body=body,transport=transport,actor=EXEC,command_id="crash")
raise AssertionError("kill point not reached")
"""

@pytest.mark.parametrize("case", ["reserved","started","sent_no_receipt","request","head","partial","terminal","settled"])
def test_https_process_loss_checkpoint(tmp_path, monkeypatch, case):
    key=base64.b64encode(os.urandom(32)).decode()
    monkeypatch.setenv("CAPT_STATE_KEY_B64",key)
    db=str(tmp_path/"ledger.db")
    witness=tmp_path/"peer.log"
    with closing(EventStore(db)) as store:
        h=Harness(store); h.reserve(1); grant=h.key
    env={"PATH":os.environ["PATH"],"HOME":str(tmp_path),"CAPT_STATE_KEY_B64":key,"PYTHONPATH":str(Path.cwd())}
    process=subprocess.run([sys.executable,"-c",CHILD,str(Path(__file__).parent),db,grant,str(witness),case,str(tmp_path)],
                           env=env,capture_output=True,timeout=30)
    assert process.returncode==-signal.SIGKILL,process.stderr.decode(errors="replace")
    if case in {"reserved","started"}:
        assert not witness.exists()
    else:
        assert witness.read_bytes()==b"fixture-1\n"
    with closing(EventStore(db)) as store:
        state=store.require_state(STREAM)
        attempt=state["phases"][grant]["attempts"]["fixture-1"]
        assert full_replay(store).aggregates[STREAM]==state
        assert attempt["state"]==("reserved" if case=="reserved" else "passed" if case=="settled" else "started")
        if case in {"started","sent_no_receipt"}:
            assert attempt["http"]["request"] is None
        if case in {"request","head","partial","terminal","settled"}:
            assert attempt["http"]["request"]["tlsHost"]=="fixture.invalid"
        rt=RuntimeService(store).offline_probe_runtime(running_commit=COMMIT,clock=lambda:ISSUED)
        rt.reconcile_startup(actor=GOV,command_id="restart")
        final=store.require_state(STREAM)
        receipt=final["phases"][grant]["attempts"]["fixture-1"]["receipt"]
        if case=="reserved":
            expected=("reissue_exhausted",Liability(0,0))
        elif case in {"terminal","settled"}:
            expected=("valid",Liability(100,101))
        else:
            expected=("indeterminate",Liability(3500,7686000))
        assert receipt["ending"]==expected[0]
        assert account_liability(final,state["phases"][grant]["accountId"])==expected[1]
        with pytest.raises(ManifestDenied):
            rt.reserve(grant,"fixture-1",actor=EXEC,command_id="no-resend")
        assert full_replay(store).aggregates[STREAM]==final
        assert not witness.exists() if case in {"reserved","started"} else witness.read_bytes()==b"fixture-1\n"
