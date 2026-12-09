"""Private owner-controlled loopback backend for the opt-in CAPT fixture adapter."""

from __future__ import annotations

from contextlib import closing, contextmanager
import fcntl
import hashlib
import json
import os
import re
from pathlib import Path
import sqlite3
import stat
import subprocess
import tempfile
import time

from capt_runtime.errors import AuthorityViolation
from capt_runtime.tools.adapters.clawroulette import FixtureSeat, JOIN, RoomEffect
from capt_ui.operator.clawroulette import (
    _checked_program, _configuration, _private_directory, _query, _read_file,
    _status, _uuid,
)


def _sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _new_private_file(path: Path, bytes_: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_NOFOLLOW | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(bytes_)
        stream.flush()
        os.fsync(stream.fileno())


class PinnedLoopbackSeatTransport:
    """Configured by trusted fixture host, never constructed from request arguments."""

    def __init__(self, seat: FixtureSeat, *, node: Path, checkout: Path,
                 state: Path, inputs: Path, wait_seconds: float = 3) -> None:
        self.seat = seat
        self._node, self._source = _checked_program(node, checkout)
        self._state, self._inputs = _private_directory(state), _private_directory(inputs)
        if self._state == self._inputs:
            raise ValueError("fixture inputs and transport state must be separate")
        if not 0 <= wait_seconds <= 8:
            raise ValueError("invalid fixture confirmation timeout")
        self._wait_seconds = wait_seconds

    @contextmanager
    def _program(self):
        with tempfile.TemporaryDirectory(prefix="capt-clawroulette-fixture-") as directory:
            scratch = Path(directory)
            for name, code in self._source.items():
                _new_private_file(scratch / name, code)
            yield scratch, scratch / "council-transport.mjs"

    @contextmanager
    def lock(self):
        file = self._state / "capt-fixture-effect.lock"
        fd = os.open(file, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_mode & 0o077):
                raise AuthorityViolation("CLAWROULETTE_FIXTURE_UNSAFE_LOCK")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise AuthorityViolation("CLAWROULETTE_FIXTURE_SEAT_BUSY") from None
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def pending_execution(self) -> str | None:
        path = self._state / "capt-fixture-current-effect"
        try:
            previous = _read_file(path, private=True, limit=64).decode("ascii")
        except FileNotFoundError:
            return None
        except (OSError, UnicodeError):
            raise AuthorityViolation("CLAWROULETTE_FIXTURE_UNSAFE_EFFECT_FENCE") from None
        if not re.fullmatch(r"tool-exec-[a-f0-9]{24}", previous):
            raise AuthorityViolation("CLAWROULETTE_FIXTURE_UNSAFE_EFFECT_FENCE")
        return previous

    def bind_execution(self, execution_id: str) -> None:
        if not re.fullmatch(r"tool-exec-[a-f0-9]{24}", execution_id):
            raise AuthorityViolation("CLAWROULETTE_FIXTURE_BAD_EFFECT_ID")
        # Caller holds the seat lock. Persist across all relevant process
        # boundaries; removing the marker is not a supported recovery route.
        with tempfile.TemporaryDirectory(prefix=".capt-effect-", dir=self._state) as staging:
            pending = Path(staging) / "effect"
            _new_private_file(pending, execution_id.encode("ascii"))
            os.replace(pending, self._state / "capt-fixture-current-effect")
        fd = os.open(self._state, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def _config(self):
        encoded = _configuration(self._state, self.seat.endpoint, self.seat.room_id)
        if _sha(encoded) != self.seat.config_digest:
            raise AuthorityViolation("CLAWROULETTE_FIXTURE_SEAT_CONFIG_DRIFT")
        if json.loads(encoded).get("room") != self.seat.room_id:
            # This fixture is a guest seat in an existing room only.
            raise AuthorityViolation("CLAWROULETTE_FIXTURE_GUEST_ROOM_REQUIRED")

    @contextmanager
    def _journal(self):
        file = self._state / "transport.sqlite"
        info = file.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_size > 128 * 1024 * 1024):
            raise AuthorityViolation("CLAWROULETTE_FIXTURE_UNSAFE_JOURNAL")
        with closing(sqlite3.connect(file.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            db.row_factory = sqlite3.Row
            yield db

    def _status(self) -> dict:
        with self._program() as (_, program):
            return _status(_query(self._node, program, self._state, "status"), self.seat.room_id)

    def _inputs_for(self, effect: RoomEffect) -> bytes:
        filename = ("invite" if effect.operation == JOIN else "body") + "." + effect.command_id
        data = _read_file(self._inputs / filename, private=True, limit=8000)
        if _sha(data) != effect.data_digest:
            raise AuthorityViolation("CLAWROULETTE_FIXTURE_INPUT_DIGEST_CHANGED")
        try:
            text = data.decode("utf-8")
        except UnicodeError:
            raise AuthorityViolation("CLAWROULETTE_FIXTURE_INPUT_INVALID") from None
        if ((effect.operation == JOIN and not _uuid(text))
                or (effect.operation != JOIN and
                    (not text.strip() or "\x00" in text
                     or len((f"[cmd:{effect.command_id}] " + text).encode("utf-16-le")) > 4000))):
            raise AuthorityViolation("CLAWROULETTE_FIXTURE_INPUT_INVALID")
        return data

    def check(self, effect: RoomEffect) -> None:
        self._config()
        self._inputs_for(effect)
        with self._journal() as db:
            if db.execute(
                "SELECT 1 FROM commands WHERE id = ? OR state IN ('queued','inflight','unknown') LIMIT 1",
                (effect.command_id,),
            ).fetchone():
                raise AuthorityViolation("CLAWROULETTE_FIXTURE_COMMAND_EXISTS_OR_RECONCILIATION_REQUIRED")
        info = self._status()
        if not info["daemon_alive"] or info["host"]:
            raise AuthorityViolation("CLAWROULETTE_FIXTURE_GUEST_DAEMON_REQUIRED")
        if effect.operation == JOIN:
            if (info["phase"] not in {"idle", "disconnected"} or info["member_id"] is not None
                    or os.path.lexists(self._state / ("invite." + effect.command_id))):
                raise AuthorityViolation("CLAWROULETTE_FIXTURE_FRESH_SEAT_REQUIRED")
        elif (info["phase"] != "active" or info["member_id"] != effect.member_id
              or info["host_member_id"] != self.seat.host_member_id):
            raise AuthorityViolation("CLAWROULETTE_FIXTURE_ROOM_MEMBERSHIP_CHANGED")

    def enqueue(self, effect: RoomEffect) -> None:
        self._config()
        data = self._inputs_for(effect)
        with self._program() as (scratch, program):
            if effect.operation == JOIN:
                # The upstream daemon reads and consumes this exact private
                # per-command file; refuse any pre-existing file.
                _new_private_file(self._state / ("invite." + effect.command_id), data)
                args = ["join", str(self._state), effect.command_id]
            else:
                filename = scratch / "approved-message"
                _new_private_file(filename, data)
                args = ["send", str(self._state), effect.command_id, str(filename)]
            try:
                # Stdout/stderr are not trusted evidence. Always query the
                # exact journal command, including after timeout or exit != 0.
                subprocess.run([str(self._node), str(program), *args], cwd=self._state,
                               env={}, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=7, check=False)
            except subprocess.TimeoutExpired:
                pass

    def confirmation(self, effect: RoomEffect) -> tuple[str, dict | None]:
        deadline = time.monotonic() + self._wait_seconds
        while True:
            state, proof = self._observe(effect)
            if state not in {"queued", "inflight"} or time.monotonic() >= deadline:
                return state, proof
            time.sleep(0.05)

    def _observe(self, effect: RoomEffect) -> tuple[str, dict | None]:
        self._config()
        with self._journal() as db:
            row = db.execute(
                "SELECT kind, state, member, detail, body FROM commands WHERE id = ?",
                (effect.command_id,),
            ).fetchone()
        if row is None:
            return "unknown", None
        expected_kind = "join" if effect.operation == JOIN else "send"
        if row["kind"] != expected_kind:
            return "unknown", None
        if row["state"] != "confirmed":
            return (row["state"] if row["state"] in {"queued", "inflight"} else "unknown"), None
        body = json.loads(row["body"])
        detail = json.loads(row["detail"])
        proof = {
            "protocol": "recorded-durable-v3", "endpoint": self.seat.endpoint,
            "room_id": self.seat.room_id, "host_member_id": self.seat.host_member_id,
            "seat_id": self.seat.seat_id, "command_id": effect.command_id,
            "data_digest": effect.data_digest, "network_attested": False,
        }
        if not (isinstance(body, dict) and isinstance(detail, dict) and _uuid(detail.get("member"))):
            return "unknown", None
        if effect.operation == JOIN:
            info = self._status()
            sequence = detail.get("baseline")
            if (body.get("digest") != effect.data_digest.removeprefix("sha256:")
                    or info["host_member_id"] != self.seat.host_member_id
                    or info["member_id"] != detail["member"] or info["phase"] != "active"
                    or type(sequence) is not int or not 0 <= sequence <= info["last_sequence"]):
                return "unknown", None
            proof.update(kind="join_and_roster", member_id=detail["member"], sequence=sequence)
        else:
            sequence, wire = detail.get("sequence"), body.get("wire")
            prefix = f"[cmd:{effect.command_id}] "
            if (row["member"] != effect.member_id or detail["member"] != effect.member_id
                    or type(sequence) is not int or sequence < 1 or sequence > 2**53 - 1
                    or body.get("replyTo") is not None or not isinstance(wire, str)
                    or not wire.startswith(prefix) or _sha(wire[len(prefix):].encode("utf-8")) != effect.data_digest):
                return "unknown", None
            with self._journal() as db:
                records = db.execute("""SELECT event FROM events WHERE
                    json_extract(payload, '$.commandId') = ? AND
                    json_extract(payload, '$.sequence') = ? AND (
                      (event IN ('group:message', 'group:replay')
                       AND json_extract(payload, '$.groupId') = ?
                       AND json_extract(payload, '$.memberId') = ?
                       AND json_extract(payload, '$.text') = ?
                       AND json_extract(payload, '$.replyTo') IS NULL)
                      OR (event = 'group:receipt' AND json_extract(payload, '$.found') = 1)
                    )""", (effect.command_id, sequence, self.seat.room_id, effect.member_id, wire)).fetchall()
            kinds = {entry["event"] for entry in records}
            if "group:message" in kinds:
                kind = "own_echo"
            elif detail.get("reconciled") is True and "group:receipt" in kinds:
                kind = "durable_lookup"
            elif detail.get("reconciled") is True and "group:replay" in kinds:
                kind = "durable_replay"
            else:
                return "unknown", None
            proof.update(kind=kind, member_id=effect.member_id, sequence=sequence,
                         reply_to=None, wire_sha256=hashlib.sha256(wire.encode("utf-8")).hexdigest())
        return "confirmed", proof
