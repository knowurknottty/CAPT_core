"""Request ownership, actual local bytes and ledger failure evidence."""
from contextlib import closing
import socket
import threading

import pytest

from capt_runtime.aggregates.offline_probe import STREAM
from capt_runtime.manifest_execution_contract import Liability, ManifestDenied, digest
from capt_runtime.offline_probe_http import OfflineHTTPRequest
from capt_runtime.replay import full_replay
from capt_runtime.services import RuntimeService
from capt_runtime.store import EventStore
from test_manifest_probe_runtime import Harness, EXEC, GOV, HUMAN, scratch_key
from test_manifest_probe_authority import COMMIT, EXPIRES
from test_manifest_probe_stream import stream


class IndependentPeer:
    def __init__(self, transport, sock, response):
        self.transport=transport
        self.received=None
        self.exc=None
        def run():
            try:
                with sock:
                    sock.settimeout(5)
                    with sock.makefile("rb") as reader:
                        first=reader.readline(1024)
                        if not first:
                            return
                        assert first==b"POST /api/v1/chat/completions HTTP/1.1\r\n"
                        lines=[first]
                        headers={}
                        while True:
                            line=reader.readline(1024)
                            assert line
                            lines.append(line)
                            if line==b"\r\n":
                                break
                            key,value=line.decode().strip().split(":",1)
                            assert key not in headers
                            headers[key]=value.strip()
                        assert headers=={"Host":"fixture.invalid","Content-Type":"application/json",
                            "Accept":"text/event-stream","Accept-Encoding":"identity",
                            "Connection":"close","Content-Length":headers["Content-Length"]}
                        data=reader.read(int(headers["Content-Length"]))
                        assert len(data)==int(headers["Content-Length"])
                        self.received=(b"".join(lines),data)
                        sock.sendall(response)
            except BrokenPipeError:
                pass
            except BaseException as e:
                self.exc=e
        self.thread=threading.Thread(target=run,daemon=True)
        self.thread.start()
    def join(self):
        self.thread.join(6)
        assert not self.thread.is_alive()
        assert self.exc is None


def build(h):
    t,s=OfflineHTTPRequest.pair()
    body=stream(h)
    response=b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nX-Generation-Id: gen-fixture-001\r\n"+f"Content-Length: {len(body)}\r\n\r\n".encode()+body
    return t,IndependentPeer(t,s,response)


def test_request_exact_bytes_and_replay():
    with closing(EventStore(":memory:")) as store:
        h=Harness(store)
        h.reserve(1)
        t,p=build(h)
        receipt=h.runtime.execute_http_request_fixture(h.key,"fixture-1",body=h.body(1),transport=t,actor=EXEC,command_id="request")
        p.join()
        assert t.closed and receipt["ending"]=="valid"
        head,body=p.received
        assert body==h.body(1)
        proof=h.phase()["attempts"]["fixture-1"]["http"]["request"]
        assert proof=={"requestDigest":digest(body),"requestBytes":len(body),"headerDigest":digest(head),
                       "frameDigest":digest(head+body)}
        assert h.liability()==Liability(100,101)
        assert full_replay(store).aggregates[STREAM]==h.state()
        with pytest.raises(ManifestDenied,match="HTTP_REQUEST_STATE"):
            h.runtime.execute_http_request_fixture(h.key,"fixture-1",body=h.body(1),transport=t,actor=EXEC,command_id="retry")


@pytest.mark.parametrize("reason",["pause","expiry"])
def test_pre_send_fence_proven_unsent(reason):
    with closing(EventStore(":memory:")) as store:
        h=Harness(store)
        h.reserve(1)
        t,p=build(h)
        original=h.runtime.start
        def start(*a,**k):
            r=original(*a,**k)
            if reason=="pause":
                h.runtime.pause(h.key,actor=HUMAN,command_id="pause")
            else:
                h.now=EXPIRES+1
            return r
        h.runtime.start=start
        receipt=h.runtime.execute_http_request_fixture(h.key,"fixture-1",body=h.body(1),transport=t,actor=EXEC,command_id="request")
        p.join()
        assert receipt["ending"]=="reissue_exhausted" and receipt["reason"]=="send_not_attempted"
        assert p.received is None and not t.started and t.closed
        assert h.liability()==Liability(0,0)
        assert full_replay(store).aggregates[STREAM]==h.state()


