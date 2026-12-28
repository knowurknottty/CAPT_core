"""J16 offline IPC source qualification. No live account or Keychain access."""
from contextlib import closing
import os
from pathlib import Path
import socket
import time

import pytest

from capt_runtime.manifest_execution_contract import ManifestDenied, Liability
from capt_runtime.manifest_probe_ipc import (
    ProbeCommandBoundary, open_isolated_store, require_distinct_identity, serve_connection,
)
from capt_runtime.manifest_probe_driver import read_frame, RESPONSE_LIMIT
from capt_runtime.replay import full_replay
from capt_runtime.store import EventStore
from test_manifest_probe_runtime import Harness, EXEC
from test_manifest_probe_stream import Peer, stream, scratch_key


def test_distinct_uid_is_mandatory():
    with pytest.raises(ManifestDenied, match="R0_IPC_DISTINCT_UID"):
        require_distinct_identity(os.geteuid())
    with pytest.raises(ManifestDenied, match="R0_IPC_DISTINCT_UID"):
        require_distinct_identity(0)


def test_real_kernel_peer_denied_without_reading_or_dispatching():
    if os.geteuid() == 0: pytest.skip("requires non-root test process")
    with closing(EventStore(":memory:")) as store:
        h=Harness(store)
        b=ProbeCommandBoundary(h.runtime,grant_id=h.key,actor_id=EXEC[1],compiled_plan=h.body_plan,
                               transport_factory=lambda _: pytest.fail("unexpected transport"))
        before=store.head_sequence()
        left,right=socket.socketpair()
        with left:
            # This process has the actual same UID as the server. Enrollment
            # pins a different UID; no forged peer metadata is accepted.
            other=65534 if os.geteuid()!=65534 else 65533
            serve_connection(right,b,driver_uid=other)
            assert read_frame(left,RESPONSE_LIMIT,time.monotonic()+2)["status"]=="denied"
        assert store.head_sequence()==before


def test_narrow_dispatch_exact_body_and_duplicate_denial():
    with closing(EventStore(":memory:")) as store:
        h=Harness(store); peers=[]
        def factory(c):
            peer=Peer([stream(h)])
            peers.append(peer)
            return peer.transport
        b=ProbeCommandBoundary(h.runtime,grant_id=h.key,actor_id=EXEC[1],compiled_plan=h.body_plan,
                               transport_factory=factory)
        req={"op":"run_probe","grantId":h.key,"callId":"fixture-1"}
        before=store.head_sequence()
        for bad in [dict(req,body="replacement"),dict(req,actorId="captain"),
                    dict(req,op="approve"),dict(req,grantId="wrong"),
                    dict(req,callId="fixture-4"),dict(req,callId="unknown")]:
            with pytest.raises(ManifestDenied): b.dispatch(bad)
        assert store.head_sequence()==before and not peers
        try:
            result=b.dispatch(req)
            assert result["status"]=="recorded" and result["receipt"]["probePassed"]
            assert peers[0].received==[h.body(1)]
            assert b.dispatch(dict(req,op="receipt"))["receipt"]==result["receipt"]
            with pytest.raises(ManifestDenied):b.dispatch(req)
            assert len(peers)==1
            assert full_replay(store).aggregates["offline_probe-manhattan-r0"]==h.state()
        finally:
            for peer in peers:peer.close()


def test_explicit_key_scratch_store_reopens_without_environment(tmp_path, monkeypatch):
    # Different key than any environment fixture; keychain must never be needed.
    root=tmp_path/"isolated";root.mkdir(mode=0o700)
    for name,data in [("OFFLINE-MANHATTAN",b"manhattan-r0-offline-v1\n"),
                      ("ledger.key",os.urandom(32)),("ledger.sqlite3",b"")]:
        p=root/name
        fd=os.open(p,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
        with os.fdopen(fd,"wb") as f:f.write(data)
    monkeypatch.delenv("CAPT_STATE_KEY_B64",raising=False)
    # Runtime has no reason to consult a fallback. Exercise actual encryption.
    with closing(open_isolated_store(root)) as store:
        h=Harness(store);h.reserve(1);h.run(1)
        state=h.state()
    with closing(open_isolated_store(root)) as store:
        assert full_replay(store).aggregates["offline_probe-manhattan-r0"]==state
    os.chmod(root/"ledger.key",0o644)
    with pytest.raises(ManifestDenied,match="R0_IPC_PRIVATE_PATH"):open_isolated_store(root)


def test_separate_driver_process_same_uid_is_denied(tmp_path):
    import subprocess
    import sys
    from concurrent.futures import ThreadPoolExecutor
    from capt_runtime.manifest_probe_ipc import bind_listener
    if os.geteuid()==0: pytest.skip("requires non-root test process")
    # Short path on macOS to fit sockaddr_un. Scratch directory only.
    import tempfile
    with tempfile.TemporaryDirectory(dir="/tmp") as name, closing(EventStore(":memory:")) as store:
        root=Path(name).resolve()
        h=Harness(store)
        b=ProbeCommandBoundary(h.runtime,grant_id=h.key,actor_id=EXEC[1],compiled_plan=h.body_plan,
                               transport_factory=lambda _: pytest.fail("unexpected transport"))
        other=65534 if os.geteuid()!=65534 else 65533
        path=root/"r0.sock"
        before=store.head_sequence()
        try:
            listener=bind_listener(path,driver_uid=other,socket_gid=os.getegid())
        except PermissionError as exc:
            if exc.errno == 1:
                pytest.skip("host denies AF_UNIX bind (EPERM); listener test requires qualified host")
            raise
        listener.settimeout(5)
        try:
            def serve():
                conn,_=listener.accept()
                serve_connection(conn,b,driver_uid=other)
            with ThreadPoolExecutor(max_workers=1) as pool:
                task=pool.submit(serve)
                # Actual separate interpreter, env allowlist; no inherited key.
                driver_code=(
                    "import os,sys,json; "
                    "assert 'CAPT_STATE_KEY_B64' not in os.environ; "
                    "from capt_runtime.manifest_probe_driver import request; "
                    "print(json.dumps(request(sys.argv[1],'run_probe',sys.argv[2],'fixture-1',timeout=4)))"
                )
                result=subprocess.run([sys.executable,"-B","-c",driver_code,str(path),h.key],
                                      env={"PATH":os.defpath,"HOME":str(root)},capture_output=True,text=True,timeout=6)
                task.result(timeout=6)
            assert result.returncode==0,result.stderr
            assert __import__("json").loads(result.stdout)["status"]=="denied"
            assert store.head_sequence()==before
        finally:
            listener.close()
            path.unlink()


@pytest.mark.parametrize("reply,denied",[
    ({"status":"denied","reason":"not_allowed"},True),
    ({"status":"recorded","receipt":{"ending":"valid"}},False),
    (None,False),
])
def test_closed_peer_write_race_recovers_only_explicit_denial(reply,denied):
    from capt_runtime.manifest_probe_driver import exchange,write_frame
    left,right=socket.socketpair()
    with left:
        with right:
            if reply is not None:
                write_frame(right,reply,RESPONSE_LIMIT,time.monotonic()+2)
        args=(left,{"op":"run_probe","grantId":"fixture","callId":"fixture-1"},time.monotonic()+2)
        if denied:
            assert exchange(*args)==reply
        else:
            with pytest.raises((BrokenPipeError,ConnectionResetError)):
                exchange(*args)
