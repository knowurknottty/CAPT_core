"""HTTP body batching: one durable write for bytes that arrive together."""
import ssl
import threading
import time
from contextlib import closing

import pytest

from capt_runtime.manifest_execution_contract import ManifestDenied
from capt_runtime.offline_probe_http import HTTPDeadline, OfflineHTTPRequest, OfflineHTTPResponse
from test_manifest_https_fixture import contexts

HEAD = b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nX-Generation-Id: gen-fixture-001\r\n"
CHUNKED = HEAD + b"Transfer-Encoding: chunked\r\n\r\n"
TOKENS = [b"data: %05d\n\n" % i for i in range(300)]


def chunk(data):
    return b"%x\r\n" % len(data) + data + b"\r\n"


def read(tmp_path, writes, *, limit=65536, timeout=10):
    """One TLS record per bytes item, a pause per number. Batches with arrival times, then the fault."""
    client, server, _ = contexts(tmp_path)
    request, peer = OfflineHTTPRequest.pair_tls(client)

    def serve():
        with server.wrap_socket(peer, server_side=True) as t:
            got = b""
            while not got.endswith(b"{}"):
                got += t.recv(65536)
            try:
                for w in writes:
                    time.sleep(w) if isinstance(w, (int, float)) else t.sendall(w)
                t.unwrap()
            except (OSError, ssl.SSLError):
                pass

    thread = threading.Thread(target=serve)
    thread.start()
    deadline = time.monotonic() + timeout
    request.qualify_tls(deadline=deadline)
    request.begin(b"{}", deadline=deadline)
    request.finish()
    out, fault = [], None
    with closing(request.response()) as response:
        response.read_head(clock=lambda: 1)
        start = time.monotonic()
        try:
            while raw := response.read_batch(limit):
                out.append((time.monotonic() - start, raw))
        except (ManifestDenied, OSError) as exc:
            fault = exc
    thread.join()
    return out, fault


def body(out):
    return b"".join(raw for _, raw in out)


def test_tokens_that_are_already_here_share_batches(tmp_path):
    out, fault = read(tmp_path, [CHUNKED, *map(chunk, TOKENS), b"0\r\n\r\n"])
    assert fault is None and body(out) == b"".join(TOKENS) and len(out) < 30


def test_slow_tokens_are_not_held_for_the_next_one(tmp_path):
    writes = [CHUNKED]
    for token in TOKENS[:4]:
        writes += [chunk(token), .5]
    out, fault = read(tmp_path, [*writes, b"0\r\n\r\n"])
    assert fault is None and [raw for _, raw in out] == TOKENS[:4]
    assert out[0][0] < .4


def test_batch_never_exceeds_the_limit(tmp_path):
    out, fault = read(tmp_path, [CHUNKED, *map(chunk, TOKENS), b"0\r\n\r\n"], limit=100)
    assert fault is None and body(out) == b"".join(TOKENS) and max(len(raw) for _, raw in out) <= 100


@pytest.mark.parametrize("tail,reason", [
    (b"", "HTTP_CHUNK_SIZE"), (b"zz\r\n", "HTTP_CHUNK_SIZE"), (b"5\r\nab", "HTTP_TRUNCATED")])
def test_fault_after_bytes_is_raised_only_after_them(tmp_path, tail, reason):
    out, fault = read(tmp_path, [CHUNKED + chunk(TOKENS[0]) + chunk(TOKENS[1]) + tail])
    assert body(out).startswith(TOKENS[0] + TOKENS[1]) and str(fault) == reason


def test_wrong_chunk_delimiter_is_refused_after_the_bytes(tmp_path):
    out, fault = read(tmp_path, [CHUNKED + chunk(TOKENS[0])[:-2] + b"XX" + chunk(TOKENS[1])])
    assert body(out) == TOKENS[0] and str(fault) == "HTTP_CHUNK_DELIMITER"


def test_deadline_during_a_stall_keeps_the_bytes(tmp_path):
    out, fault = read(tmp_path, [CHUNKED, chunk(TOKENS[0]), 2], timeout=1)
    assert body(out) == TOKENS[0] and isinstance(fault, HTTPDeadline)


def test_fixed_length(tmp_path):
    raw = b"".join(TOKENS)
    head = HEAD + b"Content-Length: %d\r\n\r\n" % len(raw)
    out, fault = read(tmp_path, [head, *TOKENS])
    assert fault is None and body(out) == raw
    out, fault = read(tmp_path, [head, *TOKENS[:-1]])
    assert body(out) == b"".join(TOKENS[:-1]) and str(fault) == "HTTP_TRUNCATED"


def test_a_burst_worth_of_tokens_needs_few_ledger_writes(tmp_path, monkeypatch):
    """The regression: one write per token cannot keep up with 96 streams."""
    calls = []
    original = OfflineHTTPResponse.read_batch
    monkeypatch.setattr(OfflineHTTPResponse, "read_batch",
                        lambda self, limit: calls.append(1) or time.sleep(.05) or original(self, limit))
    out, fault = read(tmp_path, [CHUNKED, *(x for t in TOKENS for x in (chunk(t), .002)), b"0\r\n\r\n"])
    assert fault is None and body(out) == b"".join(TOKENS) and len(calls) < 60
