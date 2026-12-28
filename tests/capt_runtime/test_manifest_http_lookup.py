"""Actual local HTTPS GET with independent request witness, durable failed queries."""
from contextlib import closing
import threading

import pytest

from capt_runtime.aggregates.offline_probe import STREAM
from capt_runtime.manifest_execution_contract import Liability, ManifestDenied, digest
from capt_runtime.offline_probe_http import OfflineHTTPRequest, OfflineGenerationLookup
from capt_runtime.replay import full_replay
from capt_runtime.services import RuntimeService
from capt_runtime.store import EventStore
from test_manifest_probe_runtime import Harness, EXEC, GOV, scratch_key
from test_manifest_probe_authority import COMMIT
from test_manifest_https_fixture import contexts
from test_manifest_http_request import IndependentPeer

GID="gen-fixture-001"
ZERO=b'{"data":{"id":"gen-fixture-001","native_tokens_prompt":5,"native_tokens_completion":0,"native_tokens_reasoning":0,"total_cost":0}}'


def initial(h,client,server):
    t,raw=OfflineHTTPRequest.pair_tls(client)
    errors=[]
    def worker():
        try:
            raw.settimeout(5)
            peer=server.wrap_socket(raw,server_side=True)
            body=b'{"error":{"message":"bad gateway"}}'
            response=b"HTTP/1.1 502 Bad Gateway\r\nX-Generation-Id: gen-fixture-001\r\nContent-Type: application/json\r\n"+f"Content-Length: {len(body)}\r\n\r\n".encode()+body
            p=IndependentPeer(t,peer,response)
            p.join()
            assert p.received[1]==h.body(1)
        except BaseException as exc:
            errors.append(exc)
        finally:
            raw.close()
    thread=threading.Thread(target=worker,daemon=True)
    thread.start()
    h.reserve(1)
    h.runtime.execute_http_request_fixture(h.key,"fixture-1",body=h.body(1),transport=t,actor=EXEC,command_id="initial")
    thread.join(8)
    assert not thread.is_alive() and not errors
    assert h.phase()["attempts"]["fixture-1"]["state"]=="record_wait"


def query(h,client,server,status,body,*,fail=None):
    t,raw=OfflineGenerationLookup.pair_tls(client)
    received=[]
    errors=[]
    def worker():
        try:
            raw.settimeout(5)
            with server.wrap_socket(raw,server_side=True) as sock:
                with sock.makefile("rb") as rd:
                    first=rd.readline(1024)
                    if not first:
                        return
                    assert first==b"GET /api/v1/generation?id=gen-fixture-001 HTTP/1.1\r\n"
                    headers=[first]
                    while headers[-1]!=b"\r\n":
                        line=rd.readline(1024)
                        assert line
                        headers.append(line)
                    got=b"".join(headers)
                    assert b"Host: fixture.invalid\r\n" in got
                    assert b"Accept-Encoding: identity\r\n" in got
                    assert b"Authorization:" not in got
                    received.append(got)
                    sock.sendall(f"HTTP/1.1 {status} Test\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n".encode()+body)
        except OSError:
            # TLS close without HTTP request on an early denial is expected.
            pass
        except BaseException as exc:
            errors.append(exc)
        finally:
            raw.close()
    thread=threading.Thread(target=worker,daemon=True)
    thread.start()
    try:
        if fail:
            with pytest.raises(ManifestDenied,match=fail):
                h.runtime.execute_http_lookup_fixture(h.key,"fixture-1",transport=t,actor=GOV,command_id=f"q-{h.now}-{status}")
            return None
        result=h.runtime.execute_http_lookup_fixture(h.key,"fixture-1",transport=t,actor=GOV,command_id=f"q-{h.now}-{status}")
        return result
    finally:
        thread.join(8)
        assert not thread.is_alive() and not errors and t.closed
        if fail:
            assert not received
        else:
            assert len(received)==1
            entry=h.phase()["attempts"]["fixture-1"]["http"]["lookupAttempts"][-1]
            assert entry["requestDigest"]==digest(received[0])


