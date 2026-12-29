"""The network is read as answers arrive, however slowly the ledger is written."""
import socket
import ssl
import threading
import time

import pytest

from capt_runtime import offline_probe_http as http_mod
from capt_runtime.offline_probe_http import HTTPDeadline, OfflineHTTPResponse
from capt_runtime.manifest_route_evidence import open_together_at_least
from test_manifest_http_batch import CHUNKED, TOKENS, body, chunk, read

DONE = b"data: [DONE]\n\n"


def slow_ledger(monkeypatch, seconds):
    original = OfflineHTTPResponse.read_batch
    monkeypatch.setattr(OfflineHTTPResponse, "read_batch",
                        lambda self, limit: time.sleep(seconds) or original(self, limit))


def test_answer_that_arrived_in_time_survives_a_ledger_slower_than_the_deadline(tmp_path, monkeypatch):
    """The regression: CAPT's own lag must not turn a punctual answer into a late one."""
    slow_ledger(monkeypatch, 1.2)
    out, fault = read(tmp_path, [CHUNKED, *map(chunk, TOKENS), chunk(DONE), b"0\r\n\r\n"], timeout=1)
    assert fault is None and body(out) == b"".join(TOKENS) + DONE and out[0][0] > 1


def test_reader_does_not_pause_across_the_deadline(tmp_path, monkeypatch):
    monkeypatch.setattr(http_mod, "ARRIVAL_PAUSE_SECONDS", 5)
    out, fault = read(tmp_path, [CHUNKED + chunk(TOKENS[0]), .6, chunk(TOKENS[1]), 1], timeout=1)
    assert body(out) == TOKENS[0] + TOKENS[1] and isinstance(fault, HTTPDeadline)


def test_late_bytes_are_still_refused(tmp_path, monkeypatch):
    slow_ledger(monkeypatch, .3)
    out, fault = read(tmp_path, [CHUNKED, chunk(TOKENS[0]), 1.5, chunk(TOKENS[1]), b"0\r\n\r\n"], timeout=1)
    assert body(out) == TOKENS[0] and isinstance(fault, HTTPDeadline)


def test_small_backlog_limit_slows_the_reader_but_loses_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(http_mod, "BACKLOG_LIMIT", 64)
    out, fault = read(tmp_path, [CHUNKED, *map(chunk, TOKENS), b"0\r\n\r\n"])
    assert fault is None and body(out) == b"".join(TOKENS)


def test_time_is_not_reported_once_the_backlog_was_full(tmp_path, monkeypatch):
    seen = []
    original = OfflineHTTPResponse.read_batch

    def slow(self, limit):
        time.sleep(.2)
        data = original(self, limit)
        seen.append(self.received_ms(0))
        return data

    monkeypatch.setattr(OfflineHTTPResponse, "read_batch", slow)
    writes = [CHUNKED, *(x for t in TOKENS[:4] for x in (chunk(t), .1)), b"0\r\n\r\n"]
    read(tmp_path, writes)
    assert seen and None not in seen
    seen.clear()
    monkeypatch.setattr(http_mod, "BACKLOG_LIMIT", 8)
    read(tmp_path, writes)
    assert seen[-1] is None


def test_full_backlog_still_ends_at_the_deadline(tmp_path, monkeypatch):
    monkeypatch.setattr(http_mod, "BACKLOG_LIMIT", 64)
    full = []
    original = http_mod._Arrivals.stop
    monkeypatch.setattr(http_mod._Arrivals, "stop", lambda self: full.append(self.throttled) or original(self))
    slow_ledger(monkeypatch, 1.2)
    sent = b"".join(TOKENS) * 3
    out, fault = read(tmp_path, [CHUNKED + chunk(TOKENS[0]), .3, *map(chunk, (TOKENS * 3)[1:]), 1.5], timeout=1)
    assert any(full) and isinstance(fault, HTTPDeadline)
    assert body(out) and sent.startswith(body(out)) and body(out) != sent


@pytest.mark.parametrize("cut", [0, 1, 7, 13])
def test_batch_ends_with_the_done_line(tmp_path, cut):
    pieces = [chunk(x) for x in (DONE[:cut], DONE[cut:]) if x]
    out, fault = read(tmp_path, [CHUNKED + chunk(TOKENS[0]) + b"".join(pieces) + chunk(b": after\n\n") + b"0\r\n\r\n"])
    raws = [raw for _, raw in out]
    end = next(i for i in range(len(raws)) if b"[DONE]" in b"".join(raws[:i + 1]))
    assert fault is None and b"after" not in b"".join(raws[:end + 1])


def test_done_inside_a_token_is_only_text(tmp_path):
    text = b'data: {"content":"\\ndata: [DONE]"}\n\n'
    out, fault = read(tmp_path, [CHUNKED + chunk(text) + chunk(TOKENS[0]) + chunk(TOKENS[1]) + b"0\r\n\r\n"])
    assert fault is None and out[0][1] == text + TOKENS[0] + TOKENS[1]


def test_no_reader_outlives_its_response(tmp_path):
    read(tmp_path, [CHUNKED, chunk(TOKENS[0]), 1.2], timeout=1)
    read(tmp_path, [CHUNKED + chunk(TOKENS[0]) + b"0\r\n\r\n"])
    assert not [t for t in threading.enumerate() if t.name == "capt-http-arrivals"]


