"""Fixture only: pin and authenticate an exclusive, immutable SQLite genesis.

Never connects SQLite to a filesystem path. Not imported by EventStore or IPC.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import hmac
import json
import os
import re
import sqlite3
import stat

from .ledger_identity_fixture import FixtureLedgerIdentity, LedgerIdentityDenied


class AttachmentDenied(ValueError):
    """The supplied fixture binding could not be proved."""


@dataclass(frozen=True, slots=True)
class FixtureDescriptor:
    ledger_id: str
    instance_id: str
    domain: str
    key_id: str


@dataclass(frozen=True, slots=True)
class FixturePin:
    """Retain this result independently of the provisioned root."""

    descriptor: FixtureDescriptor
    root_name: str
    parent: tuple[int, int]
    root: tuple[int, int]
    marker: tuple[int, int]
    database: tuple[int, int]
    marker_digest: str
    database_digest: str


_SCHEMA = "capt.fixture.ledger-provisioning.v1"
_MARKER = "identity.json"
_DATABASE = "genesis.sqlite3"
_FILES = {_MARKER, _DATABASE}
_HEADER = b"SQLite format 3\x00"
_MAX_MARKER = 4096
_MAX_DATABASE = 256 * 1024


def _validate(descriptor: FixtureDescriptor, key: bytes) -> str:
    if type(descriptor) is not FixtureDescriptor or type(key) is not bytes or len(key) != 32:
        raise AttachmentDenied("invalid fixture descriptor or key")
    if not all(isinstance(v, str) and re.fullmatch(r"[a-z][a-z0-9-]{0,62}", v)
               for v in asdict(descriptor).values()):
        raise AttachmentDenied("invalid fixture identifier")
    return "capt-ledger-fixture-" + descriptor.instance_id


def _directory(st: os.stat_result) -> tuple[int, int]:
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) != 0o700:
        raise AttachmentDenied("fixture directory is not private and owner-bound")
    return st.st_dev, st.st_ino


def _file(st: os.stat_result) -> tuple[int, int]:
    if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid()
            or st.st_nlink != 1 or stat.S_IMODE(st.st_mode) != 0o600):
        raise AttachmentDenied("fixture file is not private, regular, and single-linked")
    return st.st_dev, st.st_ino


def _stat(fd: int, name: str) -> os.stat_result:
    return os.stat(name, dir_fd=fd, follow_symlinks=False)


def _root_fd(parent: int, name: str) -> int:
    return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)


def _fresh_file(root: int, name: str) -> int:
    return os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=root)


def _json(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _mac(key: bytes, data: bytes) -> str:
    # The raw AES key never serves directly as a marker MAC key. Domain separation
    # also prevents a ledger-row ciphertext from authenticating a filesystem pin.
    marker_key = hmac.digest(key, _SCHEMA.encode("ascii") + b"/marker-key", "sha256")
    return hmac.new(marker_key, data, hashlib.sha256).hexdigest()


def _identity(descriptor: FixtureDescriptor, key: bytes) -> FixtureLedgerIdentity:
    return FixtureLedgerIdentity(
        ledger_id=descriptor.ledger_id, instance_id=descriptor.instance_id, key=key
    )


def _payload(pin: FixturePin, genesis: str) -> dict:
    return {
        "schema": _SCHEMA, "descriptor": asdict(pin.descriptor), "root_name": pin.root_name,
        "parent": pin.parent, "root": pin.root, "marker": pin.marker,
        "database": pin.database, "database_digest": pin.database_digest, "genesis": genesis,
    }


def _sqlite_snapshot() -> bytes:
    db = sqlite3.connect(":memory:")
    try:
        # Deliberately not the legacy EventStore schema. This is an isolated genesis fixture.
        db.execute("CREATE TABLE fixture_genesis (format INTEGER PRIMARY KEY CHECK (format = 1))")
        db.execute("INSERT INTO fixture_genesis VALUES (1)")
        db.commit()
        return db.serialize()
    finally:
        db.close()


def _header(data: bytes) -> None:
    if len(data) < 100 or not data.startswith(_HEADER) or data[18:20] != b"\x01\x01":
        raise AttachmentDenied("unexpected fixture SQLite genesis header")


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        count = os.write(fd, view)
        if count <= 0:
            raise OSError("short fixture write")
        view = view[count:]


def _seal_fd(fd: int, raw: bytes) -> None:
    _write_all(fd, raw)
    os.fsync(fd)


def _read(root_fd: int, name: str, pin: tuple[int, int], limit: int) -> bytes:
    # Reject obviously wrong types before open, then verify again through the fd.
    if _file(_stat(root_fd, name)) != pin:
        raise AttachmentDenied("fixture path does not identify the pinned file")
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root_fd)
    try:
        st = os.fstat(fd)
        if _file(st) != pin or not (0 < st.st_size <= limit):
            raise AttachmentDenied("fixture file identity or size changed")
        blocks = bytearray()
        while len(blocks) <= limit:
            block = os.read(fd, min(65536, limit + 1 - len(blocks)))
            if not block:
                break
            blocks.extend(block)
        after = os.fstat(fd)
        if (len(blocks) != st.st_size or _file(after) != pin
                or (st.st_size, st.st_mtime_ns, st.st_ctime_ns)
                != (after.st_size, after.st_mtime_ns, after.st_ctime_ns)
                or _file(_stat(root_fd, name)) != pin):
            raise AttachmentDenied("fixture file changed during read")
        return bytes(blocks)
    finally:
        os.close(fd)


def _root_matches(parent_fd: int, root_fd: int, pin: FixturePin) -> None:
    if (_directory(os.fstat(parent_fd)) != pin.parent
            or _directory(os.fstat(root_fd)) != pin.root
            or _directory(_stat(parent_fd, pin.root_name)) != pin.root
            or set(os.listdir(root_fd)) != _FILES):
        raise AttachmentDenied("foreign fixture root or unexpected files")


def provision_genesis(parent_fd: int, descriptor: FixtureDescriptor, key: bytes) -> FixturePin:
    """Create a new root relative to the caller-pinned private scratch fd.

    Never adopts/repairs an existing root. After an interrupted creation the
    root is unusable; the fixture operator may quarantine it outside this API.
    """
    root_name = _validate(descriptor, key)
    if not hasattr(sqlite3.Connection, "serialize"):
        raise AttachmentDenied("fixture requires SQLite in-memory serialization (Python 3.11+)")
    try:
        parent = _directory(os.fstat(parent_fd))
        os.mkdir(root_name, 0o700, dir_fd=parent_fd)
        created = _directory(_stat(parent_fd, root_name))
        root_fd = _root_fd(parent_fd, root_name)
        try:
            if _directory(os.fstat(root_fd)) != created or os.listdir(root_fd):
                raise AttachmentDenied("fresh fixture root changed or is not empty")
            db = _sqlite_snapshot()
            _header(db)
            if len(db) > _MAX_DATABASE:
                raise AttachmentDenied("fixture snapshot too large")
            db_fd = _fresh_file(root_fd, _DATABASE)
            try:
                database = _file(os.fstat(db_fd))
                _seal_fd(db_fd, db)
            finally:
                os.close(db_fd)
            marker_fd = _fresh_file(root_fd, _MARKER)
            try:
                marker = _file(os.fstat(marker_fd))
                unsigned = FixturePin(
                    descriptor, root_name, parent, created, marker, database, "", _digest(db)
                )
                payload = _payload(unsigned, _identity(descriptor, key).genesis())
                raw = _json({"payload": payload, "mac": _mac(key, _json(payload))})
                _seal_fd(marker_fd, raw)
            finally:
                os.close(marker_fd)
            os.fsync(root_fd)
            os.fsync(parent_fd)
            pin = FixturePin(descriptor, root_name, parent, created, marker,
                             database, _digest(raw), unsigned.database_digest)
            attach_genesis(parent_fd, descriptor, key, pin)
            return pin
        finally:
            os.close(root_fd)
    except (OSError, sqlite3.Error, LedgerIdentityDenied):
        raise AttachmentDenied("could not provision an exclusive fixture root") from None


def attach_genesis(parent_fd: int, descriptor: FixtureDescriptor, key: bytes,
                   pin: FixturePin | None) -> bytes:
    """Return only the immutable bytes read from checked fds. No writable open."""
    root_name = _validate(descriptor, key)
    if type(pin) is not FixturePin or pin.descriptor != descriptor or pin.root_name != root_name:
        raise AttachmentDenied("independently retained fixture pin required")
    try:
        if _directory(os.fstat(parent_fd)) != pin.parent:
            raise AttachmentDenied("wrong parent for fixture pin")
        root_fd = _root_fd(parent_fd, root_name)
        try:
            _root_matches(parent_fd, root_fd, pin)
            raw = _read(root_fd, _MARKER, pin.marker, _MAX_MARKER)
            if not hmac.compare_digest(_digest(raw), pin.marker_digest):
                raise AttachmentDenied("fixture marker differs from the pinned marker")
            marker = json.loads(raw)
            if type(marker) is not dict or set(marker) != {"payload", "mac"} or raw != _json(marker):
                raise AttachmentDenied("fixture marker envelope is not canonical")
            payload = marker["payload"]
            genesis = payload["genesis"]
            canonical = _json(_payload(pin, genesis))
            if _json(payload) != canonical or not hmac.compare_digest(marker["mac"], _mac(key, canonical)):
                raise AttachmentDenied("fixture marker did not authenticate")
            _identity(descriptor, key).verify_genesis(genesis)
            db = _read(root_fd, _DATABASE, pin.database, _MAX_DATABASE)
            _header(db)
            if not hmac.compare_digest(_digest(db), pin.database_digest):
                raise AttachmentDenied("fixture database differs from the pinned genesis")
            _root_matches(parent_fd, root_fd, pin)
            if (_file(_stat(root_fd, _MARKER)), _file(_stat(root_fd, _DATABASE))) != (pin.marker, pin.database):
                raise AttachmentDenied("fixture objects changed during attach")
            return db
        finally:
            os.close(root_fd)
    except AttachmentDenied:
        raise
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        raise AttachmentDenied("fixture binding did not verify") from None
