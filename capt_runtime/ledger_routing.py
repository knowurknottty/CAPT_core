"""In-process ledger separation fixture. Not an IPC or authorization service."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import os
import re
import stat
from tempfile import TemporaryDirectory
from types import MappingProxyType

from .contracts import digest
from .replay import ledger_identity_to_sequence
from .store import EventStore


class LedgerRouteDenied(ValueError):
    pass


def _identifier(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9-]{0,62}", value) is not None


@dataclass(frozen=True)
class LedgerRoute:
    namespace: str
    ledger_id: str
    audience: str


@dataclass(frozen=True)
class LedgerEvidenceRef:
    """Source identity only. No copied event data, authority, or side effects."""

    source_ledger_id: str
    source_event_id: str
    source_sequence: int
    source_chain_digest: str
    source_payload_digest: str


class LedgerRoutingFixture:
    """Create only new ledgers under one private scratch directory.

    Registry entries and caller audience assertions must come from trusted
    fixture setup. This API does not authenticate arbitrary caller strings.
    No supplied paths, connectors, RuntimeService adapters or dispatchers.
    """

    def __init__(self, routes: tuple[LedgerRoute, ...]) -> None:
        registered: dict[str, LedgerRoute] = {}
        ids: set[str] = set()
        for route in routes:
            if (
                type(route) is not LedgerRoute
                or not all(_identifier(v) for v in (route.namespace, route.ledger_id, route.audience))
                or route.namespace in registered
                or route.ledger_id in ids
            ):
                raise LedgerRouteDenied("invalid or duplicate fixture route")
            registered[route.namespace] = route
            ids.add(route.ledger_id)
        if not registered:
            raise LedgerRouteDenied("empty fixture registry")
        if not os.environ.get("CAPT_STATE_KEY_B64", "").strip():
            raise LedgerRouteDenied("explicit process-local fixture key required")
        self._routes = MappingProxyType(registered)
        self._scratch = TemporaryDirectory(prefix="capt-ledger-fixture-")
        self._root = Path(self._scratch.name).resolve(strict=True)
        self._root_identity = self._identity(self._root, directory=True)
        self._dirs: dict[str, tuple[int, int]] = {}
        self._stores: dict[str, EventStore] = {}
        self._files: dict[str, tuple[int, int]] = {}
        self._closed = False
        try:
            for route in registered.values():
                directory = self._root / route.namespace
                directory.mkdir(mode=0o700)
                self._dirs[route.namespace] = self._identity(directory, directory=True)
                db = directory / "runtime.db"
                self._stores[route.namespace] = EventStore(str(db))
                self._files[route.namespace] = self._identity(db)
        except BaseException:
            self.close()
            raise

    @staticmethod
    def _identity(path: Path, *, directory: bool = False) -> tuple[int, int]:
        try:
            st = path.lstat()
        except OSError as exc:
            raise LedgerRouteDenied("fixture storage unavailable") from exc
        if (
            st.st_mode & 0o077
            or (not stat.S_ISDIR(st.st_mode) if directory
                else not stat.S_ISREG(st.st_mode) or st.st_nlink != 1)
        ):
            raise LedgerRouteDenied("fixture storage identity mismatch")
        return st.st_dev, st.st_ino

    def select(self, namespace: str, *, audience: str) -> EventStore:
        """Return the one authorized fixture store; no default or fallback."""
        if self._closed or not _identifier(namespace) or not _identifier(audience):
            raise LedgerRouteDenied("explicit fixture route and audience required")
        route = self._routes.get(namespace)
        if route is None or route.audience != audience:
            raise LedgerRouteDenied("fixture route denied")
        directory = self._root / namespace
        if (
            self._identity(self._root, directory=True) != self._root_identity
            or self._identity(directory, directory=True) != self._dirs[namespace]
            or self._identity(directory / "runtime.db") != self._files[namespace]
        ):
            raise LedgerRouteDenied("fixture storage identity mismatch")
        for name in ("runtime.db-wal", "runtime.db-shm", "runtime.db-journal"):
            path = directory / name
            try:
                path.lstat()
            except FileNotFoundError:
                continue
            self._identity(path)
        return self._stores[namespace]

    def evidence_ref(self, namespace: str, *, audience: str, sequence: int) -> LedgerEvidenceRef:
        if type(sequence) is not int or sequence <= 0:
            raise LedgerRouteDenied("positive event sequence required")
        store = self.select(namespace, audience=audience)
        if sequence > store.head_sequence():
            raise LedgerRouteDenied("fixture event unavailable")
        prefix = ledger_identity_to_sequence(store, sequence)
        events = store.read_events(after_sequence=sequence - 1)
        event = events[0] if events else None
        if (
            event is None
            or event["globalSequence"] != sequence
            or event["eventId"] != prefix["eventId"]
            or event["payloadDigest"] != digest(event["payload"])
        ):
            raise LedgerRouteDenied("fixture event identity mismatch")
        return LedgerEvidenceRef(
            self._routes[namespace].ledger_id, prefix["eventId"], sequence,
            prefix["chainDigest"], event["payloadDigest"],
        )

    def verify_evidence_ref(self, namespace: str, *, audience: str, ref: LedgerEvidenceRef) -> bool:
        """Require source read authority. Verification does not import anything."""
        self.select(namespace, audience=audience)
        if type(ref) is not LedgerEvidenceRef or ref.source_ledger_id != self._routes[namespace].ledger_id:
            return False
        return ref == self.evidence_ref(namespace, audience=audience, sequence=ref.source_sequence)

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            for store in self._stores.values():
                store.close()
            self._scratch.cleanup()

    def __enter__(self) -> LedgerRoutingFixture:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
