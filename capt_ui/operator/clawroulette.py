"""Read-only operator projection of a pinned, local ClawRoulette v3 journal.

The upstream transport remains the admission/delivery authority. Nothing in
this module consumes CAPT permissions, writes CAPT state, connects to a room,
or turns transport observations into verified CAPT evidence.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import stat
import subprocess
import tempfile
import time
from urllib.parse import urlsplit


TRANSPORT_REVISION = "c0a59bb2ba0e2b257ffe0e31a1fc3a5b91637811"
FILES = {
    "council-transport.mjs": "35ebf0b648721ebd0d484d0386410675f7ee0a15289d0a963ef69bd5831f0cb2",
    "clawroulette.mjs": "2fd37dc4f70bbbe83309a9833ea01160fe0283b3371e346f352468bf53f7220a",
}
PREVIEW = "feat-durable-council-storage-r3-clawroulette.knowurknottty.workers.dev"
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
_SAFE_INT = 2**53 - 1
_OUTPUT_LIMIT = 1024 * 1024
_TIMEOUT = 8.0
_EVENTS = frozenset({
    "group:created", "group:joined", "group:resumed", "group:roster",
    "group:message", "group:member-joined", "group:member-left", "group:closed",
    "group:left", "group:receipt", "group:replay", "group:replay-complete",
    "local:disconnected", "local:started",
})
_PHASES = frozenset({"idle", "active", "disconnected", "joining", "stopped"})
_PENDING_STATES = frozenset({"queued", "inflight", "unknown"})


class ClawRouletteError(ValueError):
    """An intentionally sanitized failure; do not echo transport diagnostics."""


def _uuid(value: object) -> bool:
    return isinstance(value, str) and _UUID.fullmatch(value) is not None


def _integer(value: object, minimum: int = 0) -> bool:
    return type(value) is int and minimum <= value <= _SAFE_INT


def _endpoint(value: object) -> bool:
    if not isinstance(value, str) or not value.isascii() or len(value) > 240:
        return False
    try:
        u = urlsplit(value)
        port = u.port
    except ValueError:
        return False
    if u.path != "/v3" or not u.hostname:
        return False
    # Equality excludes encoded punctuation, userinfo, empty fragments, and
    # parser normalization differences between the local check and Node.
    if u.scheme == "wss":
        return value == f"wss://{PREVIEW}/v3"
    return (
        u.scheme == "ws" and u.hostname in {"127.0.0.1", "::1"} and
        port is not None and port > 0 and
        value == f"ws://{'[::1]' if u.hostname == '::1' else u.hostname}:{port}/v3"
    )


def _private_directory(path: Path) -> Path:
    s = path.lstat()
    if (not path.is_absolute() or path.resolve(strict=True) != path or
            not stat.S_ISDIR(s.st_mode) or s.st_uid != os.getuid() or s.st_mode & 0o077):
        raise ClawRouletteError("expected an absolute, owner-only transport directory")
    return path


def _read_file(path: Path, *, private: bool, limit: int) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        s = os.fstat(stream.fileno())
        unwanted = 0o077 if private else 0o022
        if (not stat.S_ISREG(s.st_mode) or s.st_uid not in ({os.getuid()} if private else {0, os.getuid()})
                or s.st_mode & unwanted or s.st_size > limit):
            raise ClawRouletteError("unsafe transport file")
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ClawRouletteError("oversized transport file")
    return raw


def _configuration(directory: Path, endpoint: str, room: str) -> bytes:
    raw = _read_file(directory / "config.json", private=True, limit=8192)
    config = json.loads(raw)
    configured_room = config.get("room") if isinstance(config, dict) else None
    if (not isinstance(config, dict) or config.get("protocol") != "durable-v3"
            or config.get("recorded") is not True or config.get("endpoint") != endpoint
            or not isinstance(configured_room, str) or configured_room not in {room, "host-pending"}):
        raise ClawRouletteError("transport configuration does not match the expected room and endpoint")
    return raw


def _checked_program(node: Path, checkout: Path) -> tuple[Path, dict[str, bytes]]:
    if not node.is_absolute() or not checkout.is_absolute():
        raise ClawRouletteError("use explicit absolute paths to Node and the pinned client")
    node = node.resolve(strict=True)
    s = node.stat()
    if (not stat.S_ISREG(s.st_mode) or s.st_uid not in {0, os.getuid()} or
            s.st_mode & 0o022 or not os.access(node, os.X_OK)):
        raise ClawRouletteError("unsafe Node executable")
    checkout = checkout.resolve(strict=True)
    source = {}
    for name, expected in FILES.items():
        raw = _read_file(checkout / name, private=False, limit=128 * 1024)
        actual = hashlib.sha256(raw).hexdigest()
        if actual != expected:
            raise ClawRouletteError("pinned ClawRoulette transport digest mismatch")
        source[name] = raw
    return node, source


def _query(node: Path, program: Path, directory: Path, verb: str, after: int | None = None) -> object:
    if verb not in {"status", "events"}:
        raise ClawRouletteError("only read-only transport commands are supported")
    argv = [str(node), str(program), verb, str(directory)]
    if after is not None:
        argv.append(str(after))
    # No shell or inherited NODE_OPTIONS, credentials, or provider settings.
    with subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, env={}, cwd=directory) as process:
        assert process.stdout is not None
        deadline = time.monotonic() + _TIMEOUT
        output = bytearray()
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not selector.select(remaining):
                        raise ClawRouletteError("transport inspection timed out")
                    chunk = os.read(process.stdout.fileno(), 16384)
                    if not chunk:
                        break
                    output.extend(chunk)
                    if len(output) > _OUTPUT_LIMIT:
                        raise ClawRouletteError("transport inspection exceeded its output limit")
            if process.wait(timeout=max(0.05, deadline - time.monotonic())) != 0:
                raise ClawRouletteError("pinned transport inspection failed")
        except subprocess.TimeoutExpired:
            raise ClawRouletteError("transport inspection timed out") from None
        finally:
            if process.poll() is None:
                process.kill()
    return json.loads(output)


def _status(row: object, room: str) -> dict:
    if (not isinstance(row, dict) or row.get("room") != room or
            type(row.get("daemonAlive")) is not bool or type(row.get("host")) is not bool or
            not isinstance(row.get("phase"), str) or row["phase"] not in _PHASES
            or not _integer(row.get("lastSeq")) or not _integer(row.get("expires"))
            or not isinstance(row.get("pending"), list) or len(row["pending"]) > 100):
        raise ClawRouletteError("unexpected transport status or room attribution")
    states = {key: 0 for key in sorted(_PENDING_STATES)}
    for item in row["pending"]:
        if (not isinstance(item, dict) or not isinstance(item.get("state"), str)
                or item["state"] not in _PENDING_STATES):
            raise ClawRouletteError("unexpected transport command state")
        states[item["state"]] += 1
    for key in ("member", "hostId", "epoch"):
        if row.get(key) not in (None, "") and not _uuid(row[key]):
            raise ClawRouletteError("unexpected transport membership")
    return {
        "daemon_alive": row["daemonAlive"], "phase": row["phase"], "host": row["host"],
        "member_id": row.get("member") or None, "host_member_id": row.get("hostId") or None,
        "last_sequence": row["lastSeq"], "expires_unix_ms": row["expires"],
        "journal_epoch": row.get("epoch") or None,
        "pending_counts": states,
    }


def _event_page(rows: object, *, after: int, room: str) -> tuple[list[dict], int, bool]:
    if not isinstance(rows, list) or len(rows) > 100:
        raise ClawRouletteError("unexpected transport event page")
    result = []
    cursor = after
    for entry in rows:
        if (not isinstance(entry, dict) or not _integer(entry.get("n"), cursor + 1)
                or not _integer(entry.get("at")) or not isinstance(entry.get("event"), str)
                or not isinstance(entry.get("payload"), dict)):
            raise ClawRouletteError("unexpected transport event row")
        cursor = entry["n"]
        kind, payload = entry["event"], entry["payload"]
        if kind not in _EVENTS:
            continue
        if "groupId" in payload and payload["groupId"] != room:
            raise ClawRouletteError("cross-room event in transport journal")
        # Never echo arbitrary peer text, tokens, alias fields, or server errors.
        # Report local metadata only; upstream aliases are not authenticated roles.
        public = {"cursor": cursor, "observed_unix_ms": entry["at"], "type": kind}
        if kind == "group:message":
            if payload.get("groupId") != room or not _integer(payload.get("sequence"), 1):
                raise ClawRouletteError("unattributed transport message")
            public["sequence"] = payload["sequence"]
        result.append(public)
    return result, cursor, len(rows) == 100


def inspect(*, node: Path, checkout: Path, state: Path, endpoint: str,
            room: str, after: int = 0) -> dict:
    if not _endpoint(endpoint) or not _uuid(room) or not _integer(after):
        raise ClawRouletteError("invalid expected v3 endpoint, room UUID, or local cursor")
    try:
        directory = _private_directory(state)
        config = _configuration(directory, endpoint, room)
        node, source = _checked_program(node, checkout)
        # Execute exactly the bytes hashed above, including the relative import.
        # A concurrent edit of the source checkout cannot replace the program.
        with tempfile.TemporaryDirectory(prefix="capt-clawroulette-") as scratch:
            for name, raw in source.items():
                file = Path(scratch) / name
                file.write_bytes(raw)
                file.chmod(0o600)
            program = Path(scratch) / "council-transport.mjs"
            first = _status(_query(node, program, directory, "status"), room)
            events, cursor, full = _event_page(_query(node, program, directory, "events", after),
                                               after=after, room=room)
            last = _status(_query(node, program, directory, "status"), room)
        if (config != _configuration(directory, endpoint, room) or
                first["member_id"] != last["member_id"] or first["host_member_id"] != last["host_member_id"]
                or first["phase"] != last["phase"] or first["journal_epoch"] != last["journal_epoch"]
                or first["last_sequence"] > last["last_sequence"]):
            raise ClawRouletteError("transport changed during inspection; obtain a new snapshot")
    except (OSError, json.JSONDecodeError, UnicodeError, RecursionError):
        raise ClawRouletteError("could not inspect the pinned local transport") from None
    return {
        "schema_version": 1, "source": "local_clawroulette_v3_journal",
        "transport_revision": TRANSPORT_REVISION, "endpoint": endpoint, "room_id": room,
        "classification": "untrusted_external_observation", "authority": "none",
        "network_attested": False,
        "status": last, "events": events, "next_cursor": cursor, "page_full": full,
    }
