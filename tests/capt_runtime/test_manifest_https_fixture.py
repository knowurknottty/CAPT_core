"""Real TLS handshake/hostname/authenticated local peer, no network or keys outside scratch."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import ssl
import threading

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from capt_runtime.aggregates.offline_probe import STREAM
from capt_runtime.manifest_execution_contract import Liability, ManifestDenied, digest
from capt_runtime.offline_probe_http import OfflineHTTPRequest
from capt_runtime.replay import full_replay
from capt_runtime.store import EventStore
from test_manifest_probe_runtime import Harness, EXEC, scratch_key
from test_manifest_probe_stream import stream
from test_manifest_http_request import IndependentPeer


def contexts(tmp, hostname="fixture.invalid", trust=True):
    key=ec.generate_private_key(ec.SECP256R1())
    subject=x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,hostname)])
    now=datetime.now(timezone.utc)
    cert=(x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
          .serial_number(x509.random_serial_number()).not_valid_before(now-timedelta(days=1))
          .not_valid_after(now+timedelta(days=1)).add_extension(x509.SubjectAlternativeName([x509.DNSName(hostname)]),False)
          .add_extension(x509.BasicConstraints(ca=True,path_length=0),True).sign(key,hashes.SHA256()))
    cert_path=tmp/"fixture.pem"
    key_path=tmp/"fixture-key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    key_path.chmod(0o600)
    sc=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    sc.minimum_version=ssl.TLSVersion.TLSv1_2
    sc.load_cert_chain(cert_path,key_path)
    cc=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    cc.minimum_version=ssl.TLSVersion.TLSv1_2
    if trust:
        cc.load_verify_locations(cafile=cert_path)
    return cc,sc,cert.public_bytes(serialization.Encoding.DER)


def launch(h,client,server):
    transport,raw=OfflineHTTPRequest.pair_tls(client)
    received=[]
    errors=[]
    body=stream(h)
    response=b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nX-Generation-Id: gen-fixture-001\r\n"+f"Content-Length: {len(body)}\r\n\r\n".encode()+body
    def worker():
        try:
            raw.settimeout(5)
            peer=server.wrap_socket(raw,server_side=True)
            independent=IndependentPeer(transport,peer,response)
            independent.join()
            if independent.received:
                received.append(independent.received)
        except (OSError, ssl.SSLError) as exc:
            errors.append(type(exc).__name__)
        except BaseException as exc:
            errors.append(exc)
        finally:
            raw.close()
    thread=threading.Thread(target=worker,daemon=True)
    thread.start()
    return transport,thread,received,errors


def test_tls_auth_and_exact_request(tmp_path):
    client,server,der=contexts(tmp_path)
    with closing(EventStore(":memory:")) as store:
        h=Harness(store)
        h.reserve(1)
        t,thread,received,errors=launch(h,client,server)
        receipt=h.runtime.execute_http_request_fixture(h.key,"fixture-1",body=h.body(1),transport=t,actor=EXEC,command_id="tls")
        thread.join(8)
        assert not thread.is_alive() and not errors
        assert receipt["ending"]=="valid"
        assert len(received)==1 and received[0][1]==h.body(1)
        proof=h.phase()["attempts"]["fixture-1"]["http"]["request"]
        assert proof["tlsHost"]=="fixture.invalid" and proof["tlsPeerDigest"]==digest(der)
        assert proof["tlsVersion"] in {"TLSv1.2","TLSv1.3"}
        assert proof["frameDigest"]==digest(received[0][0]+received[0][1])
        assert h.liability()==Liability(100,101)
        assert full_replay(store).aggregates[STREAM]==h.state()


@pytest.mark.parametrize("hostname,trust",[("wrong.invalid",True),("fixture.invalid",False)])
def test_tls_refusal_before_start(tmp_path,hostname,trust):
    client,server,_=contexts(tmp_path,hostname,trust)
    with closing(EventStore(":memory:")) as store:
        h=Harness(store)
        h.reserve(1)
        t,thread,received,errors=launch(h,client,server)
        with pytest.raises(ManifestDenied,match="HTTP_TLS_HANDSHAKE"):
            h.runtime.execute_http_request_fixture(h.key,"fixture-1",body=h.body(1),transport=t,actor=EXEC,command_id="tls")
        thread.join(8)
        assert not thread.is_alive() and not received and errors
        assert not t.started and t.closed
        assert h.phase()["attempts"]["fixture-1"]["state"]=="reserved"
        assert full_replay(store).aggregates[STREAM]==h.state()


def test_tls_insecure_context_refused():
    client=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    client.check_hostname=False
    client.verify_mode=ssl.CERT_NONE
    with pytest.raises(ManifestDenied,match="HTTP_TLS_CONTEXT"):
        OfflineHTTPRequest.pair_tls(client)
