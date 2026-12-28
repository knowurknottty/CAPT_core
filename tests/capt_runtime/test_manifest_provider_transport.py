"""No real provider/key access. Dedicated scratch credential and optional local TCP TLS."""
from contextlib import closing
import os
import socket
import ssl
import threading
import time

import pytest

from capt_runtime import manifest_provider_transport as provider
from capt_runtime.manifest_execution_contract import ManifestDenied, digest
from capt_runtime.offline_probe_http import HTTPDeadline
from test_manifest_https_fixture import contexts


@pytest.fixture
def credential(tmp_path):
    root=tmp_path.resolve()/"private"
    root.mkdir(mode=0o700)
    secret=b"synthetic-test-only-"+os.urandom(32).hex().encode()
    path=root/"provider-fixture.key"
    path.write_bytes(secret); path.chmod(0o600)
    return root,path,secret,provider.open_service_credential(root,account_id="fixture",credential_name="fixture-name",expected_identity=digest(b"fixture-name"),private_secret_digest=digest(secret))


def test_service_credential_exact_and_no_fallback(credential):
    root,path,secret,c=credential
    assert c.identity==digest(b"fixture-name") and c.account_id=="fixture" and secret.decode() not in repr(c)
    with pytest.raises(ManifestDenied,match="PROVIDER_CREDENTIAL_BINDING"):
        provider.open_service_credential(root,account_id="fixture",credential_name="fixture-name",expected_identity=digest(b"wrong"),private_secret_digest=digest(secret))
    path.chmod(0o644)
    with pytest.raises(ManifestDenied,match="PROVIDER_CREDENTIAL_FILE"):
        provider.open_service_credential(root,account_id="fixture",credential_name="fixture-name",expected_identity=digest(b"fixture-name"),private_secret_digest=digest(secret))
    path.chmod(0o600)
    path.rename(root/"real.key"); path.symlink_to(root/"real.key")
    with pytest.raises(OSError):
        provider.open_service_credential(root,account_id="fixture",credential_name="fixture-name",expected_identity=digest(b"fixture-name"),private_secret_digest=digest(secret))


def test_exact_redacted_frames_and_injection_rejected(credential):
    _,_,secret,c=credential
    for body,gid,line in [(b'{"x":1}',None,b"POST /api/v1/chat/completions HTTP/1.1"),
                          (None,"gen-fixture-001",b"GET /api/v1/generation?id=gen-fixture-001 HTTP/1.1")]:
        public,frame=provider._request_frame(c,body=body,generation=gid)
        assert public.split(b"\r\n")[0]==line
        assert b"Host: openrouter.ai\r\n" in public
        assert b"Accept-Encoding: identity\r\n" in public
        assert b"Authorization:" not in public and secret not in public
        assert frame==public+b"Authorization: Bearer "+secret+b"\r\n\r\n"+(body or b"")
    for gid in ["x\r\nAuthorization: bad","https://example.com","gen?x=1"]:
        with pytest.raises(ManifestDenied):
            provider._request_frame(c,generation=gid)
    with pytest.raises(ManifestDenied):
        provider._request_frame(c,body=b"{}",generation="gen-fixture-001")


def test_dns_fixed_host_public_address_and_bounded_timeout(monkeypatch):
    seen=[]
    def dns(host,port,**kwargs):
        seen.append((host,port,kwargs))
        return [(socket.AF_INET,socket.SOCK_STREAM,socket.IPPROTO_TCP,"",("127.0.0.1",443)),
                (socket.AF_INET,socket.SOCK_STREAM,socket.IPPROTO_TCP,"",("1.1.1.1",443))]
    monkeypatch.setattr(socket,"getaddrinfo",dns)
    assert provider.resolve_fixed_host(deadline=time.monotonic()+1)==(socket.AF_INET,("1.1.1.1",443))
    assert seen==[("openrouter.ai",443,{"type":socket.SOCK_STREAM,"proto":socket.IPPROTO_TCP})]
    gate=threading.Event()
    def stalled(*a,**k):
        gate.wait(1); return []
    monkeypatch.setattr(socket,"getaddrinfo",stalled)
    try:
        with pytest.raises(HTTPDeadline):
            provider.resolve_fixed_host(deadline=time.monotonic()+.05)
    finally:
        gate.set()


