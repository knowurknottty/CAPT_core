"""Bounded HTTP/1.x response reader for isolated AF_UNIX socket pairs.

Real HTTP framing via stdlib HTTPResponse, no DNS, TCP, TLS, provider key,
request retry, redirect or network connect. Actual source of status and
headers is the connected local peer. This is a scratch transport component,
not an installed CAPT dispatch route.
"""
from __future__ import annotations

import http.client
import io
import re
import socket
import time

from .manifest_execution_contract import _require
from .provider_http_evidence import ERROR_BODY_LIMIT, HEADER_BYTES_LIMIT, capture_head
from .offline_probe_sse import CHUNK_LIMIT


class HTTPDeadline(TimeoutError):
    pass


class _BoundedRaw(io.RawIOBase):
    def __init__(self, sock, deadline):
        super().__init__()
        self.sock = sock
        self.deadline = deadline
        self.head_remaining = HEADER_BYTES_LIMIT

    def readable(self):
        return True

    def readinto(self, buffer):
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise HTTPDeadline()
        if self.head_remaining is not None:
            # Bound actual ingress during header parsing, not only the
            # post-parse projection. Bytes read ahead count conservatively.
            _require(self.head_remaining > 0, "HTTP_HEAD_WIRE_BOUND")
            buffer = memoryview(buffer)[:self.head_remaining]
        self.sock.settimeout(left)
        try:
            count = self.sock.recv_into(buffer)
        except socket.timeout as exc:
            raise HTTPDeadline() from exc
        if time.monotonic() >= self.deadline:
            raise HTTPDeadline()
        if self.head_remaining is not None:
            self.head_remaining -= count
        return count


class _Source:
    """HTTPResponse's makefile adapter; one bounded reader, one connection."""
    def __init__(self, raw):
        self.raw = raw

    def makefile(self, mode):
        _require(mode == "rb", "HTTP_READ_MODE")
        return io.BufferedReader(self.raw, buffer_size=8192)


class OfflineHTTPResponse:
    def __init__(self, sock, *, deadline):
        _require(type(sock) is socket.socket and sock.family == socket.AF_UNIX
                 and sock.type == socket.SOCK_STREAM, "HTTP_OFFLINE_ONLY")
        # A peer may already have closed after writing buffered response
        # bytes. getpeername() is then unreliable on macOS. An unconnected
        # socket fails at recv; this constructor cannot connect.
        _require(deadline > time.monotonic(), "HTTP_DEADLINE")
        self.sock = sock
        self.raw = _BoundedRaw(sock, deadline)
        self.response = http.client.HTTPResponse(_Source(self.raw), method="POST")
        self.head = None
        self.observed_head = None
        self.head_attempted = False
        self.closed = False
        self.chunked = False
        self.chunk_remaining = None
        self.body_done = False

    def read_head(self, *, clock):
        _require(not self.closed and not self.head_attempted, "HTTP_HEAD_STATE")
        self.head_attempted = True
        self.response.begin()
        if time.monotonic() >= self.raw.deadline:
            raise HTTPDeadline()
        _require(not self.response.headers.defects, "HTTP_HEADER_SYNTAX")
        headers = self.response.getheaders()
        head = capture_head(self.response.status, headers, clock())
        # Preserve a genuine, syntactically valid generation header even
        # when later framing validation fails. It cannot authorize a read.
        self.observed_head = head
        self.raw.head_remaining = None
        # No transfer ambiguity or compression bypass. Content-Length and
        # Transfer-Encoding may not coexist; unknown codings fail closed.
        lengths = [v.strip() for k, v in headers if k.lower() == "content-length"]
        transfers = [v.strip().lower() for k, v in headers if k.lower() == "transfer-encoding"]
        encodings = [v.strip().lower() for k, v in headers if k.lower() == "content-encoding"]
        _require(len(lengths) <= 1 and len(transfers) <= 1 and len(encodings) <= 1
                 and not (lengths and transfers)
                 and (not lengths or (lengths[0].isascii() and lengths[0].isdigit()
                                      and len(lengths[0]) <= 16))
                 and (not transfers or transfers == ["chunked"])
                 and (not encodings or encodings == ["identity"]), "HTTP_FRAMING")
        self.chunked = bool(transfers)
        self.head = head
        return head

    def _read_chunked(self, limit):
        # The stdlib HTTPResponse chunk decoder discards delimiter bytes
        # without checking their value. Verify framing explicitly before
        # accepting a complete error body as zero-generation evidence.
        fp = self.response.fp
        if self.body_done:
            return b""
        if self.chunk_remaining == 0:
            _require(fp.read(2) == b"\r\n", "HTTP_CHUNK_DELIMITER")
            self.chunk_remaining = None
        if self.chunk_remaining is None:
            line = fp.readline(128)
            _require(re.fullmatch(rb"[0-9a-fA-F]{1,16}\r\n", line) is not None,
                     "HTTP_CHUNK_SIZE")
            self.chunk_remaining = int(line[:-2], 16)
            if self.chunk_remaining == 0:
                # Trailers/extensions are not supported in this narrow
                # scratch lane; reject rather than silently accepting them.
                _require(fp.read(2) == b"\r\n", "HTTP_CHUNK_TRAILER")
                self.body_done = True
                return b""
        data = fp.read1(min(limit, self.chunk_remaining))
        _require(bool(data), "HTTP_TRUNCATED")
        self.chunk_remaining -= len(data)
        return data

    def read_chunk(self, limit=CHUNK_LIMIT):
        """One bounded transfer-decoded body read; empty means actual EOF."""
        _require(not self.closed and self.head is not None
                 and type(limit) is int and 0 < limit <= CHUNK_LIMIT, "HTTP_READ_STATE")
        if time.monotonic() >= self.raw.deadline:
            raise HTTPDeadline()
        data = self._read_chunked(limit) if self.chunked else self.response.read1(limit)
        # http.client can return empty on premature EOF for fixed length.
        if not data:
            _require(self.response.length in (None, 0), "HTTP_TRUNCATED")
        return data

    def read_error(self):
        """Capture bounded bytes plus whether the HTTP body was fully framed.

        Incomplete reads, deadlines and bound overflow are never zero proof.
        Previously received complete fragments remain available to the caller.
        """
        _require(self.head is not None and 400 <= self.head.status <= 599, "HTTP_ERROR_STATE")
        data = bytearray()
        try:
            while len(data) <= ERROR_BODY_LIMIT:
                chunk = self.read_chunk(min(CHUNK_LIMIT, ERROR_BODY_LIMIT + 1 - len(data)))
                if not chunk:
                    return bytes(data), True
                data.extend(chunk)
        except http.client.IncompleteRead as exc:
            data.extend(exc.partial[:max(0, ERROR_BODY_LIMIT - len(data))])
        except (OSError, http.client.HTTPException, ValueError):
            pass
        return bytes(data[:ERROR_BODY_LIMIT]), False

    def close(self):
        if not self.closed:
            self.closed = True
            try:
                self.response.close()
            finally:
                self.sock.close()
