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
import ssl
import threading
import time
from collections import deque

from .manifest_execution_contract import ManifestDenied, _require
from .provider_http_evidence import ERROR_BODY_LIMIT, HEADER_BYTES_LIMIT, capture_head, GENERATION_ID
from .offline_probe_sse import CHUNK_LIMIT

BATCH_WINDOW_SECONDS = 0.02
ARRIVAL_PAUSE_SECONDS = 0.05
BACKLOG_LIMIT = 32 * 1024 * 1024
_DONE_LINE = re.compile(rb"\ndata: ?\[DONE\]")


class HTTPDeadline(TimeoutError):
    pass


class _Arrivals:
    """Takes bytes off one connection as they arrive, apart from ledger speed.

    The deadline is judged here, at arrival. Bytes that arrived in time stay
    readable afterwards, so slow durable writes can never turn a punctual
    answer into a late one. Whatever ended the stream comes after its bytes.
    """
    def __init__(self, sock, deadline):
        self.sock = sock
        self.deadline = deadline
        self.ready = threading.Condition()
        self.stopping = threading.Event()
        self.segments = deque()
        self.size = 0
        self.throttled = False
        self.end = None
        self.thread = threading.Thread(target=self._run, daemon=True, name="capt-http-arrivals")
        self.thread.start()

    def _run(self):
        try:
            while not self.stopping.is_set():
                self._receive()
                # Let small network pieces gather in the socket buffer, but
                # never pause across the deadline: what is in time counts.
                self.stopping.wait(min(ARRIVAL_PAUSE_SECONDS, self._left() / 2))
        except BaseException as exc:
            end = exc
        else:
            end = ConnectionAbortedError()
        with self.ready:
            self.end = end
            self.ready.notify_all()

    def _left(self):
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise HTTPDeadline()
        return left

    def _receive(self):
        with self.ready:
            while self.size >= BACKLOG_LIMIT and not self.stopping.is_set():
                # From here on arrival times would show CAPT's own delay.
                self.throttled = True
                self.ready.wait(self._left())
            # Only this thread adds bytes, so the room can't shrink meanwhile
            # and the backlog never holds more than BACKLOG_LIMIT.
            room = BACKLOG_LIMIT - self.size
        parts = []
        at = None
        fault = None
        try:
            self.sock.settimeout(self._left())
            while room and len(parts) < 1024:
                data = self.sock.recv(min(65536, room))
                # This thread may have been held up at any point. A receive
                # counts only if the clock, read after it, is still in time;
                # otherwise its bytes, or its end of stream, are dropped.
                now = time.monotonic()
                if now >= self.deadline:
                    raise HTTPDeadline()
                if not data:
                    raise EOFError()
                parts.append(data)
                room -= len(data)
                at = now
                self.sock.settimeout(0)
        except (BlockingIOError, ssl.SSLWantReadError):
            pass
        except socket.timeout:
            fault = HTTPDeadline()
        except OSError as exc:
            # A connection still open at the deadline has failed; a reset or
            # TLS error seen only afterwards doesn't make it a lost one.
            fault = exc if time.monotonic() < self.deadline else HTTPDeadline()
        except Exception as exc:
            fault = exc
        with self.ready:
            if parts:
                raw = b"".join(parts)
                self.segments.append((at, raw))
                self.size += len(raw)
            self.ready.notify_all()
        if fault is not None:
            raise fault

    def take(self, count, until):
        """(arrival time, bytes); None if nothing by ``until``; b"" at EOF."""
        with self.ready:
            while not self.segments:
                if self.end is not None:
                    if isinstance(self.end, EOFError):
                        return None, b""
                    raise self.end
                left = None if until is None else until - time.monotonic()
                if left is not None and left <= 0:
                    return None
                self.ready.wait(left)
            at, raw = self.segments.popleft()
            if len(raw) > count:
                self.segments.appendleft((at, raw[count:]))
                raw = raw[:count]
            self.size -= len(raw)
            self.ready.notify_all()
            return at, raw

    def stop(self):
        """Wake and end the reader before its descriptor can be reused."""
        self.stopping.set()
        with self.ready:
            self.ready.notify_all()
        try:
            # Not SSLSocket.shutdown, which would drop TLS under the reader.
            socket.socket.shutdown(self.sock, socket.SHUT_RDWR)
        except OSError:
            pass
        self.thread.join(5)


