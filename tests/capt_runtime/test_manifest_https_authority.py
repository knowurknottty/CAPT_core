"""T2–T8/T10 exact local HTTPS admission witnesses; not a provider grant."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import threading

import pytest

from capt_runtime.aggregates.offline_probe import STREAM
from capt_runtime.manifest_execution_contract import Liability, ManifestDenied
from capt_runtime.offline_probe_http import OfflineHTTPRequest
from capt_runtime.replay import full_replay
from capt_runtime.services import RuntimeService
from capt_runtime.store import EventStore
from test_manifest_https_fixture import contexts, launch
from test_manifest_probe_authority import EXPIRES
from test_manifest_probe_runtime import Harness, EXEC, HUMAN, scratch_key
from test_manifest_probe_stream import stream


class Peer:
    def __init__(self,h,client,server,n,*,hold=False,drop=False):
        self.t,raw=OfflineHTTPRequest.pair_tls(client)
        self.seen=threading.Event()
        self.release=threading.Event()
        self.errors=[]
        self.body=None
        if not hold:
            self.release.set()
        def receive():
            try:
                raw.settimeout(8)
                with server.wrap_socket(raw,server_side=True) as sock, sock.makefile("rb") as rd:
                    first=rd.readline(1024)
                    if not first:
                        return
                    assert first==b"POST /api/v1/chat/completions HTTP/1.1\r\n"
                    vals={}
                    while True:
                        line=rd.readline(1024)
                        assert line
                        if line==b"\r\n":break
                        k,v=line.decode().strip().split(":",1); assert k not in vals; vals[k]=v.strip()
                    self.body=rd.read(int(vals["Content-Length"]))
                    assert self.body==h.body(n) and vals["Host"]=="fixture.invalid"
                    self.seen.set()
                    assert self.release.wait(8)
                    if not drop:
                        gid=f"gen-fixture-{n:03}".encode()
                        data=stream(h).replace(b"gen-fixture-001",gid)
                        sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nX-Generation-Id: "+gid+b"\r\n"+f"Content-Length: {len(data)}\r\n\r\n".encode()+data)
            except (BrokenPipeError, ConnectionResetError) as e:
                if self.seen.is_set():
                    self.errors.append(e)
            except BaseException as e:
                self.errors.append(e)
            finally:
                raw.close()
        self.thread=threading.Thread(target=receive,daemon=True)
        self.thread.start()
    def close(self):
        self.release.set()
        self.t.close()
        self.thread.join(8)
        assert not self.thread.is_alive() and not self.errors,self.errors


def execute(h,n,p,command,rt=None):
    return (rt or h.runtime).execute_http_request_fixture(h.key,f"fixture-{n}",body=h.body(n),
                transport=p.t,actor=EXEC,command_id=command)


def test_t3_t4_parallel_duplicate_and_replay(tmp_path):
    client,server,_=contexts(tmp_path)
    with closing(EventStore(":memory:")) as store:
        h=Harness(store); h.reserve(1)
        a,b=Peer(h,client,server,1),Peer(h,client,server,1)
        try:
            def run(p,cmd):
                try:
                    return execute(h,1,p,cmd)["ending"]
                except ManifestDenied:
                    return "denied"
            with ThreadPoolExecutor(max_workers=2) as pool:
                one=pool.submit(run,a,"a"); two=pool.submit(run,b,"b")
                assert sorted([one.result(),two.result()])==["denied","valid"]
            assert sum(p.seen.is_set() for p in (a,b))==1
        finally:
            a.close(); b.close()
        c=Peer(h,client,server,1)
        try:
            with pytest.raises(ManifestDenied):
                execute(h,1,c,"replay")
        finally:
            c.close()
        assert not c.seen.is_set() and h.liability()==Liability(100,101)
        assert full_replay(store).aggregates[STREAM]==h.state()


@pytest.mark.parametrize("kind",["wrong_commit","expired"])
def test_t2_t6_invalid_start_never_sends(tmp_path,kind):
    client,server,_=contexts(tmp_path)
    with closing(EventStore(":memory:")) as store:
        h=Harness(store); h.reserve(1)
        rt=h.runtime
        if kind=="wrong_commit":
            rt=RuntimeService(store).offline_probe_runtime(running_commit="b"*40,clock=lambda:h.now)
        else:
            h.now=EXPIRES
        p=Peer(h,client,server,1)
        try:
            with pytest.raises(ManifestDenied,match="R0_RUNNING_COMMIT" if kind=="wrong_commit" else "R0_EXPIRED"):
                execute(h,1,p,"deny",rt)
        finally:
            p.close()
        assert not p.seen.is_set() and not p.t.started
        assert full_replay(store).aggregates[STREAM]==h.state()


@pytest.mark.parametrize("constraint",["concurrency","tokens","cost","pause"])
def test_t5_t7_t8_live_open_request(tmp_path,constraint):
    client,server,_=contexts(tmp_path)
    opts={"max_open":1} if constraint=="concurrency" else {"token_limit":93000} if constraint=="tokens" else {"cost_limit":204000000} if constraint=="cost" else {}
    with closing(EventStore(":memory:")) as store:
        h=Harness(store,**opts); h.probes(); h.reserve(4)
        p=Peer(h,client,server,4,hold=True)
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                result=pool.submit(execute,h,4,p,"open")
                assert p.seen.wait(5)
                assert h.phase()["attempts"]["fixture-4"]["state"]=="started"
                with pytest.raises(ManifestDenied):
                    h.reserve(100)
                assert "fixture-100" not in h.phase()["attempts"]
                if constraint=="pause":
                    h.reserve(5)
                    h.runtime.pause(h.key,actor=HUMAN,command_id="pause")
                    q=Peer(h,client,server,5)
                    try:
                        with pytest.raises(ManifestDenied):
                            execute(h,5,q,"after-pause")
                    finally:
                        q.close()
                    assert not q.seen.is_set() and not q.t.started
                else:
                    reason={"concurrency":"PROBE_CONCURRENCY","tokens":"MANIFEST_TOKEN_LIABILITY","cost":"MANIFEST_COST_LIABILITY"}[constraint]
                    with pytest.raises(ManifestDenied,match=reason):
                        h.reserve(5)
                    assert "fixture-5" not in h.phase()["attempts"]
                p.release.set()
                assert result.result()["ending"]=="valid"
        finally:
            p.close()
        assert h.liability()==Liability(400,401)
        assert full_replay(store).aggregates[STREAM]==h.state()


def test_t10_indeterminate_hold_other_row_continues(tmp_path):
    client,server,_=contexts(tmp_path)
    with closing(EventStore(":memory:")) as store:
        h=Harness(store); h.probes(); h.reserve(4); h.reserve(5)
        lost=Peer(h,client,server,4,drop=True); ok=Peer(h,client,server,5)
        try:
            assert execute(h,4,lost,"lost")["ending"]=="indeterminate"
            assert execute(h,5,ok,"other")["ending"]=="valid"
        finally:
            lost.close(); ok.close()
        assert lost.seen.is_set() and ok.seen.is_set()
        assert h.phase()["attempts"]["fixture-4"]["receipt"]["ending"]=="indeterminate"
        assert h.liability()==Liability(400+h.plan.calls["fixture-4"].token_limit,401+h.plan.calls["fixture-4"].max_cost_units)
        assert full_replay(store).aggregates[STREAM]==h.state()

@pytest.mark.parametrize("mode,paused", [("offline_https_request_v2",True),("offline_https_request_v3",False)])
def test_abandon_version_preserves_historical_replay(mode,paused):
    with closing(EventStore(":memory:")) as store:
        h=Harness(store); h.probes(); h.reserve(4)
        h.runtime.start(h.key,"fixture-4",body=h.body(4),actor=EXEC,command_id="start",stream_mode=mode)
        h.runtime.recover_abandoned(h.key,"fixture-4",actor=("governance_kernel","gov-1"),command_id="recover")
        assert h.phase()["paused"] is paused
        assert h.phase()["attempts"]["fixture-4"]["receipt"]["ending"]=="indeterminate"
        assert h.liability()==Liability(300+h.plan.calls["fixture-4"].token_limit,300+h.plan.calls["fixture-4"].max_cost_units)
        assert full_replay(store).aggregates[STREAM]==h.state()