def test_retry_failures_exact_id_and_cutoff(tmp_path):
    client,server,_=contexts(tmp_path)
    with closing(EventStore(":memory:")) as store:
        h=Harness(store)
        initial(h,client,server)
        start=h.now
        for status,body in [(404,b"not ready"),(429,b"busy"),(503,b"unavailable"),(200,ZERO.replace(b"gen-fixture-001",b"gen-wrong"))]:
            e=query(h,client,server,status,body)
            assert e["outcome"]=="unqualified" and e["status"]==status
            assert h.liability()==Liability(3500,7686000)
            h.now+=5
        h.now=start+599
        e=query(h,client,server,200,ZERO)
        assert e["outcome"]=="record"
        a=h.phase()["attempts"]["fixture-1"]
        assert a["receipt"]["ending"]=="reissue_exhausted" and h.liability()==Liability(0,0)
        assert full_replay(store).aggregates[STREAM]==h.state()


def test_late_lookup_only_cost_and_injection_denied(tmp_path):
    client,server,_=contexts(tmp_path)
    with closing(EventStore(":memory:")) as store:
        h=Harness(store)
        initial(h,client,server)
        with pytest.raises(ManifestDenied,match="HTTP_EVENT_FIELDS"):
            h.runtime.observe_http_record_fixture(h.key,"fixture-1",status=200,raw=ZERO,actor=GOV,command_id="forged")
        h.now+=600
        h.runtime.reconcile_http_waits(actor=GOV,command_id="expire")
        receipt=h.phase()["attempts"]["fixture-1"]["receipt"]
        e=query(h,client,server,200,ZERO)
        assert e["outcome"]=="record" and h.phase()["attempts"]["fixture-1"]["receipt"]==receipt
        assert receipt["ending"]=="indeterminate" and h.liability()==Liability(3500,0)
        assert full_replay(store).aggregates[STREAM]==h.state()


def test_lookup_cadence_and_peer_mismatch(tmp_path):
    client,server,_=contexts(tmp_path)
    other=tmp_path/"other"
    other.mkdir()
    other_client,other_server,_=contexts(other)
    with closing(EventStore(":memory:")) as store:
        h=Harness(store)
        initial(h,client,server)
        query(h,client,server,404,b"not ready")
        query(h,client,server,429,b"busy",fail="HTTP_LOOKUP_CADENCE")
        h.now+=5
        query(h,other_client,other_server,200,ZERO,fail="HTTP_LOOKUP_IDENTITY")
        assert len(h.phase()["attempts"]["fixture-1"]["http"]["lookupAttempts"])==1
        assert full_replay(store).aggregates[STREAM]==h.state()


def test_lookup_result_append_fault_recovery(tmp_path,monkeypatch):
    client,server,_=contexts(tmp_path)
    with closing(EventStore(":memory:")) as store:
        h=Harness(store)
        initial(h,client,server)
        orig=h.runtime._apply
        def fail(action,actor,command_id,event):
            if event.get("observation")=="lookup_result":
                raise ManifestDenied("synthetic lookup append failure")
            return orig(action,actor,command_id,event)
        monkeypatch.setattr(h.runtime,"_apply",fail)
        with pytest.raises(ManifestDenied,match="synthetic lookup append failure"):
            query(h,client,server,200,ZERO)
        assert h.phase()["attempts"]["fixture-1"]["http"]["lookupAttempts"][-1]["outcome"] is None
        assert h.liability()==Liability(3500,7686000)
        h.runtime=RuntimeService(store).offline_probe_runtime(running_commit=COMMIT,clock=lambda:h.now)
        h.runtime.reconcile_startup(actor=GOV,command_id="restart")
        assert h.phase()["attempts"]["fixture-1"]["http"]["lookupAttempts"][-1]["outcome"]=="abandoned"
        h.now+=5
        e=query(h,client,server,200,ZERO)
        assert e["outcome"]=="record" and h.liability()==Liability(0,0)
        assert full_replay(store).aggregates[STREAM]==h.state()
