"""Offline-only, narrow R0 CAPT/driver seam.

The trusted CAPT host calls this module; the study driver calls only the
stdlib client. No authority, body, endpoint, key, clock or adapter can be
supplied by an IPC peer. Distinct Unix identities and deployment permissions
are prerequisites, not effects of Python code. No installation is performed.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
import socket
import stat
import time
from types import MappingProxyType
import uuid

from .aggregates.offline_probe import STREAM, project
from .manifest_execution_contract import ManifestDenied, _require, _string, digest
from .manifest_probe_authority import manifest_bytes
from .manifest_probe_driver import REQUEST_LIMIT, RESPONSE_LIMIT, read_frame, write_frame
from .node.service import peer_uid
from .offline_probe_pipe import OfflinePipe
from .manifest_probe_runtime import close_transports
from .store import EventStore

_LOG = logging.getLogger(__name__)

# No remote transport is reachable through this interface.
DENIED = {"status": "denied", "reason": "R0_IPC_DENIED"}


def require_distinct_identity(driver_uid):
    euid = os.geteuid()
    _require(euid != 0 and os.getuid() == euid and type(driver_uid) is int
             and driver_uid > 0 and driver_uid != euid, "R0_IPC_DISTINCT_UID")


def _private_path(path, *, directory):
    path = Path(path)
    _require(path.is_absolute() and path.resolve(strict=True) == path, "R0_IPC_PATH")
    s = path.lstat()
    _require(s.st_uid == os.geteuid() and not s.st_mode & 0o077
             and (stat.S_ISDIR(s.st_mode) if directory else stat.S_ISREG(s.st_mode)),
             "R0_IPC_PRIVATE_PATH")
    return path


def open_isolated_store(state_dir, *, key_name="ledger.key"):
    """Open only a pre-provisioned scratch store with an explicit private key.

    No environment/keychain/home fallback, no implicit creation of keys or
    state directories. The host must separately attest the scratch path and
    ACLs; this helper cannot turn an arbitrary directory into a sandbox.
    """
    root = _private_path(state_dir, directory=True)
    _require(key_name == "ledger.key", "R0_IPC_KEY_NAME")
    marker = _private_path(root / "OFFLINE-MANHATTAN", directory=False)
    _require(marker.stat().st_size == len(b"manhattan-r0-offline-v1\n")
             and marker.read_bytes() == b"manhattan-r0-offline-v1\n", "R0_IPC_OFFLINE_MARKER")
    key_path = _private_path(root / key_name, directory=False)
    db = _private_path(root / "ledger.sqlite3", directory=False)
    for suffix in ("-wal", "-shm", "-journal"):
        side = Path(str(db) + suffix)
        if side.exists() or side.is_symlink():
            _private_path(side, directory=False)
    fd = os.open(key_path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        _require(stat.S_ISREG(st.st_mode) and st.st_uid == os.geteuid()
                 and not st.st_mode & 0o077 and st.st_size == 32, "R0_IPC_PRIVATE_KEY")
        key = os.read(fd, 33)
        _require(len(key) == 32, "R0_IPC_PRIVATE_KEY")
    finally:
        os.close(fd)
    return EventStore(str(db), explicit_state_key=key)


class ProbeCommandBoundary:
    """Trusted server-side adapter over an already attached exact manifest.

    Only probe and receipt operations exist in this revision. Burst dispatch
    must be added as one bounded operation after J14/J15 are repaired; do not
    serialize the burst by invoking individual calls.
    """
    def __init__(self, runtime, *, grant_id, actor_id, compiled_plan, transport_factory):
        self.runtime = runtime
        self.grant_id = _string(grant_id)
        self.actor = ("execution_plane", _string(actor_id))
        self.transport_factory = transport_factory
        phase = runtime.store.require_state(STREAM)["phases"][grant_id]
        m, _ = project(phase["manifestRaw"])
        _require(phase["actorId"] == actor_id and m["code_commit"] == runtime.running_commit,
                 "R0_IPC_BINDING")
        expected = manifest_bytes(compiled_plan, manifest_id=m["manifest_id"],
                                  code_commit=m["code_commit"], credential_identity=m["credential_identity"],
                                  account_identity=m["account_identity"], expires_at_epoch=m["expires_at_epoch"],
                                  max_open=m["max_open"])
        _require(expected == phase["manifestRaw"].encode(), "R0_IPC_BINDING")
        for c in compiled_plan.calls.values():
            _require(type(c.request_bytes) is bytes and digest(c.request_bytes) == c.request_hash,
                     "R0_IPC_BODY_BINDING")
        # This boundary may only be instantiated before any calls are admitted,
        # or after an exclusive startup recovery has reconciled abandoned work.
        _require(not any(a["state"] in {"reserved", "started"}
                         for p in runtime.store.require_state(STREAM)["phases"].values()
                         for a in p["attempts"].values()), "R0_IPC_RECOVERY_REQUIRED")
        self.calls = MappingProxyType(dict(compiled_plan.calls))

    def dispatch(self, request):
        """Trusted internal dispatch; never expose this method to the driver."""
        _require(type(request) is dict and set(request) == {"op", "grantId", "callId"},
                 "R0_IPC_FIELDS")
        op = request["op"]
        grant = _string(request["grantId"])
        call_id = _string(request["callId"])
        _require(grant == self.grant_id and call_id in self.calls, "R0_IPC_BINDING")
        _require(op in ("run_probe", "receipt"), "R0_IPC_OP")
        phase = self.runtime.store.require_state(STREAM)["phases"][grant]
        if op == "receipt":
            a = phase["attempts"].get(call_id)
            disposition = phase["dispositions"].get(call_id)
            return {"status": "recorded" if disposition is not None else "pending",
                    "receipt": a["receipt"] if a else None,
                    "disposition": disposition}
        c = self.calls[call_id]
        _require(c.role == "probe", "R0_IPC_BURST_NOT_ENABLED")
        # The reservation is the one-shot admission. No caller-supplied
        # command ID; disconnects and errors do not permit retry.
        command = "ipc-" + uuid.uuid4().hex
        _require(call_id not in phase["attempts"] and call_id not in phase["dispositions"],
                 "R0_IPC_ALREADY_USED")
        _require(not phase["paused"], "PROBE_STOPPED")
        # Factory construction cannot send request bytes. A construction
        # failure leaves no reservation or charge instead of stranding a call.
        transport = self.transport_factory(c)
        _require(type(transport) is OfflinePipe, "WIRE_TRANSPORT_ONLY")
        try:
            self.runtime.reserve(grant, call_id, actor=self.actor, command_id=command+"-reserve")
            receipt = self.runtime.execute_stream(grant, call_id, body=c.request_bytes,
                transport=transport, actor=self.actor, command_id=command)
            return {"status": "recorded", "receipt": receipt,
                    "disposition": receipt["ending"]}
        finally:
            close_transports((transport,))


def serve_connection(conn, boundary, *, driver_uid):
    """One authenticated kernel-peer request, no dynamic command delegation."""
    try:
        require_distinct_identity(driver_uid)
        _require(conn.family == socket.AF_UNIX and conn.type == socket.SOCK_STREAM, "R0_IPC_LOCAL_ONLY")
        # No read before peer authorization. Unknown peer identity fails closed.
        if peer_uid(conn) != driver_uid:
            result = DENIED
        else:
            try:
                req = read_frame(conn, REQUEST_LIMIT, time.monotonic()+5)
                result = boundary.dispatch(req)
            except ManifestDenied as exc:
                code = {
                    "R0_EXPIRED": "expired", "PROBE_EXPIRED": "expired",
                    "PROBE_STOPPED": "paused", "R0_STORAGE_FENCED": "paused",
                    "R0_IPC_ALREADY_USED": "already_used", "R0_ALREADY_STARTED": "already_used",
                }.get(str(exc), "not_allowed")
                result = {"status": "denied", "reason": code}
            except (ValueError, TypeError, EOFError, TimeoutError, RecursionError):
                result = DENIED
            except Exception:
                # Keep real error on trusted host; never emit secret-bearing
                # exception text or synthesize a successful receipt.
                raise
        try:
            write_frame(conn, result, RESPONSE_LIMIT, time.monotonic()+5)
        except (BrokenPipeError, ConnectionResetError):
            # The durable result remains authoritative if the caller leaves.
            _LOG.info("R0 IPC peer disconnected before receipt delivery")
    finally:
        conn.close()


def bind_listener(socket_path, *, driver_uid, socket_gid):
    """Bind a new Unix listener in an explicitly provisioned trusted directory.

    The parent must be server-owned and not writable by others. The caller
    owns teardown and must verify ACLs, ancestors and group membership during
    deployment qualification. Never unlink an existing socket or file.
    """
    require_distinct_identity(driver_uid)
    path = Path(socket_path)
    parent = path.parent
    _require(path.is_absolute() and parent.resolve(strict=True) == parent,
             "R0_IPC_SOCKET_PATH")
    s = parent.lstat()
    _require(stat.S_ISDIR(s.st_mode) and s.st_uid == os.geteuid()
             and not s.st_mode & 0o022, "R0_IPC_SOCKET_DIR")
    _require(type(socket_gid) is int and socket_gid > 0
             and socket_gid in {os.getegid(), *os.getgroups()}, "R0_IPC_SOCKET_GROUP")
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    bound = False
    try:
        listener.bind(str(path))  # atomic EADDRINUSE; no removal of existing paths
        bound = True
        os.chown(path, -1, socket_gid)
        os.chmod(path, 0o660)
        listener.listen(8)
        return listener
    except BaseException:
        listener.close()
        if bound:
            path.unlink()
        raise