@pytest.mark.parametrize("name",["SSLKEYLOGFILE","SSL_CERT_FILE","SSL_CERT_DIR"])
def test_tls_environment_cannot_override_trust_or_log_keys(monkeypatch,name):
    monkeypatch.setenv(name,"unused-test-path")
    with pytest.raises(ManifestDenied,match="PROVIDER_TLS_ENVIRONMENT"):
        provider._tls_context()


def test_no_private_address_or_second_connect(credential):
    c=credential[-1]
    req=provider.DirectHTTPSRequest(c)
    with pytest.raises(ManifestDenied,match="PROVIDER_ADDRESS"):
        req.connect((socket.AF_INET,("127.0.0.1",443)),deadline=time.monotonic()+1)
    with pytest.raises(ManifestDenied,match="PROVIDER_CONNECT_STATE"):
        req.connect((socket.AF_INET,("1.1.1.1",443)),deadline=time.monotonic()+1)
    req.close()


@pytest.mark.parametrize("lookup",[False,True])
def test_direct_tcp_tls_exact_frame_no_redirect(tmp_path,credential,monkeypatch,lookup):
    _,_,secret,c=credential
    cert=tmp_path/"cert"; cert.mkdir()
    cc,sc,der=contexts(cert,hostname="openrouter.ai")
    # Only this test supplies local trust and substitutes loopback address
    # policy; the actual client uses cleartext-free TCP/TLS and one send.
    with closing(socket.socket(socket.AF_INET,socket.SOCK_STREAM)) as listener:
        try:
            listener.bind(("127.0.0.1",0))
        except PermissionError:
            pytest.skip("host denies local TCP bind; requires qualified isolated host")
        listener.listen(1); listener.settimeout(5)
        address=listener.getsockname()
        monkeypatch.setattr(provider,"_public_address",lambda f,a: (f,a)==(socket.AF_INET,address))
        monkeypatch.setattr(provider,"_tls_context",lambda:cc)
        seen=[]; errors=[]
        def peer():
            try:
                raw,_=listener.accept()
                with sc.wrap_socket(raw,server_side=True) as sock,sock.makefile("rb") as rd:
                    sock.settimeout(5)
                    first=rd.readline()
                    assert first==(b"GET /api/v1/generation?id=gen-fixture-001 HTTP/1.1\r\n" if lookup else b"POST /api/v1/chat/completions HTTP/1.1\r\n")
                    headers={}
                    while True:
                        line=rd.readline()
                        if line==b"\r\n":break
                        assert line
                        key,value=line.split(b":",1); assert key not in headers; headers[key]=value.strip()
                    assert headers[b"Authorization"]==b"Bearer "+secret
                    assert headers[b"Host"]==b"openrouter.ai"
                    seen.append(rd.read(int(headers.get(b"Content-Length",b"0"))))
                    sock.sendall(b"HTTP/1.1 302 Found\r\nLocation: https://example.invalid/steal\r\nContent-Length: 0\r\n\r\n")
            except BaseException as exc:
                errors.append(exc)
        thread=threading.Thread(target=peer,daemon=True); thread.start()
        req=provider.DirectHTTPSRequest(c)
        try:
            req.connect((socket.AF_INET,address),deadline=time.monotonic()+5)
            req.begin(deadline=time.monotonic()+5,**({"generation":"gen-fixture-001"} if lookup else {"body":b"{}"}))
            proof=req.finish()
            assert proof["tlsPeerDigest"]==digest(der) and secret.decode() not in repr(proof)
            assert proof["credentialIdentity"]==c.identity
            with pytest.raises(ManifestDenied):
                req.finish()
            resp=req.response()
            try:
                assert resp.read_head(clock=lambda:1).status==302
            finally:
                resp.close()
        finally:
            req.close(); thread.join(6)
        assert not thread.is_alive() and not errors
        assert seen==[b"" if lookup else b"{}"]


