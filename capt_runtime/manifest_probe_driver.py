"""Unprivileged R0 IPC client. Stdlib only: no ledger, approval or provider API.

A client timeout is not a cancellation or permission to retry a send. Query
the receipt using the same two IDs. This interface cannot create authority.
"""
from __future__ import annotations

import json
import socket
import struct
import time

REQUEST_LIMIT = 4096
RESPONSE_LIMIT = 65536


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("R0_IPC_DUPLICATE_FIELD")
        result[key] = value
    return result


def read_frame(conn, limit, deadline):
    def exact(n):
        data = bytearray()
        while len(data) < n:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("R0_IPC_DEADLINE")
            conn.settimeout(left)
            part = conn.recv(n - len(data))
            if not part:
                raise EOFError("R0_IPC_TRUNCATED")
            data.extend(part)
        return bytes(data)
    size = struct.unpack("!I", exact(4))[0]
    if not 0 < size <= limit:
        raise ValueError("R0_IPC_FRAME_LIMIT")
    return json.loads(exact(size).decode("utf-8"), object_pairs_hook=_unique,
                      parse_constant=lambda _: (_ for _ in ()).throw(ValueError("R0_IPC_NONFINITE")))


def write_frame(conn, obj, limit, deadline):
    raw = json.dumps(obj, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if not 0 < len(raw) <= limit:
        raise ValueError("R0_IPC_FRAME_LIMIT")
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("R0_IPC_DEADLINE")
    conn.settimeout(left)
    conn.sendall(struct.pack("!I", len(raw)) + raw)


def exchange(conn, payload, deadline):
    """One frame attempt and one reply; never retransmit a possible send.

    A server rejecting the peer before reading may write a denial and close
    before our sendall. Recover only an explicit denial already on that same
    connection; never infer acceptance or cancellation from a write error.
    """
    try:
        write_frame(conn,payload,REQUEST_LIMIT,deadline)
    except (BrokenPipeError,ConnectionResetError) as failure:
        try:
            reply=read_frame(conn,RESPONSE_LIMIT,deadline)
        except (OSError,EOFError,ValueError):
            raise failure
        if type(reply) is dict and reply.get("status")=="denied":
            return reply
        raise failure
    return read_frame(conn,RESPONSE_LIMIT,deadline)


def request(socket_path, op, grant_id, call_id, *, timeout=120.0):
    """Exactly one request on an AF_UNIX socket; never retry automatically."""
    if op not in {"run_probe", "run_burst", "receipt"} or not 0 < timeout <= 86400:
        raise ValueError("R0_IPC_CLIENT_ARGUMENT")
    deadline = time.monotonic() + timeout
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(timeout)
        conn.connect(str(socket_path))
        return exchange(conn,{"op":op,"grantId":grant_id,"callId":call_id},deadline)
