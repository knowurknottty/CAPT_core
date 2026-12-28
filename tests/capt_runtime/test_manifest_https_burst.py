"""96 verified real TLS local requests, independent peer barrier and launch fault."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier, Lock, Thread
import ssl

import pytest

from capt_runtime import manifest_probe_runtime as runtime
from capt_runtime.aggregates.offline_probe import STREAM
from capt_runtime.manifest_execution_contract import Liability, digest
from capt_runtime.offline_probe_http import OfflineHTTPRequest
from capt_runtime.replay import full_replay
from capt_runtime.store import EventStore
from test_manifest_probe_runtime import Harness, EXEC, HUMAN, scratch_key
from test_manifest_probe_stream import stream
from test_manifest_https_fixture import contexts


class Council:
    def __init__(self,h,client,server,expect_send):
        self.h=h
        self.peers=[]
        self.seen={}
        self.errors=[]
        self.lock=Lock()
        self.arrival=Barrier(96,timeout=40)
        self.open_witness=None
        self.expect_send=expect_send
        for n in range(4,100):
            h.reserve(n)
            t,raw=OfflineHTTPRequest.pair_tls(client)
            def peer(n=n,raw=raw):
                try:
                    raw.settimeout(45)
                    with server.wrap_socket(raw,server_side=True) as sock:
                        with sock.makefile("rb") as read:
                            first=read.readline(1024)
                            if not first:
                                return
                            assert first==b"POST /api/v1/chat/completions HTTP/1.1\r\n"
                            headers=[first]
                            vals={}
                            while True:
                                line=read.readline(1024)
                                assert line
                                headers.append(line)
                                if line==b"\r\n":
                                    break
                                k,v=line.decode().strip().split(":",1)
                                vals[k]=v.strip()
                            body=read.read(int(vals["Content-Length"]))
                            assert body==h.body(n)
                            assert vals["Host"]=="fixture.invalid" and vals["Accept-Encoding"]=="identity"
                            with self.lock:
                                self.seen[n]=digest(b"".join(headers)+body)
                                if len(self.seen)==96:
                                    self.open_witness=sum(a["state"]=="started" for a in h.phase()["attempts"].values())
                            assert self.expect_send
                            self.arrival.wait()
                            generation=f"gen-fixture-{n:03}".encode()
                            response=stream(h).replace(b"gen-fixture-001",generation)
                            sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nX-Generation-Id: "+generation+b"\r\n"+f"Content-Length: {len(response)}\r\n\r\n".encode()+response)
                except (OSError,ssl.SSLError) as exc:
                    if self.expect_send:
                        self.errors.append(exc)
                except BaseException as exc:
                    self.errors.append(exc)
                finally:
                    raw.close()
            thread=Thread(target=peer,daemon=True)
            thread.start()
            self.peers.append((n,t,thread))

    def entries(self):
        return [(f"fixture-{n}",self.h.body(n),t) for n,t,_ in self.peers]

    def close(self):
        for _,t,_ in self.peers:
            t.close()
        for _,_,thread in self.peers:
            thread.join(5)
            assert not thread.is_alive()
        assert not self.errors, self.errors


def test_real_96_tls_burst(tmp_path):
    client,server,_=contexts(tmp_path)
    with closing(EventStore(":memory:")) as store:
        h=Harness(store)
        h.probes()  # three prior synthetic probe receipts, outside the TLS burst
        council=Council(h,client,server,True)
        try:
            receipts=h.runtime.execute_https_burst_fixture(h.key,requests=council.entries(),actor=EXEC,command_id="burst")
            assert len(receipts)==96 and all(r["ending"]=="valid" for r in receipts)
            assert council.open_witness==96
            assert len(council.seen)==96
            for n,d in council.seen.items():
                assert h.phase()["attempts"][f"fixture-{n}"]["http"]["request"]["frameDigest"]==d
            assert h.liability()==Liability(9900,3*100+96*101)
            assert full_replay(store).aggregates[STREAM]==h.state()
        finally:
            council.close()


@pytest.mark.parametrize("fault",["pause","enqueue96"])
def test_tls_burst_no_send_on_prefence(tmp_path,monkeypatch,fault):
    client,server,_=contexts(tmp_path)
    with closing(EventStore(":memory:")) as store:
        h=Harness(store)
        h.probes()
        council=Council(h,client,server,False)
        try:
            if fault=="pause":
                start=h.runtime.start
                def pause(*a,**k):
                    r=start(*a,**k)
                    if a[1]=="fixture-99":
                        h.runtime.pause(h.key,actor=HUMAN,command_id="pause")
                    return r
                h.runtime.start=pause
                receipts=h.runtime.execute_https_burst_fixture(h.key,requests=council.entries(),actor=EXEC,command_id="burst")
                assert all(r["ending"]=="reissue_exhausted" for r in receipts)
            else:
                class FaultPool(ThreadPoolExecutor):
                    def __init__(self,*a,**k):
                        super().__init__(*a,**k)
                        self.count=0
                    def submit(self,*a,**k):
                        self.count+=1
                        result=super().submit(*a,**k)
                        if self.count==96:
                            raise OSError("enqueue fault")
                        return result
                monkeypatch.setattr(runtime,"ThreadPoolExecutor",FaultPool)
                with pytest.raises(OSError,match="enqueue fault"):
                    h.runtime.execute_https_burst_fixture(h.key,requests=council.entries(),actor=EXEC,command_id="burst")
            assert not council.seen and all(not t.started for _,t,_ in council.peers)
            assert h.liability()==Liability(300,300)
            assert all(h.phase()["attempts"][f"fixture-{n}"]["receipt"]["reason"]=="send_not_attempted" for n in range(4,100))
            assert full_replay(store).aggregates[STREAM]==h.state()
        finally:
            council.close()