def test_reserved_provider_grant_cannot_use_generic_issuance(monkeypatch):
    """No actual provider grant, even a synthetic human approval, is consumed."""
    import base64
    from capt_runtime import commands
    from capt_runtime.aggregates import HumanApprovalAggregate, CapabilityAggregate
    from capt_runtime.errors import AuthorityViolation
    from capt_runtime.manifest_probe_authority import PROVIDER_CAPABILITY
    from capt_runtime.services import RuntimeService
    from capt_runtime.store import EventStore
    from test_human_approval_capability_binding import intent,policy,grant,meta,grant_meta
    monkeypatch.setenv("CAPT_STATE_KEY_B64",base64.b64encode(os.urandom(32)).decode())
    with closing(EventStore(":memory:")) as store:
        svc=RuntimeService(store)
        i,p,g=intent(),policy(),grant()
        cap=PROVIDER_CAPABILITY
        scope={"kind":"network","hosts":["openrouter.ai"]}
        i.update(requestedCapability=cap,scope=scope,operations=["manhattan.r0.provider"],capabilityMaxUses=99)
        p.update(requestedScope=scope,requestedOperations=i["operations"])
        g.update(capabilityId=cap,scope=scope,operations=i["operations"],maxUses=99)
        svc.create_mission_with_approval(i,meta("create-provider","human","captain"))
        svc.submit_human_approval_decision({"schemaVersion":"1.0.0","requestId":i["requestId"],
            "decision":"approve","operatorId":"captain","decidedAt":"2026-09-28T03:00:05Z",
            "note":"Synthetic refusal witness","idempotencyKey":"fixture-approval",
            "correlationId":i["correlationId"],"sessionId":"fixture-session"},
            meta("decide-provider","human","captain"),now="2026-09-28T03:00:05Z")
        svc.evaluate_policy(p,meta("policy-provider","governance_kernel","gov-1"))
        head=store.head_sequence()
        with pytest.raises(AuthorityViolation,match="MANHATTAN_PROVIDER_GRANT_NOT_ENABLED"):
            svc.issue_grant_from_human_approval(i["requestId"],g,grant_meta("provider-grant",g,"fixture-use"),use_id="fixture-use")
        with pytest.raises(AuthorityViolation,match="MANHATTAN_PROVIDER_GRANT_NOT_ENABLED"):
            svc.issue_grant(g,meta("generic-provider","governance_kernel","gov-1"))
        assert store.head_sequence()==head
        assert store.require_state(HumanApprovalAggregate.stream_id(i["requestId"]))["state"]=="approved"
        assert store.load_state(CapabilityAggregate.stream_id(g["grantId"])) is None


def test_private_registry_is_name_unique_and_rotation_does_not_rebind(credential):
    root,path,secret,c=credential
    opts=dict(account_id="fixture",credential_name="fixture-name")
    name=provider.register_service_credential(root,**opts)
    assert name==digest(b"fixture-name") and name!=digest(secret)
    assert provider.open_registered_service_credential(root,expected_identity=name,**opts)==c
    # Even the same bytes cannot re-register an existing name.
    with pytest.raises(ManifestDenied,match="PROVIDER_CREDENTIAL_NAME_USED"):
        provider.register_service_credential(root,**opts)
    other=root/"provider-second.key"; other.write_bytes(secret); other.chmod(0o600)
    with pytest.raises(ManifestDenied,match="PROVIDER_CREDENTIAL_NAME_USED"):
        provider.register_service_credential(root,account_id="second",credential_name="fixture-name")
    with pytest.raises(ManifestDenied,match="PROVIDER_CREDENTIAL_BINDING"):
        provider.open_registered_service_credential(root,account_id="second",credential_name="fixture-name",expected_identity=name)
    new=b"synthetic-rotated-"+os.urandom(32).hex().encode()
    path.write_bytes(new)
    with pytest.raises(ManifestDenied,match="PROVIDER_CREDENTIAL_BINDING"):
        provider.open_registered_service_credential(root,expected_identity=name,**opts)
    with pytest.raises(ManifestDenied,match="PROVIDER_CREDENTIAL_NAME_USED"):
        provider.register_service_credential(root,**opts)
    next_name=provider.register_service_credential(root,account_id="fixture",credential_name="next-name")
    assert next_name==digest(b"next-name") and next_name!=name
    assert provider.open_registered_service_credential(root,account_id="fixture",credential_name="next-name",expected_identity=next_name).secret==new
    bind=root/("binding-"+next_name.removeprefix("sha256:")+".json")
    bind.chmod(0o600)
    with pytest.raises(ManifestDenied,match="PROVIDER_CREDENTIAL_FILE"):
        provider.open_registered_service_credential(root,account_id="fixture",credential_name="next-name",expected_identity=next_name)