class _BoundedRaw(io.RawIOBase):
    def __init__(self, sock, deadline):
        super().__init__()
        self.arrivals = _Arrivals(sock, deadline)
        self.head_remaining = HEADER_BYTES_LIMIT
        self.poll_until = None
        self.last_arrival = None

    def readable(self):
        return True

    def readinto(self, buffer):
        if self.head_remaining is not None:
            # Bound what header parsing may take, not only the post-parse
            # projection. Bytes read ahead count conservatively.
            _require(self.head_remaining > 0, "HTTP_HEAD_WIRE_BOUND")
            buffer = memoryview(buffer)[:self.head_remaining]
        taken = self.arrivals.take(len(buffer), self.poll_until)
        if taken is None:
            # "Nothing yet" is None for BufferedReader, never EOF or a fault.
            return None
        at, raw = taken
        count = len(raw)
        memoryview(buffer)[:count] = raw
        if count:
            self.last_arrival = at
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
    batch_fault = None
    batch_tail = b"\n"
    done_seen = False

    def __init__(self, sock, *, deadline):
        _require(type(sock) in {socket.socket, ssl.SSLSocket} and sock.family == socket.AF_UNIX
                 and sock.type == socket.SOCK_STREAM, "HTTP_OFFLINE_ONLY")
        if type(sock) is ssl.SSLSocket:
            _require(sock.version() in {"TLSv1.2", "TLSv1.3"} and bool(sock.getpeercert(binary_form=True))
                     and sock.context.check_hostname and sock.context.verify_mode == ssl.CERT_REQUIRED,
                     "HTTP_TLS_PEER")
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
        data = self._read_chunked(limit) if self.chunked else self.response.read1(limit)
        # http.client can return empty on premature EOF for fixed length.
        if not data:
            _require(self.response.length in (None, 0), "HTTP_TRUNCATED")
        return data

    def _ready(self, until):
        """Whether the next body bytes start to arrive by ``until``."""
        fp = self.response.fp
        if self.body_done or fp is None:
            return False
        self.raw.poll_until = until
        try:
            ahead = fp.peek(1)
            if self.chunk_remaining == 0 and ahead[:2] == b"\r\n":
                # The delimiter of the chunk already taken isn't new data.
                fp.read(2)
                self.chunk_remaining = None
                ahead = fp.peek(1)
            return bool(ahead)
        finally:
            self.raw.poll_until = None

    def _piece(self, limit):
        data = self.read_chunk(limit)
        seen = self.batch_tail + data
        self.done_seen = self.done_seen or _DONE_LINE.search(seen) is not None
        self.batch_tail = seen[-12:]
        return data

    def received_ms(self, since):
        """Whole milliseconds from ``since`` to the newest byte handed out.

        None once a full backlog has made CAPT itself slow the network.
        """
        if self.raw.arrivals.throttled:
            return None
        return max(0, int((self.raw.last_arrival - since) * 1000))

    def read_batch(self, limit=CHUNK_LIMIT):
        """Body bytes that arrive together, so one durable write covers them.

        Waits for the first bytes like read_chunk, then takes what is already
        here or arrives within a short window. A fault after the first bytes
        is raised by the next call, once the caller has persisted these.
        A batch ends with the piece that holds [DONE]: what follows the
        answer's end is read only if the answer still isn't complete.
        """
        if self.batch_fault is not None:
            raise self.batch_fault
        data = bytearray(self._piece(limit))
        until = time.monotonic() + BATCH_WINDOW_SECONDS
        try:
            while data and not self.done_seen and len(data) < limit and self._ready(until):
                more = self._piece(limit - len(data))
                if not more:
                    break
                data.extend(more)
        except (ManifestDenied, OSError, http.client.HTTPException, ValueError) as exc:
            self.batch_fault = exc
        return bytes(data)

    def read_error(self):
        """Capture bounded bytes plus whether the HTTP body was fully framed.

        Incomplete reads, deadlines and bound overflow are never zero proof.
        Previously received complete fragments remain available to the caller.
        """
        _require(self.head is not None and 400 <= self.head.status <= 599, "HTTP_ERROR_STATE")
        return self.read_bounded_body()

    def read_bounded_body(self):
        """Bounded complete/incomplete transfer-decoded response, any status."""
        _require(self.head is not None, "HTTP_READ_STATE")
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
            self.raw.arrivals.stop()
            try:
                self.response.close()
            finally:
                self.sock.close()