def test_peer_loss_possible_send_hold():
    with closing(EventStore(":memory:")) as store:
        h=Harness(store)
        h.reserve(1)
        t,s=OfflineHTTPRequest.pair()
        s.close()
        receipt=h.runtime.execute_http_request_fixture(h.key,"fixture-1",body=h.body(1),transport=t,actor=EXEC,command_id="request")
        assert t.started and t.closed
        assert receipt["ending"]=="indeterminate" and h.liability()==Liability(3500,7686000)
        assert h.phase()["attempts"]["fixture-1"]["http"]["request"] is None
        assert full_replay(store).aggregates[STREAM]==h.state()


def test_append_failure_after_real_send_recovered(tmp_path,monkeypatch):
    db=str(tmp_path/"ledger.db")
    store=EventStore(db)
    h=Harness(store)
    h.reserve(1)
    t,p=build(h)
    original=h.runtime._apply
    def fail(action,actor,command_id,event):
        if event.get("observation")=="request":
            raise OSError("synthetic append failure")
        return original(action,actor,command_id,event)
    monkeypatch.setattr(h.runtime,"_apply",fail)
    with pytest.raises(OSError,match="synthetic append failure"):
        h.runtime.execute_http_request_fixture(h.key,"fixture-1",body=h.body(1),transport=t,actor=EXEC,command_id="request")
    p.join()
    assert p.received[1]==h.body(1)
    assert t.closed and h.runtime._storage_fenced.is_set()
    assert h.liability()==Liability(3500,7686000)
    store.close()
    with closing(EventStore(db)) as reopened:
        h.store=reopened
        h.runtime=RuntimeService(reopened).offline_probe_runtime(running_commit=COMMIT,clock=lambda:h.now)
        h.runtime.reconcile_startup(actor=GOV,command_id="startup")
        assert h.phase()["attempts"]["fixture-1"]["receipt"]["ending"]=="indeterminate"
        assert h.liability()==Liability(3500,7686000)
        assert full_replay(reopened).aggregates[STREAM]==h.state()


def test_early_head_and_forged_unsent_denied():
    with closing(EventStore(":memory:")) as store:
        h=Harness(store)
        h.reserve(1)
        h.runtime.start(h.key,"fixture-1",body=h.body(1),actor=EXEC,command_id="start",stream_mode="offline_http_request_v1")
        with pytest.raises(ManifestDenied,match="HTTP_REQUEST_PROOF_REQUIRED"):
            h.runtime._http_event(h.key,"fixture-1","head",actor=EXEC,command_id="head",status=200,generationId="gen-fixture-001",
                                  contentType="text/event-stream",observedEpoch=h.now,framingValid=True)
        with pytest.raises(ManifestDenied,match="HTTP_REQUEST_OWNER"):
            h.runtime._http_event(h.key,"fixture-1","unsent",actor=EXEC,command_id="unsent")
        assert h.liability()==Liability(3500,7686000)
        assert full_replay(store).aggregates[STREAM]==h.state()


def test_wrong_body_never_crosses_peer():
    with closing(EventStore(":memory:")) as store:
        h=Harness(store)
        h.reserve(1)
        t,p=build(h)
        with pytest.raises(ManifestDenied,match="R0_REQUEST_DIGEST"):
            h.runtime.execute_http_request_fixture(h.key,"fixture-1",body=h.body(1)+b"!",transport=t,actor=EXEC,command_id="request")
        p.join()
        assert p.received is None and not t.started and t.closed
        assert h.phase()["attempts"]["fixture-1"]["state"]=="reserved"


def test_partial_send_deadline_never_retries():
    import time
    from capt_runtime.offline_probe_http import HTTPDeadline
    t,p=OfflineHTTPRequest.pair()
    try:
        # More than the socket send buffer. The peer deliberately never
        # drains, so finish hits the one absolute deadline.
        t.begin(b"x"*(16*1024*1024),deadline=time.monotonic()+0.25)
        assert 0 < t._offset < len(t._frame)
        with pytest.raises(HTTPDeadline):
            t.finish()
        with pytest.raises(ManifestDenied,match="HTTP_REQUEST_STATE"):
            t.begin(b"retry",deadline=time.monotonic()+1)
        assert t.started and not t._finished
    finally:
        t.close()
        p.close()
