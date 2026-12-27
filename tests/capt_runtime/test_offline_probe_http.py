"""Actual HTTP response framing on connected local socket pairs, no TCP."""
from contextlib import contextmanager
import socket
import threading
import time

import pytest

from capt_runtime.manifest_execution_contract import ManifestDenied
from capt_runtime.offline_probe_http import OfflineHTTPResponse, HTTPDeadline
from capt_runtime.provider_http_evidence import observe_error, ERROR_BODY_LIMIT

BODY = b'{"error":{"code":200,"message":"Too many requests"}}'


@contextmanager
def reader(raw, *, deadline=2.0):
    left, right = socket.socketpair()
    def send():
        with right:
            try:
                right.sendall(raw)
            except OSError:
                pass
    worker = threading.Thread(target=send)
    worker.start()
    result = OfflineHTTPResponse(left, deadline=time.monotonic() + deadline)
    try:
        yield result
    finally:
        result.close()
        worker.join(timeout=2)
        assert not worker.is_alive()


def response(status, body, *, headers=b"", length=True):
    return (f"HTTP/1.1 {status} Fixture\r\n".encode() + headers
            + (f"Content-Length: {len(body)}\r\n".encode() if length else b"")
            + b"\r\n" + body)


def test_actual_status_and_header_not_body_code():
    with reader(response(429, BODY, headers=b"X-Generation-Id: gen-abc\r\n")) as stream:
        head = stream.read_head(clock=lambda: 1000)
        raw, complete = stream.read_error()
        assert head.status == 429 and head.generation_id == "gen-abc"
        assert complete and raw == BODY
        state = observe_error(head, raw, observed_epoch=1001, body_complete=complete, output_observed=False)
        assert state.ending == "reissue_exhausted"


def test_actual_200_body_error_still_not_proof():
    sse = b"data: " + BODY.replace(b'"code":200', b'"code":429') + b"\n\n"
    with reader(response(200, sse, headers=b"X-Generation-Id: gen-abc\r\nContent-Type: text/event-stream\r\n")) as stream:
        head = stream.read_head(clock=lambda: 1000)
        assembled = bytearray()
        while chunk := stream.read_chunk(7):
            assembled.extend(chunk)
        assert bytes(assembled) == sse
        state = observe_error(head, bytes(assembled)[6:-2], observed_epoch=1001,
                              body_complete=True, output_observed=False)
        assert state.waiting_for_record


def test_actual_chunked_error_body():
    data = b"".join(f"{len(part):x}\r\n".encode()+part+b"\r\n" for part in (BODY[:7], BODY[7:])) + b"0\r\n\r\n"
    with reader(response(403, data, length=False, headers=b"Transfer-Encoding: chunked\r\n")) as stream:
        assert stream.read_head(clock=lambda: 1000).status == 403
        assert stream.read_error() == (BODY, True)


@pytest.mark.parametrize("head,body", [
    (b"Content-Length: 999\r\n", BODY),
    (b"Transfer-Encoding: chunked\r\n", b"100\r\n" + BODY),
])
def test_truncated_body_never_zero_proof(head, body):
    with reader(response(429, body, length=False, headers=head)) as stream:
        h = stream.read_head(clock=lambda: 1000)
        raw, complete = stream.read_error()
        assert not complete
        assert observe_error(h, raw, observed_epoch=1001, body_complete=complete, output_observed=False).ending is None


@pytest.mark.parametrize("headers", [
    b"X-Generation-Id: gen-abc\r\nx-generation-id: gen-def\r\n",
    b"Content-Length: 4\r\nContent-Length: 5\r\n",
    b"Content-Length: 1\r\nTransfer-Encoding: chunked\r\n",
    b"Transfer-Encoding: gzip\r\n",
    b"Content-Encoding: gzip\r\n",
])
def test_ambiguous_or_unsupported_framing_rejected(headers):
    with reader(response(429, BODY, length=False, headers=headers)) as stream:
        with pytest.raises(ManifestDenied):
            stream.read_head(clock=lambda: 1000)