# Fixed, deliberately non-resolving local fixture route. The manifest commits
# the complete JSON body (including the model/provider route); no host choice,
# credentials, TCP, proxy or redirect is available in this class.
REQUEST_LIMIT = 32 * 1024 * 1024
SEND_SECONDS = 5


def request_header(size):
    _require(type(size) is int and 0 < size <= REQUEST_LIMIT, "HTTP_REQUEST_BOUND")
    return (b"POST /api/v1/chat/completions HTTP/1.1\r\n"
            b"Host: fixture.invalid\r\nContent-Type: application/json\r\n"
            b"Accept: text/event-stream\r\nAccept-Encoding: identity\r\n"
            b"Connection: close\r\nContent-Length: "+str(size).encode("ascii")+b"\r\n\r\n")


class OfflineHTTPRequest:
    """One-shot local socketpair request writer, with independently owned peer.

    Must be created using pair(); no supplied socket, external address, key or
    request-headers interface. begin() marks possible send before the first
    nonblocking syscall. Caller holds the authoritative send fence for begin().
    Subsequent partial writes are a continuation, not a retry.
    """
    def __init__(self):
        self._sock, self._peer = socket.socketpair()
        self.started = self.closed = False
        self._frame = None
        self._offset = 0
        self._send_deadline = None
        self._response_deadline = None
        self._body_digest = None
        self._size = None
        self._finished = False
        self._proof = None
        self._response_taken = False
        self._tls = False
        self._tls_proof = None

    @classmethod
    def pair(cls):
        request = cls()
        peer, request._peer = request._peer, None
        return request, peer

    @classmethod
    def pair_tls(cls, context):
        """Real TLS over unnamed local sockets, with fixed fixture hostname.

        The caller supplies a test trust store; this is not a production trust
        anchor or credential. The other socket is the independent test server.
        """
        _require(type(context) is ssl.SSLContext and context.check_hostname
                 and context.verify_mode == ssl.CERT_REQUIRED
                 and context.minimum_version >= ssl.TLSVersion.TLSv1_2, "HTTP_TLS_CONTEXT")
        request, peer = cls.pair()
        try:
            request._sock = context.wrap_socket(request._sock, server_hostname="fixture.invalid",
                                                do_handshake_on_connect=False)
            request._tls = True
            return request, peer
        except BaseException:
            request.close()
            peer.close()
            raise

    def qualify_tls(self, *, deadline):
        from .manifest_execution_contract import digest, ManifestDenied
        _require(self._tls and not self.started and not self.closed and self._tls_proof is None,
                 "HTTP_TLS_STATE")
        left = deadline-time.monotonic()
        _require(left > 0, "HTTP_DEADLINE")
        self._sock.settimeout(left)
        try:
            self._sock.do_handshake()
            peer = self._sock.getpeercert(binary_form=True)
            version = self._sock.version()
        except (OSError, ValueError) as exc:
            raise ManifestDenied("HTTP_TLS_HANDSHAKE") from exc
        _require(time.monotonic() < deadline and peer and version in {"TLSv1.2", "TLSv1.3"}
                 and self._sock.context.check_hostname and self._sock.context.verify_mode == ssl.CERT_REQUIRED,
                 "HTTP_TLS_PEER")
        self._tls_proof = {"tlsPeerDigest": digest(peer), "tlsVersion": version, "tlsHost": "fixture.invalid"}

    def begin(self, body, *, deadline):
        from .manifest_execution_contract import digest
        _require(self._peer is None and not self.started and not self.closed, "HTTP_REQUEST_STATE")
        _require(type(body) is bytes, "R0_REQUEST_BYTES")
        _require(not self._tls or self._tls_proof is not None, "HTTP_TLS_STATE")
        prefix = request_header(len(body))
        _require(deadline > time.monotonic(), "HTTP_DEADLINE")
        self._body_digest, self._size = digest(body), len(body)
        self._begin_frame(prefix+body, deadline=deadline)

    def _begin_frame(self, frame, *, deadline):
        self._frame = frame
        self._response_deadline = deadline
        self._send_deadline = min(deadline, time.monotonic()+SEND_SECONDS)
        self._sock.setblocking(False)
        self.started = True
        # Once attempted, never assert no-send, even if send raises.
        try:
            self._offset = self._sock.send(self._frame)
        except (BlockingIOError, ssl.SSLWantReadError, ssl.SSLWantWriteError):
            self._offset = 0

    def _finish_frame(self):
        _require(self.started and not self.closed and not self._finished
                 and self._frame is not None, "HTTP_REQUEST_STATE")
        remain = self._send_deadline - time.monotonic()
        if remain <= 0:
            raise HTTPDeadline()
        self._sock.settimeout(remain)
        try:
            if self._offset < len(self._frame):
                self._sock.sendall(memoryview(self._frame)[self._offset:])
        except socket.timeout as exc:
            raise HTTPDeadline() from exc
        if time.monotonic() >= self._send_deadline:
            raise HTTPDeadline()
        self._finished = True

    def finish(self):
        from .manifest_execution_contract import digest
        self._finish_frame()
        proof = {"requestDigest": self._body_digest, "requestBytes": self._size,
                 "headerDigest": digest(request_header(self._size)), "frameDigest": digest(self._frame),
                 **(self._tls_proof or {})}
        self._frame = None
        self._proof = proof
        return dict(proof)

    def response(self):
        _require(self._finished and not self.closed and not self._response_taken, "HTTP_REQUEST_NOT_COMPLETE")
        self._response_taken = True
        return OfflineHTTPResponse(self._sock, deadline=self._response_deadline)

    def close(self):
        if not self.closed:
            self.closed = True
            self._frame = None
            try:
                self._sock.close()
            finally:
                if self._peer is not None:
                    self._peer.close()
                    self._peer = None


def lookup_frame(generation):
    _require(type(generation) is str and GENERATION_ID.fullmatch(generation) is not None,
             "HTTP_GENERATION_ID")
    return (b"GET /api/v1/generation?id="+generation.encode("ascii")+b" HTTP/1.1\r\n"
            b"Host: fixture.invalid\r\nAccept: application/json\r\nAccept-Encoding: identity\r\n"
            b"Connection: close\r\n\r\n")


class OfflineGenerationLookup(OfflineHTTPRequest):
    """One read-only local HTTPS query. No arbitrary ID/route at runtime.

    The runtime chooses the ID from its persisted wait, not from a driver.
    POST entry points require the original exact class and cannot use this.
    """
    def begin(self, body, *, deadline):
        _require(False, "HTTP_LOOKUP_ONLY")

    def begin_lookup(self, generation, *, deadline):
        _require(not self.started and not self.closed and self._tls and self._tls_proof is not None
                 and deadline > time.monotonic(), "HTTP_LOOKUP_STATE")
        self._begin_frame(lookup_frame(generation), deadline=deadline)

    def finish(self):
        self._finish_frame()
        self._frame = None
