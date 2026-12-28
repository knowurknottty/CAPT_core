"""One-shot offline transport over two anonymous OS pipes, with absolute deadline.

The caller owns creation of the peer. No HTTP, socket, subprocess, retry,
redirect or credential interface exists in this adapter.
"""
from __future__ import annotations

import os
import select
import stat
import time

from .manifest_execution_contract import _require
from .offline_probe_sse import CHUNK_LIMIT

BATCH_WINDOW_SECONDS = 0.02


class PipeDeadline(TimeoutError):
    pass


class OfflinePipe:
    def __init__(self, request_fd: int, response_fd: int):
        _require(type(request_fd) is int and type(response_fd) is int
                 and request_fd != response_fd, "WIRE_PIPE_FDS")
        for fd in (request_fd, response_fd):
            _require(stat.S_ISFIFO(os.fstat(fd).st_mode), "WIRE_PIPE_ONLY")
        self.request_fd, self.response_fd = request_fd, response_fd
        self.started = self.closed = False
        os.set_blocking(request_fd, False)
        os.set_blocking(response_fd, False)

    @staticmethod
    def _wait(fd, write, deadline):
        left = deadline - time.monotonic()
        if left <= 0:
            raise PipeDeadline()
        r, w, _ = select.select([] if write else [fd], [fd] if write else [], [], left)
        if not (r or w) or time.monotonic() >= deadline:
            raise PipeDeadline()

    def send(self, body, deadline):
        _require(not self.started and not self.closed and type(body) is bytes, "WIRE_PIPE_REUSE")
        self.started = True
        view = memoryview(len(body).to_bytes(8, "big") + body)
        while view:
            self._wait(self.request_fd, True, deadline)
            try:
                n = os.write(self.request_fd, view)
            except BlockingIOError:
                continue
            if n <= 0:
                raise BrokenPipeError()
            view = view[n:]
        os.close(self.request_fd)
        self.request_fd = None

    def read(self, deadline, limit=CHUNK_LIMIT):
        _require(self.started and not self.closed and 0 < limit <= CHUNK_LIMIT, "WIRE_PIPE_STATE")
        while True:
            self._wait(self.response_fd, False, deadline)
            try:
                return os.read(self.response_fd, limit)
            except BlockingIOError:
                continue

    def read_batch(self, deadline, limit=CHUNK_LIMIT):
        """Collect bounded raw bytes; a short flush window never resets deadline.

        Return a pending fault alongside bytes already read so the caller must
        persist those bytes before resolving timeout/EOF. No bytes are discarded
        when a peer closes after the last fragment.
        """
        try:
            first = self.read(deadline, limit)
        except PipeDeadline:
            return b"", "deadline"
        except OSError:
            return b"", "connection_lost"
        if not first:
            return b"", "connection_lost"
        data = bytearray(first)
        flush_at = min(deadline, time.monotonic() + BATCH_WINDOW_SECONDS)
        fault = None
        while len(data) < limit:
            try:
                chunk = self.read(flush_at, limit - len(data))
            except PipeDeadline:
                if time.monotonic() >= deadline:
                    fault = "deadline"
                break
            except OSError:
                fault = "connection_lost"
                break
            if not chunk:
                fault = "connection_lost"
                break
            data.extend(chunk)
        return bytes(data), fault

    def close(self):
        if not self.closed:
            self.closed = True
            request, response = self.request_fd, self.response_fd
            self.request_fd = self.response_fd = None
            try:
                if request is not None:
                    os.close(request)
            finally:
                if response is not None:
                    os.close(response)