def test_late_saves_do_not_count_as_open_together():
    def call(started, request, elapsed, saved):
        return {"durableStart": {"epoch": started}, "requestObserved": {"epoch": request},
                "networkElapsedMilliseconds": elapsed, "streamTerminalOrClosedObserved": {"epoch": saved}}
    together = [call(100, 101, 60_000, 400)] * 96
    assert open_together_at_least(together) == 96
    # 1-second answers whose saves dragged on for minutes prove nothing.
    assert open_together_at_least([call(100, 101 + n, 1_000, 400) for n in range(96)]) == 0
    assert open_together_at_least(together[:50] + [call(100, 170, 60_000, 400)] * 46) == 50
    assert open_together_at_least([call(100, 101, None, 400)] * 96) == 0
    assert open_together_at_least([]) == open_together_at_least([{}]) == 0


class HeldUpSocket(socket.socket):
    """A real socket whose reader is held up past the deadline around one receive."""
    receives = 0
    hold = None

    def recv(self, *args):
        self.receives += 1
        number = self.receives
        if self.hold:
            self.hold(number, "before")
        data = super().recv(*args)
        if self.hold:
            self.hold(number, "after")
        return data


def held_up(at_number, at_side, late=b"late", finish=True, seconds=.3):
    left, peer = socket.socketpair()
    sock = HeldUpSocket(fileno=left.detach())
    deadline = time.monotonic() + seconds

    def hold(number, side):
        if (number, side) == (at_number, at_side):
            time.sleep(max(0, deadline - time.monotonic()) + .02)
            if side == "before":
                peer.sendall(late)
                if finish:
                    peer.shutdown(socket.SHUT_WR)

    sock.hold = hold
    return sock, peer, deadline


def drain(reader):
    taken = []
    with pytest.raises(HTTPDeadline):
        while True:
            taken.append(reader.take(1 << 20, None))
            assert taken[-1][1], "the late end of stream was accepted"
    return taken


@pytest.mark.parametrize("finish", [True, False])
def test_bytes_received_late_in_a_drain_are_dropped_and_the_earlier_ones_kept(finish):
    sock, peer, deadline = held_up(2, "before", b"data: [DONE]\n\n", finish)
    peer.sendall(b"early")
    reader = http_mod._Arrivals(sock, deadline)
    try:
        taken = drain(reader)
    finally:
        reader.stop(); sock.close(); peer.close()
    assert [raw for _, raw in taken] == [b"early"]
    assert taken[0][0] < deadline


def test_first_receive_that_returns_after_the_deadline_is_dropped():
    sock, peer, deadline = held_up(1, "after")
    peer.sendall(b"early")
    reader = http_mod._Arrivals(sock, deadline)
    try:
        assert drain(reader) == []
    finally:
        reader.stop(); sock.close(); peer.close()


def test_end_of_stream_seen_only_after_the_deadline_is_a_deadline():
    sock, peer, deadline = held_up(2, "after")
    peer.sendall(b"early"); peer.shutdown(socket.SHUT_WR)
    reader = http_mod._Arrivals(sock, deadline)
    try:
        taken = drain(reader)
    finally:
        reader.stop(); sock.close(); peer.close()
    assert [raw for _, raw in taken] == [b"early"]


def test_time_is_that_of_the_last_accepted_receive_not_of_queueing():
    sock, peer, deadline = held_up(2, "before", seconds=.6)
    started = time.monotonic()
    peer.sendall(b"early")
    reader = http_mod._Arrivals(sock, deadline)
    try:
        taken = drain(reader)
    finally:
        reader.stop(); sock.close(); peer.close()
    assert taken[0][0] - started < .3


def test_backlog_never_exceeds_its_limit(monkeypatch):
    monkeypatch.setattr(http_mod, "BACKLOG_LIMIT", 100_000)
    monkeypatch.setattr(http_mod, "ARRIVAL_PAUSE_SECONDS", 0)
    sent = bytes(range(256)) * 4000
    sock, peer = socket.socketpair()
    writer = threading.Thread(target=lambda: (peer.sendall(sent), peer.shutdown(socket.SHUT_WR)))
    reader = http_mod._Arrivals(sock, time.monotonic() + 20)
    writer.start()
    got, largest = bytearray(), 0
    try:
        while True:
            time.sleep(.002)
            largest = max(largest, reader.size)
            _, raw = reader.take(30_000, None)
            if not raw:
                break
            got += raw
    finally:
        reader.stop(); writer.join(5); sock.close(); peer.close()
    assert bytes(got) == sent
    assert 65_536 < largest <= 100_000


@pytest.mark.parametrize("late", [True, False])
@pytest.mark.parametrize("error", [ConnectionResetError, ssl.SSLError])
@pytest.mark.parametrize("number", [1, 2])
def test_error_after_the_deadline_is_a_deadline_and_before_it_a_lost_connection(number, error, late):
    sock, peer = socket.socketpair()
    deadline = time.monotonic() + .3

    class Failing(HeldUpSocket):
        def recv(self, *args):
            self.receives += 1
            if self.receives == number:
                if late:
                    time.sleep(max(0, deadline - time.monotonic()) + .02)
                raise error("made up")
            return socket.socket.recv(self, *args)

    failing = Failing(fileno=sock.detach())
    peer.sendall(b"early")
    reader = http_mod._Arrivals(failing, deadline)
    taken = []
    try:
        with pytest.raises(HTTPDeadline if late else error):
            while True:
                taken.append(reader.take(64, None)[1])
    finally:
        reader.stop(); failing.close(); peer.close()
    assert taken == ([b"early"] if number == 2 else [])