def test_error_body_bound():
    with reader(response(429, b"x" * (ERROR_BODY_LIMIT + 10))) as stream:
        stream.read_head(clock=lambda: 1000)
        data, complete = stream.read_error()
        assert len(data) == ERROR_BODY_LIMIT and not complete


def test_absolute_deadline_on_dripped_header():
    a, b = socket.socketpair()
    stopped = threading.Event()
    def drip():
        with b:
            for ch in b"HTTP/1.1 429 Fixture\r\n":
                if stopped.wait(0.025):
                    break
                try:
                    b.sendall(bytes([ch]))
                except OSError:
                    break
    worker = threading.Thread(target=drip)
    worker.start()
    start = time.monotonic()
    stream = OfflineHTTPResponse(a, deadline=start + 0.15)
    try:
        with pytest.raises(HTTPDeadline):
            stream.read_head(clock=lambda: 1000)
        assert time.monotonic() - start < 0.5
    finally:
        stopped.set()
        stream.close()
        worker.join(timeout=1)


def test_incomplete_body_deadline_retains_partial_bytes():
    a, b = socket.socketpair()
    with b:
        b.sendall(b"HTTP/1.1 429 Fixture\r\nContent-Length: 70\r\n\r\n" + BODY[:20])
        stream = OfflineHTTPResponse(a, deadline=time.monotonic() + 0.15)
        try:
            h = stream.read_head(clock=lambda: 1000)
            raw, complete = stream.read_error()
            assert not complete and raw == BODY[:20]
            assert observe_error(h, raw, observed_epoch=1001, body_complete=complete, output_observed=False).ending is None
        finally:
            stream.close()


@pytest.mark.parametrize("bad", [
    f"{len(BODY):x}\r\n".encode() + BODY + b"XX0\r\n\r\n",
    f"{len(BODY):x}\r\n".encode() + BODY + b"\r\n0\r\n",
    f"{len(BODY):x}\r\n".encode() + BODY + b"\r\n0\r\nX-Generation-Id: gen-other\r\n\r\n",
])
def test_malformed_chunk_delimiter_or_final_trailer_is_not_complete(bad):
    with reader(response(429, bad, length=False, headers=b"Transfer-Encoding: chunked\r\n")) as stream:
        h = stream.read_head(clock=lambda: 1000)
        raw, complete = stream.read_error()
        assert raw == BODY and not complete
        assert observe_error(h, raw, observed_epoch=1001, body_complete=complete, output_observed=False).ending is None


def test_failed_head_cannot_be_used_for_body_or_retried():
    with reader(response(429, BODY, length=False, headers=b"Content-Length: 1\r\nTransfer-Encoding: chunked\r\n")) as stream:
        with pytest.raises(ManifestDenied, match="HTTP_FRAMING"):
            stream.read_head(clock=lambda: 1000)
        with pytest.raises(ManifestDenied, match="HTTP_ERROR_STATE"):
            stream.read_error()
        with pytest.raises(ManifestDenied, match="HTTP_HEAD_STATE"):
            stream.read_head(clock=lambda: 1000)


def test_header_identity_survives_fractured_framing_but_cannot_authorize_body_read():
    headers = b"X-Generation-Id: gen-abc\r\nContent-Length: 1\r\nTransfer-Encoding: chunked\r\n"
    with reader(response(429, BODY, length=False, headers=headers)) as stream:
        with pytest.raises(ManifestDenied, match="HTTP_FRAMING"):
            stream.read_head(clock=lambda: 1000)
        assert stream.observed_head.generation_id == "gen-abc"
        assert stream.observed_head.status == 429 and stream.head is None
        with pytest.raises(ManifestDenied, match="HTTP_ERROR_STATE"):
            stream.read_error()
