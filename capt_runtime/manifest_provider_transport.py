"""Fixed-domain HTTPS components for a future provider-authorized R0 lane.

Not reachable through any existing grant, IPC, credential discovery or live
service. A provider-specific RuntimeService must own the credential and
connection and check a separate exact approval before sending.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import http.client
import ipaddress
import json
import math
import os
from pathlib import Path
import queue
import re
import socket
import ssl
import stat
import threading
import time
from urllib.parse import quote

from .manifest_execution_contract import ManifestDenied, _require, digest
from .offline_probe_http import REQUEST_LIMIT, SEND_SECONDS, HTTPDeadline, OfflineHTTPResponse, _BoundedRaw, _Source
from .provider_http_evidence import GENERATION_ID

HOST = "openrouter.ai"
PORT = 443
_KEY = re.compile(rb"[A-Za-z0-9_-]{32,512}")
_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}")


@dataclass(frozen=True, repr=False)
class _Credential:
    account_id: str
    identity: str
    secret: bytes = field(repr=False)
    _secret_digest: str = field(repr=False)

    def __repr__(self):
        return "<CAPT provider credential redacted>"


def _credential_dir(root):
    root=Path(root)
    _require(root.is_absolute() and root.resolve(strict=True)==root and os.geteuid()!=0
             and os.getuid()==os.geteuid(),"PROVIDER_CREDENTIAL_ROOT")
    fd=os.open(root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:
        st=os.fstat(fd)
        _require(stat.S_ISDIR(st.st_mode) and st.st_uid==os.geteuid() and not (st.st_mode & 0o077),
                 "PROVIDER_CREDENTIAL_ROOT")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _private_bytes(dirfd,name,*,minimum,maximum,readonly=False):
    fd=os.open(name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=dirfd)
    try:
        st=os.fstat(fd)
        _require(stat.S_ISREG(st.st_mode) and st.st_uid==os.geteuid() and st.st_nlink==1
                 and not (st.st_mode & (0o277 if readonly else 0o077))
                 and minimum<=st.st_size<=maximum,"PROVIDER_CREDENTIAL_FILE")
        data=os.read(fd,maximum+1)
        _require(len(data)==st.st_size,"PROVIDER_CREDENTIAL_FILE")
        return data
    finally:
        os.close(fd)


def _binding_ids(account_id,credential_name):
    _require(type(account_id) is str and _ID.fullmatch(account_id) is not None
             and type(credential_name) is str and _ID.fullmatch(credential_name) is not None,
             "PROVIDER_CREDENTIAL_BINDING")
    identity=digest(credential_name.encode())
    return identity,"binding-"+identity.removeprefix("sha256:")+".json"


def _key_bytes(dirfd,account_id):
    data=_private_bytes(dirfd,"provider-"+account_id+".key",minimum=32,maximum=512)
    _require(_KEY.fullmatch(data) is not None,"PROVIDER_CREDENTIAL_BINDING")
    return data


def open_service_credential(root, *, account_id, credential_name, expected_identity, private_secret_digest):
    """Low-level exact private pin check; never create or discover credentials."""
    identity,_=_binding_ids(account_id,credential_name)
    _require(identity==expected_identity and type(private_secret_digest) is str
             and re.fullmatch(r"sha256:[0-9a-f]{64}",private_secret_digest),"PROVIDER_CREDENTIAL_BINDING")
    dirfd=_credential_dir(root)
    try:
        data=_key_bytes(dirfd,account_id)
        _require(digest(data)==private_secret_digest,"PROVIDER_CREDENTIAL_BINDING")
    finally:
        os.close(dirfd)
    return _Credential(account_id,identity,data,private_secret_digest)


def register_service_credential(root,*,account_id,credential_name):
    """Trusted provisioning only: append a write-once private name binding.

    Never invoked by attach, dispatch, IPC or startup. The caller must already
    have operator authorization for provisioning and host/account attestation.
    A crash leaving a partial file poisons that name rather than permitting
    reuse. The returned identity is ONLY the nonsecret name hash.
    """
    identity,path=_binding_ids(account_id,credential_name)
    dirfd=_credential_dir(root)
    try:
        data=_key_bytes(dirfd,account_id)
        record=json.dumps({"schema":"capt.provider.credential.v1","account":account_id,
                           "name":credential_name,"privateDigest":digest(data)},
                          sort_keys=True,separators=(",",":")).encode()
        try:
            fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o400,dir_fd=dirfd)
        except FileExistsError as exc:
            raise ManifestDenied("PROVIDER_CREDENTIAL_NAME_USED") from exc
        try:
            view=memoryview(record)
            while view:
                n=os.write(fd,view)
                _require(n>0,"PROVIDER_CREDENTIAL_REGISTRY_WRITE")
                view=view[n:]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.fsync(dirfd)
        return identity
    finally:
        os.close(dirfd)


def open_registered_service_credential(root,*,account_id,credential_name,expected_identity):
    """Read private immutable-by-protocol name/account/key-digest record.

    The dedicated service-owned root is a trust prerequisite, not protection
    against arbitrary privileged modification of that directory.
    """
    identity,path=_binding_ids(account_id,credential_name)
    _require(identity==expected_identity,"PROVIDER_CREDENTIAL_BINDING")
    dirfd=_credential_dir(root)
    try:
        raw=_private_bytes(dirfd,path,minimum=1,maximum=1024,readonly=True)
        try:
            record=json.loads(raw)
            canonical=json.dumps(record,sort_keys=True,separators=(",",":")).encode()
        except (ValueError,TypeError,UnicodeError) as exc:
            raise ManifestDenied("PROVIDER_CREDENTIAL_REGISTRY") from exc
        _require(type(record) is dict and set(record)=={"schema","account","name","privateDigest"}
                 and raw==canonical and record["schema"]=="capt.provider.credential.v1"
                 and record["account"]==account_id and record["name"]==credential_name
                 and type(record["privateDigest"]) is str
                 and re.fullmatch(r"sha256:[0-9a-f]{64}",record["privateDigest"]),
                 "PROVIDER_CREDENTIAL_BINDING")
        data=_key_bytes(dirfd,account_id)
        _require(digest(data)==record["privateDigest"],"PROVIDER_CREDENTIAL_BINDING")
        return _Credential(account_id,identity,data,record["privateDigest"])
    finally:
        os.close(dirfd)


def _left(deadline):
    _require(type(deadline) in {int,float} and math.isfinite(deadline),"PROVIDER_DEADLINE")
    left=deadline-time.monotonic()
    if left<=0:
        raise HTTPDeadline()
    return left


def _public_address(family,address):
    if family not in {socket.AF_INET,socket.AF_INET6} or type(address) is not tuple:
        return False
    if len(address)!=(2 if family==socket.AF_INET else 4) or address[1]!=PORT:
        return False
    try:
        ip=ipaddress.ip_address(address[0])
    except ValueError:
        return False
    return (ip.version==(4 if family==socket.AF_INET else 6) and ip.is_global
            and not ip.is_multicast and not ip.is_reserved
            and (family!=socket.AF_INET6 or address[2:]==(0,0)))


def resolve_fixed_host(*, deadline):
    """Bound one DNS observation; a late resolver can never connect or send."""
    _left(deadline)
    result=queue.Queue(maxsize=1)
    def resolve():
        try:
            result.put(socket.getaddrinfo(HOST,PORT,type=socket.SOCK_STREAM,proto=socket.IPPROTO_TCP))
        except Exception:
            result.put(None)
    threading.Thread(target=resolve,daemon=True,name="capt-provider-dns").start()
    try:
        values=result.get(timeout=_left(deadline))
    except queue.Empty as exc:
        raise HTTPDeadline() from exc
    _left(deadline)
    _require(values is not None,"PROVIDER_DNS_FAILURE")
    for family,kind,proto,_,address in values:
        if kind==socket.SOCK_STREAM and proto==socket.IPPROTO_TCP and _public_address(family,address):
            return family,address
    raise ManifestDenied("PROVIDER_DNS_NO_GLOBAL_ADDRESS")


def _tls_context():
    # Avoid automatic key logging and externally overridden CA path.
    _require(not any(name in os.environ for name in ("SSLKEYLOGFILE","SSL_CERT_FILE","SSL_CERT_DIR")),
             "PROVIDER_TLS_ENVIRONMENT")
    context=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version=ssl.TLSVersion.TLSv1_2
    context.load_default_certs(ssl.Purpose.SERVER_AUTH)
    context.set_alpn_protocols(["http/1.1"])
    return context


def provider_request_header(size):
    _require(type(size) is int and 0<size<=REQUEST_LIMIT,"HTTP_REQUEST_BOUND")
    return (b"POST /api/v1/chat/completions HTTP/1.1\r\nHost: openrouter.ai\r\n"
            b"Content-Type: application/json\r\nAccept: text/event-stream\r\n"
            b"Content-Length: "+str(size).encode("ascii")+b"\r\n"
            b"Accept-Encoding: identity\r\nConnection: close\r\n")


def provider_lookup_header(generation):
    _require(type(generation) is str and GENERATION_ID.fullmatch(generation) is not None,
             "PROVIDER_GENERATION")
    return (b"GET /api/v1/generation?id="+quote(generation,safe="").encode("ascii")+
            b" HTTP/1.1\r\nHost: openrouter.ai\r\nAccept: application/json\r\n"
            b"Accept-Encoding: identity\r\nConnection: close\r\n")


def _request_frame(credential, *, body=None, generation=None):
    _require(type(credential) is _Credential and _KEY.fullmatch(credential.secret) is not None
             and digest(credential.secret)==credential._secret_digest,"PROVIDER_CREDENTIAL_BINDING")
    _require((body is None)!=(generation is None),"PROVIDER_REQUEST_KIND")
    if body is not None:
        _require(type(body) is bytes and 0<len(body)<=REQUEST_LIMIT,"HTTP_REQUEST_BOUND")
        public=provider_request_header(len(body))
        payload=body
    else:
        public=provider_lookup_header(generation)
        payload=b""
    return public,public+b"Authorization: Bearer "+credential.secret+b"\r\n\r\n"+payload


class DirectHTTPSRequest:
    """One connection and one request. No proxy, redirect, retry or fallback.

    The service must resolve once for an admitted burst and hold the exact
    grant send fence across begin. This class is not independently authority.
    """
    def __init__(self, credential):
        _require(type(credential) is _Credential,"PROVIDER_CREDENTIAL_BINDING")
        self._credential=credential
        self._sock=self._peer=self._frame=self._proof=None
        self._offset=0
        self._lookup_start=self._lookup_observation=None
        self._deadline=self._send_deadline=None
        self._connected_mono=None
        self.started=self.closed=self.finished=self.response_taken=False
        self._connect_attempted=self._finish_attempted=False

    def connect(self, resolution, *, deadline):
        _require(not self.closed and not self.started and not self._connect_attempted and self._sock is None,"PROVIDER_CONNECT_STATE")
        self._connect_attempted=True
        family,address=resolution
        _require(_public_address(family,address),"PROVIDER_ADDRESS")
        _left(deadline)
        deadline=min(deadline,time.monotonic()+10)
        context=_tls_context()
        raw=socket.socket(family,socket.SOCK_STREAM,socket.IPPROTO_TCP)
        try:
            raw.settimeout(_left(deadline))
            raw.connect(address)
            sock=context.wrap_socket(raw,server_hostname=HOST,do_handshake_on_connect=False)
            self._sock=sock
            sock.settimeout(_left(deadline))
            sock.do_handshake()
            _left(deadline)
            cert=sock.getpeercert(binary_form=True)
            version=sock.version()
            _require(bool(cert) and version in {"TLSv1.2","TLSv1.3"} and sock.server_hostname==HOST
                     and sock.context.check_hostname and sock.context.verify_mode==ssl.CERT_REQUIRED
                     and sock.selected_alpn_protocol() in {None,"http/1.1"}, "PROVIDER_TLS_PEER")
            self._peer={"tlsPeerDigest":digest(cert),"tlsVersion":version,"tlsHost":HOST}
            self._connected_mono=time.monotonic()
        except BaseException:
            raw.close()
            self.close()
            raise

    def begin(self, *, deadline, body=None, generation=None):
        _require(self._peer is not None and not self.closed and not self.started,"PROVIDER_SEND_STATE")
        public,self._frame=_request_frame(self._credential,body=body,generation=generation)
        _left(deadline)
        self._deadline=deadline
        self._send_deadline=min(deadline,time.monotonic()+SEND_SECONDS)
        self._proof={**self._peer,"accountIdentity":self._credential.account_id,
                     "credentialIdentity":self._credential.identity,"publicHeaderDigest":digest(public),
                     "requestDigest":digest(body) if body is not None else digest(generation.encode()),
                     "requestBytes":len(body) if body is not None else 0}
        if body is not None and self._connected_mono is not None:
            self._proof["connectedToSendMs"]=max(0,int((time.monotonic()-self._connected_mono)*1000))
        self._sock.setblocking(False)
        self.started=True
        try:
            self._offset=self._sock.send(self._frame)
        except (BlockingIOError,ssl.SSLWantReadError,ssl.SSLWantWriteError):
            self._offset=0

    def finish(self):
        _require(self.started and not self.closed and not self.finished and not self._finish_attempted,"PROVIDER_SEND_STATE")
        self._finish_attempted=True
        self._sock.settimeout(_left(self._send_deadline))
        if self._offset<len(self._frame):
            self._sock.sendall(memoryview(self._frame)[self._offset:])
        _left(self._send_deadline)
        self._frame=None
        self.finished=True
        return dict(self._proof)

    def response(self):
        _require(self.finished and not self.closed and not self.response_taken,"PROVIDER_RESPONSE_STATE")
        self.response_taken=True
        return _ProviderHTTPResponse(self._sock,deadline=self._deadline)

    def close(self):
        if not self.closed:
            self.closed=True
            self._frame=None
            if self._sock is not None:
                self._sock.close()


class _ProviderHTTPResponse(OfflineHTTPResponse):
    """Reuse bounded HTTP reader without widening its offline constructor."""
    def __init__(self,sock,*,deadline):
        _require(type(sock) is ssl.SSLSocket and sock.family in {socket.AF_INET,socket.AF_INET6}
                 and sock.server_hostname==HOST and sock.version() in {"TLSv1.2","TLSv1.3"}
                 and sock.context.check_hostname and sock.context.verify_mode==ssl.CERT_REQUIRED
                 and bool(sock.getpeercert(binary_form=True)),"PROVIDER_TLS_PEER")
        _left(deadline)
        self.sock=sock
        self.raw=_BoundedRaw(sock,deadline)
        self.response=http.client.HTTPResponse(_Source(self.raw),method="POST")
        self.head=self.observed_head=None
        self.head_attempted=self.closed=self.chunked=self.body_done=False
        self.chunk_remaining=None
