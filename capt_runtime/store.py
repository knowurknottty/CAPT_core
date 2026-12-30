"""Transactional state store, event ledger, and outbox (ADR-0104, ADR-0105).

Single SQLite database, single transaction per command. Aggregate snapshot,
durable event, and outbox row are committed together or not at all. Dispatch
happens strictly after commit, driven by the outbox — never inline.

Ordering is by (stream_id, stream_version) within a stream and by
global_sequence across streams. Timestamps are descriptive only (ADR-0106).
"""

from __future__ import annotations
import contextlib

import hashlib
import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from .contracts import canonical_json, digest, require
from .state_security import AtRestProtector, harden_sqlite_path
from .errors import (
    ConcurrencyConflict,
    IdempotencyConflict,
    IntegrityViolation,
    NotFound,
)

SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS events (
    global_sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id        TEXT NOT NULL UNIQUE,
    stream_id       TEXT NOT NULL,
    stream_version  INTEGER NOT NULL,
    event_type      TEXT NOT NULL,
    schema_version  TEXT NOT NULL,
    envelope_json   TEXT NOT NULL,
    payload_digest  TEXT NOT NULL,
    chain_digest    TEXT NOT NULL,
    UNIQUE (stream_id, stream_version)
);

CREATE TABLE IF NOT EXISTS aggregates (
    stream_id   TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,
    version     INTEGER NOT NULL,
    state_json  TEXT NOT NULL,
    state_digest TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS outbox (
    event_id        TEXT PRIMARY KEY,
    global_sequence INTEGER NOT NULL,
    status          TEXT NOT NULL CHECK (status IN ('pending','dispatched')),
    attempts        INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS idempotency (
    idempotency_key      TEXT PRIMARY KEY,
    operation_fingerprint TEXT NOT NULL,
    command_id           TEXT NOT NULL,
    result_json          TEXT NOT NULL,
    global_sequence      INTEGER
);

CREATE TABLE IF NOT EXISTS checkpoints (
    checkpoint_id  TEXT PRIMARY KEY,
    manifest_json  TEXT NOT NULL,
    integrity_digest TEXT NOT NULL,
    global_sequence INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS security_rejections (
    rejection_id    TEXT PRIMARY KEY,
    timestamp       TEXT NOT NULL,
    rejection_kind  TEXT NOT NULL,
    source_ip       TEXT,
    actor_id        TEXT,
    details_json    TEXT NOT NULL
);

-- These encrypted local diagnostic projections are NOT chain events.
-- They never establish a verified model completion or allow replay.
CREATE TABLE IF NOT EXISTS provider_failure_diagnostics (
    driver_run_id TEXT PRIMARY KEY,
    record_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS council_receipts (
    council_id TEXT PRIMARY KEY,
    submission_digest TEXT NOT NULL,
    command_id TEXT NOT NULL,
    receipt_json TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_stream ON events (stream_id, stream_version);
CREATE INDEX IF NOT EXISTS idx_outbox_pending ON outbox (status, global_sequence);
CREATE INDEX IF NOT EXISTS idx_security_rejections ON security_rejections (rejection_kind, timestamp);
"""

GENESIS_CHAIN = "sha256:" + "0" * 64
# These variants belong only to the explicit private Meeting EventStore.
MEETING_EVENT_TYPES = frozenset({
    "MeetingLedgerBound", "MeetingConvened", "MeetingJoined",
    "MeetingContributionRecorded", "MeetingEnded",
})


def chain_next(previous: str, payload_digest: str, event_id: str) -> str:
    """Hash-chain link. Detects reordering, insertion, and truncation."""
    material = "%s|%s|%s" % (previous, payload_digest, event_id)
    return "sha256:" + hashlib.sha256(material.encode("utf-8")).hexdigest()


class AppendRequest(object):
    """One event to append inside a command transaction."""

    __slots__ = ("stream_id", "kind", "expected_version", "envelope", "state")

    def __init__(
        self,
        stream_id: str,
        kind: str,
        expected_version: int,
        envelope: Dict[str, Any],
        state: Dict[str, Any],
    ) -> None:
        self.stream_id = stream_id
        self.kind = kind
        self.expected_version = expected_version
        self.envelope = envelope
        self.state = state


class EventStore(object):
    """Transactional aggregate + ledger + outbox store."""

    def __init__(self, path: str, *, explicit_state_key: bytes | None = None) -> None:
        self.path = path
        if path != ":memory:":
            parent = Path(path).parent
            if not parent.exists():
                parent.mkdir(parents=True, exist_ok=True)
                try:
                    os.chmod(parent, 0o700)
                except OSError:
                    pass
        self._lock = threading.RLock()
        self._protector = AtRestProtector.for_path(path, explicit_key=explicit_state_key)
        self._conn = sqlite3.connect(
            path, isolation_level=None, check_same_thread=False, timeout=5.0
        )
        if path != ":memory:":
            self._harden_permissions()
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.row_factory = sqlite3.Row
        # Two runtime processes can open an empty ledger concurrently before
        # one has installed WAL/schema. SQLite serializes this initialization;
        # retry only the transient lock, never a SQL/schema failure.
        for attempt in range(20):
            try:
                self._conn.executescript(SCHEMA_SQL)
                break
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower() or attempt == 19:
                    self._conn.close()
                    raise
                time.sleep(0.05 * (attempt + 1))
        if path != ":memory:":
            self._migrate_plaintext_json()
            self._harden_permissions()
        self._subscribers: List[Callable[[Dict[str, Any]], None]] = []

    def _harden_permissions(self) -> None:
        """Restrict the SQLite database and sidecars to the owning user."""
        if self.path == ":memory:":
            return
        db = Path(self.path)
        for target in (db, db.with_name(db.name + "-wal"), db.with_name(db.name + "-shm")):
            if target.exists():
                try:
                    os.chmod(target, 0o600)
                except OSError:
                    pass

    @staticmethod
    def _json_context(table: str, column: str, key: str) -> str:
        return "%s.%s:%s" % (table, column, key)

    def _seal_json(self, value: Dict[str, Any], *, table: str, column: str, key: str) -> str:
        return self._protector.seal_text(
            canonical_json(value), context=self._json_context(table, column, key)
        )

    def _open_json(self, stored: str, *, table: str, column: str, key: str) -> Dict[str, Any]:
        clear = self._protector.open_text(
            stored, context=self._json_context(table, column, key)
        )
        return json.loads(clear)

    def _migrate_plaintext_json(self) -> None:
        specs = (
            ("events", "event_id", "envelope_json"),
            ("aggregates", "stream_id", "state_json"),
            ("idempotency", "idempotency_key", "result_json"),
            ("checkpoints", "checkpoint_id", "manifest_json"),
            ("security_rejections", "rejection_id", "details_json"),
        )
        changed = False
        with self.transaction() as conn:
            for table, key_col, value_col in specs:
                rows = conn.execute(
                    "SELECT %s, %s FROM %s" % (key_col, value_col, table)
                ).fetchall()
                for row in rows:
                    stored = str(row[value_col])
                    if not stored:
                        continue
                    context = self._json_context(table, value_col, str(row[key_col]))
                    if self._protector.is_sealed(stored):
                        self._protector.open_text(stored, context=context)
                        continue
                    sealed = self._protector.seal_text(
                        stored,
                        context=context,
                    )
                    conn.execute(
                        "UPDATE %s SET %s = ? WHERE %s = ?" % (table, value_col, key_col),
                        (sealed, row[key_col]),
                    )
                    changed = True
        if changed:
            with self._lock:
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                self._conn.execute("VACUUM")

    # -- lifecycle ---------------------------------------------------------

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def subscribe(self, handler: Callable[[Dict[str, Any]], None]) -> None:
        """Register a post-commit subscriber. Called only from dispatch()."""
        self._subscribers.append(handler)

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """IMMEDIATE transaction: write lock taken up front, no upgrade races."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
                self._conn.execute("COMMIT")
            except BaseException as original:
                # SQLITE_FULL, IOERR and several other errors can already
                # have rolled back the transaction. Do not mask the actual
                # cause with a second ROLLBACK. A failed COMMIT can also
                # leave a transaction active; clean that up before reuse.
                if self._conn.in_transaction:
                    try:
                        self._conn.execute("ROLLBACK")
                    except sqlite3.Error as rollback_error:
                        # Never let an uncertain transaction be reused.
                        try:
                            self._conn.close()
                        except sqlite3.Error:
                            pass
                        if hasattr(original, "add_note"):
                            original.add_note("EventStore rollback failed; connection closed: "
                                              + type(rollback_error).__name__)
                raise

    # -- reads -------------------------------------------------------------

    def aggregate_version(self, stream_id: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT version FROM aggregates WHERE stream_id = ?", (stream_id,)
            ).fetchone()
            return int(row["version"]) if row else 0

    def load_state(self, stream_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT stream_id, state_json FROM aggregates WHERE stream_id = ?", (stream_id,)
            ).fetchone()
            return self._open_json(
                row["state_json"], table="aggregates", column="state_json", key=row["stream_id"]
            ) if row else None

    def require_state(self, stream_id: str) -> Dict[str, Any]:
        state = self.load_state(stream_id)
        if state is None:
            raise NotFound("no aggregate at stream %s" % stream_id)
        return state

    def head_sequence(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT MAX(global_sequence) AS m FROM events").fetchone()
            return int(row["m"]) if row and row["m"] is not None else 0

    def head_chain(self) -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT chain_digest FROM events ORDER BY global_sequence DESC LIMIT 1"
            ).fetchone()
            return row["chain_digest"] if row else GENESIS_CHAIN

    def read_events(self, after_sequence: int = 0) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT event_id, envelope_json FROM events WHERE global_sequence > ? "
                "ORDER BY global_sequence ASC",
                (after_sequence,),
            ).fetchall()
            return [self._open_json(
                r["envelope_json"], table="events", column="envelope_json", key=r["event_id"]
            ) for r in rows]

    def read_recent_events(
        self, after_sequence: int = 0, limit: int = 250
    ) -> List[Dict[str, Any]]:
        """Return the newest bounded event window in chronological order."""
        bounded = max(0, int(limit))
        if bounded == 0:
            return []
        with self._lock:
            rows = self._conn.execute(
                "SELECT event_id, envelope_json FROM events WHERE global_sequence > ? "
                "ORDER BY global_sequence DESC LIMIT ?",
                (after_sequence, bounded),
            ).fetchall()
        decoded = [self._open_json(
            r["envelope_json"], table="events", column="envelope_json", key=r["event_id"]
        ) for r in rows]
        decoded.reverse()
        return decoded

    def read_stream(self, stream_id: str) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT event_id, envelope_json FROM events WHERE stream_id = ? "
                "ORDER BY stream_version ASC",
                (stream_id,),
            ).fetchall()
            return [self._open_json(
                r["envelope_json"], table="events", column="envelope_json", key=r["event_id"]
            ) for r in rows]

    def all_aggregates(self) -> List[Tuple[str, str, int]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT stream_id, kind, version FROM aggregates ORDER BY stream_id"
            ).fetchall()
            return [(r["stream_id"], r["kind"], int(r["version"])) for r in rows]

    def pending_outbox(self) -> List[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT o.event_id FROM outbox o LEFT JOIN events e ON e.event_id=o.event_id "
                "WHERE o.status = 'pending' AND (e.stream_id IS NULL OR e.stream_id != 'offline_probe-manhattan-r0') "
                "ORDER BY o.global_sequence ASC"
            ).fetchall()
            return [r["event_id"] for r in rows]

    def find_idempotent(self, key: str) -> Optional[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(
                "SELECT * FROM idempotency WHERE idempotency_key = ?", (key,)
            ).fetchone()

    def idempotent_result(self, key: str) -> Optional[Dict[str, Any]]:
        """Return a defensive copy of a durable command receipt."""
        row = self.find_idempotent(key)
        return self._open_json(
            row["result_json"], table="idempotency", column="result_json", key=key
        ) if row is not None else None

    def claim_command(self, idempotency_key: str, operation_fingerprint: str,
                      command_id: str) -> Dict[str, Any]:
        """Durably admit one long-running command before its external boundary.

        The idempotency table is Core's existing command authority.  Long-running
        commands cannot wait until their final event transaction to claim a key:
        a duplicate arriving during execution must discover the durable admission,
        not race aggregate creation.  A claim is intentionally an in-progress
        receipt, never proof of external completion.
        """
        with self.transaction() as conn:
            prior = conn.execute(
                "SELECT * FROM idempotency WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone()
            if prior is not None:
                if prior["operation_fingerprint"] != operation_fingerprint:
                    raise IdempotencyConflict(
                        "idempotency key %r reused with a different operation fingerprint"
                        % idempotency_key
                    )
                result = self._open_json(
                    prior["result_json"], table="idempotency", column="result_json",
                    key=idempotency_key,
                )
                result["status"] = "idempotent" if result.get("status") != "in_progress" else "in_progress"
                result["replayed"] = True
                return result
            result = {
                "commandId": command_id, "status": "in_progress", "replayed": False,
                "eventIds": [], "globalSequences": [], "streamVersions": [],
            }
            conn.execute(
                "INSERT INTO idempotency (idempotency_key, operation_fingerprint, command_id, result_json, global_sequence) VALUES (?,?,?,?,NULL)",
                (idempotency_key, operation_fingerprint, command_id,
                 self._seal_json(result, table="idempotency", column="result_json", key=idempotency_key)),
            )
            return result

    def complete_claimed_command(self, idempotency_key: str, operation_fingerprint: str,
                                 result: Dict[str, Any]) -> None:
        """Replace an admitted command's provisional receipt with its outcome."""
        with self.transaction() as conn:
            prior = conn.execute(
                "SELECT operation_fingerprint FROM idempotency WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone()
            if prior is None or prior["operation_fingerprint"] != operation_fingerprint:
                raise IdempotencyConflict("cannot complete an unowned command admission")
            conn.execute(
                "UPDATE idempotency SET result_json = ? WHERE idempotency_key = ?",
                (self._seal_json(result, table="idempotency", column="result_json", key=idempotency_key), idempotency_key),
            )

    # -- encrypted, explicitly non-chain diagnostic projections ------------
    def store_provider_failure_diagnostic(self, driver_run_id: str, record: Dict[str, Any]) -> None:
        """One immutable, non-secret failure record per DriverRun."""
        if not isinstance(driver_run_id, str) or not driver_run_id.startswith("dr-"):
            raise ValueError("INVALID_PROVIDER_DIAGNOSTIC_RUN_ID")
        with self.transaction() as conn:
            prior = conn.execute(
                "SELECT record_json FROM provider_failure_diagnostics WHERE driver_run_id=?",
                (driver_run_id,),
            ).fetchone()
            if prior:
                existing = self._open_json(prior["record_json"], table="provider_failure_diagnostics",
                                           column="record_json", key=driver_run_id)
                if existing != record:
                    raise IdempotencyConflict("PROVIDER_FAILURE_ALREADY_RECORDED")
                return
            conn.execute(
                "INSERT INTO provider_failure_diagnostics(driver_run_id,record_json) VALUES (?,?)",
                (driver_run_id, self._seal_json(record, table="provider_failure_diagnostics",
                                                column="record_json", key=driver_run_id)),
            )

    def get_provider_failure_diagnostic(self, driver_run_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT record_json FROM provider_failure_diagnostics WHERE driver_run_id=?",
                (driver_run_id,),
            ).fetchone()
            return self._open_json(row["record_json"], table="provider_failure_diagnostics",
                                   column="record_json", key=driver_run_id) if row else None

    def begin_council_receipt(
        self, council_id: str, submission_digest: str, command_id: str,
        members: List[Dict[str, Any]], timestamp: str,
    ) -> Tuple[Dict[str, Any], bool]:
        """Atomically claim a council ID BEFORE any cohort is dispatched."""
        if not council_id or len(council_id) > 128 or not isinstance(command_id, str):
            raise ValueError("INVALID_COUNCIL_ID")
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT submission_digest,receipt_json FROM council_receipts WHERE council_id=?",
                (council_id,),
            ).fetchone()
            if row:
                if row["submission_digest"] != submission_digest:
                    raise IdempotencyConflict("COUNCIL_ID_REUSED_DIFFERENT_SUBMISSION")
                old = self._open_json(row["receipt_json"], table="council_receipts",
                                      column="receipt_json", key=council_id)
                return old, False
            record = {
                "schemaVersion": "capt.council-receipt.v1",
                "councilId": council_id,
                "submissionDigest": submission_digest,
                "commandId": command_id,
                "state": "in_progress",
                "createdAt": timestamp,
                "updatedAt": timestamp,
                "cohorts": [
                    {"cohortId": member["cohortId"], "driverRunId": member["driverRunId"],
                     "status": "pending"} for member in members
                ],
                "complete": False,
                "replayForbidden": True,
                "durability": "encrypted_local_projection_not_event_chain",
            }
            conn.execute(
                "INSERT INTO council_receipts(council_id,submission_digest,command_id,receipt_json) "
                "VALUES (?,?,?,?)",
                (council_id, submission_digest, command_id,
                 self._seal_json(record, table="council_receipts",
                                 column="receipt_json", key=council_id)),
            )
            return record, True

    def record_council_member_receipt(
        self, council_id: str, member: Dict[str, Any], timestamp: str,
    ) -> Dict[str, Any]:
        """Persist each cohort immediately; safe under concurrent completions."""
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT receipt_json FROM council_receipts WHERE council_id=?", (council_id,)
            ).fetchone()
            if row is None:
                raise NotFound("COUNCIL_RECEIPT_NOT_FOUND")
            receipt = self._open_json(row["receipt_json"], table="council_receipts",
                                      column="receipt_json", key=council_id)
            matched = [i for i, x in enumerate(receipt["cohorts"])
                       if x["cohortId"] == member["cohortId"]]
            if len(matched) != 1:
                raise IntegrityViolation("COUNCIL_MEMBER_NOT_IN_ADMITTED_MANIFEST")
            position = matched[0]
            previous = receipt["cohorts"][position]
            if previous.get("status") != "pending":
                if previous == member:
                    return receipt
                raise IdempotencyConflict("COUNCIL_MEMBER_RECEIPT_IMMUTABLE")
            receipt["cohorts"][position] = dict(member)
            receipt["updatedAt"] = timestamp
            receipt["complete"] = all(x["status"] != "pending" for x in receipt["cohorts"])
            if receipt["complete"]:
                receipt["state"] = "terminal"
            conn.execute(
                "UPDATE council_receipts SET receipt_json=? WHERE council_id=?",
                (self._seal_json(receipt, table="council_receipts",
                                 column="receipt_json", key=council_id), council_id),
            )
            return receipt

    def get_council_receipt(self, council_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT receipt_json FROM council_receipts WHERE council_id=?", (council_id,)
            ).fetchone()
            return self._open_json(row["receipt_json"], table="council_receipts",
                                   column="receipt_json", key=council_id) if row else None

    # -- the single write path --------------------------------------------

    @contextlib.contextmanager
    def authority_section(self):
        """Hold the store lock across a check-then-consume authority sequence.

        Reentrant (RLock): nested ``commit_command`` calls inside the section
        are safe. Used by admission paths that must revalidate approval expiry
        against wall-clock time immediately before the atomic consumption
        commit, with no interleaving writer in between.
        """
        with self._lock:
            yield self




    def _validate_event_admission(self, append: AppendRequest, envelope: Dict[str, Any]) -> None:
        """The default EventStore does not host private meeting streams."""
        if (
            append.stream_id.startswith("meeting-")
            or envelope["streamId"].startswith("meeting-")
            or envelope["eventType"] in MEETING_EVENT_TYPES
            or envelope["payload"]["eventType"] in MEETING_EVENT_TYPES
        ):
            raise IntegrityViolation("meeting event requires a bound private ledger")
        from .manifest_probe_runtime import STREAM, KIND_STREAM, EVENTS, reduce_event, validate_context
        relevant = (append.stream_id.startswith("offline_probe-")
                    or envelope["streamId"].startswith("offline_probe-")
                    or append.kind == KIND_STREAM or envelope["eventType"] in EVENTS
                    or envelope["payload"]["eventType"] in EVENTS)
        if relevant:
            if not (append.stream_id == envelope["streamId"] == STREAM
                    and append.kind == KIND_STREAM and envelope["eventType"] in EVENTS
                    and envelope["payload"]["eventType"] == envelope["eventType"]):
                raise IntegrityViolation("offline probe event/stream mismatch")
            from .manifest_phase_runtime import deny_r0_overlap,account_states
            deny_r0_overlap(envelope["payload"],account_states(self))
            current = self.load_state(STREAM)
            validate_context(current, envelope, self.load_state, self.aggregate_version)
            expected = reduce_event(current, envelope["payload"])
            if expected != append.state:
                raise IntegrityViolation("offline probe state does not follow event")

        # P1a/P1b/P2 share the same pure reducer in replay and insertion.
        # Never accept a caller-computed projection at the storage boundary.
        from .manifest_phase_runtime import validate_context as phase_context,account_states,ACCOUNT_ACTIVE,GENERATION_OBSERVATIONS
        from .aggregates.manifest_phase import (EVENTS as PHASE_EVENTS,
            KIND_STREAM as PHASE_KIND, stream_id as phase_stream, reduce_event as phase_reduce)
        phase_relevant = (append.stream_id.startswith("manifest_phase-")
                          or envelope["streamId"].startswith("manifest_phase-")
                          or append.kind == PHASE_KIND or envelope["eventType"] in PHASE_EVENTS
                          or envelope["payload"]["eventType"] in PHASE_EVENTS)
        if phase_relevant:
            if not (append.kind == PHASE_KIND and envelope["eventType"] in PHASE_EVENTS
                    and envelope["payload"]["eventType"] == envelope["eventType"]
                    and append.stream_id == envelope["streamId"]
                    == phase_stream(envelope["payload"]["grantId"])):
                raise IntegrityViolation("manifest phase event/stream mismatch")
            payload=envelope["payload"]
            observations=getattr(self,"_manifest_validation_observations",{})
            owners=getattr(self,"_manifest_phase_owners",{})
            typ=envelope["eventType"]
            if typ in {"ManifestPhaseClosed","ManifestPhaseRecovered"} and (
                    any(k[0]==payload["grantId"] for k in observations) or
                    any(k[0]==payload["grantId"] for k in owners)):
                raise IntegrityViolation("manifest phase has an active host owner")
            if typ in {"ManifestPhaseStarted","ManifestPhaseReservationReleased"} and (
                    payload["grantId"],payload["attemptId"]) in observations:
                raise IntegrityViolation("manifest phase has an active prompt owner")
            if ((typ=="ManifestPhaseStarted" and ("preparedRequestDigest" in payload or "transportKind" in payload)) or
                    (typ in {"ManifestPhaseWireChunk","ManifestPhaseWireClosed"} and payload.get("recordPolicy") in {2,3})):
                from .offline_probe_pipe import OfflinePipe
                from .offline_probe_http import OfflineHTTPRequest
                owner=owners.get((payload["grantId"],payload["attemptId"]))
                if type(owner) not in {OfflinePipe,OfflineHTTPRequest}:
                    raise IntegrityViolation("prepared request requires transport owner")
                if typ=="ManifestPhaseStarted" and ((payload.get("transportKind")=="local_tls")!=(type(owner) is OfflineHTTPRequest)):
                    raise IntegrityViolation("manifest HTTP transport mismatch")
            if typ=="ManifestPhaseHTTPHeadObserved" or (typ=="ManifestPhaseWireClosed" and "httpComplete" in payload):
                if observations.get((payload["grantId"],payload["attemptId"]))!={k:v for k,v in payload.items() if k not in {"nowEpoch","generationConflicts"}}:
                    raise IntegrityViolation("manifest HTTP observation requires trusted host owner")
            if typ in {"ManifestPhaseValidationObserved","ManifestPhaseArtifactSettled","ManifestPhasePromptPrepared","ManifestPhaseRecordLookupStarted","ManifestPhaseRecordLookupObserved","ManifestPhaseLateRecordLookupStarted","ManifestPhaseLateRecordLookupObserved"}:
                payload=envelope["payload"]
                key=(payload["grantId"],payload["attemptId"])
                observation={k:v for k,v in payload.items() if k not in {"nowEpoch","generationConflicts"}}
                if getattr(self,"_manifest_validation_observations",{}).get(key)!=observation:
                    raise IntegrityViolation("manifest validation observation requires trusted host owner")
            if typ in {"ManifestPhaseRecordWaitExpired","ManifestPhaseLateRecordLookupAbandoned"} and (payload["grantId"],payload["attemptId"]) in observations:
                raise IntegrityViolation("manifest record lookup is active")
            current = self.load_state(append.stream_id)
            if typ in ACCOUNT_ACTIVE and payload.get("accountPolicy")!=2:
                raise IntegrityViolation("manifest phase account policy required")
            if typ in ACCOUNT_ACTIVE and payload.get("generationPolicy")!=2:
                raise IntegrityViolation("manifest phase generation policy required")
            if typ in ACCOUNT_ACTIVE and payload.get("lineagePolicy")!=1:
                raise IntegrityViolation("manifest phase lineage policy required")
            if typ in GENERATION_OBSERVATIONS and "generationConflicts" not in payload:
                raise IntegrityViolation("manifest generation conflict observation required")
            if typ=="ManifestPhaseRecovered" and payload.get("recoveryPolicy")!=7:
                raise IntegrityViolation("manifest phase current recovery policy required")
            if typ=="ManifestPhaseWireClosed" and "httpComplete" in payload and payload.get("httpEndingPolicy")!=2:
                raise IntegrityViolation("manifest phase current HTTP ending policy required")
            phase_context(current, envelope, self.load_state, account_states(self))
            if phase_reduce(current, envelope["payload"]) != append.state:
                raise IntegrityViolation("manifest phase state does not follow event")

    def commit_command(
        self,
        appends: List[AppendRequest],
        idempotency_key: str,
        operation_fingerprint: str,
        command_id: str,
        *, expected_versions: Optional[Dict[str, int]] = None,
        authority_precommit: Optional[Callable[[], None]] = None,
    ) -> Dict[str, Any]:
        """Steps 1-6 of the transaction rule, atomically.

        Aggregate snapshots, durable events, outbox rows, and the idempotency
        record are written in ONE transaction. Nothing is dispatched here:
        publication happens only in dispatch(), strictly after commit
        (spec invariant 10).

        Returns the recorded result. A replayed idempotency key returns the
        ORIGINAL result without writing anything (ADR-0108).
        """
        with self._lock:
            prior = self.find_idempotent(idempotency_key)
            if prior is not None:
                if prior["operation_fingerprint"] != operation_fingerprint:
                    raise IdempotencyConflict(
                        "idempotency key %r reused with a different operation "
                        "fingerprint (stored %s, offered %s)"
                        % (
                            idempotency_key,
                            prior["operation_fingerprint"],
                            operation_fingerprint,
                        )
                    )
                replayed = self._open_json(
                    prior["result_json"], table="idempotency", column="result_json",
                    key=idempotency_key,
                )
                replayed["status"] = "idempotent"
                replayed["replayed"] = True
                return replayed

            with self.transaction() as conn:
                # Re-check inside the write lock: another process may have
                # committed the same key between the read above and BEGIN.
                again = conn.execute(
                    "SELECT * FROM idempotency WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                if again is not None:
                    if again["operation_fingerprint"] != operation_fingerprint:
                        raise IdempotencyConflict(
                            "idempotency key %r reused with a different operation "
                            "fingerprint" % idempotency_key
                        )
                    replayed = self._open_json(
                        again["result_json"], table="idempotency", column="result_json",
                        key=idempotency_key,
                    )
                    replayed["status"] = "idempotent"
                    replayed["replayed"] = True
                    return replayed

                # Read-only authority streams are guarded in the same write
                # transaction as the effect ledger. A concurrent revocation
                # cannot slip between snapshot validation and commit.
                for stream_id, expected in (expected_versions or {}).items():
                    row = conn.execute(
                        "SELECT version FROM aggregates WHERE stream_id = ?", (stream_id,)
                    ).fetchone()
                    actual = int(row["version"]) if row else 0
                    if actual != expected:
                        raise ConcurrencyConflict(stream_id, expected, actual)

                if authority_precommit is not None:
                    authority_precommit()

                chain = self.head_chain()
                written: List[Dict[str, Any]] = []

                for append in appends:
                    row = conn.execute(
                        "SELECT version FROM aggregates WHERE stream_id = ?",
                        (append.stream_id,),
                    ).fetchone()
                    actual = int(row["version"]) if row else 0
                    if actual != append.expected_version:
                        raise ConcurrencyConflict(
                            append.stream_id, append.expected_version, actual
                        )

                    next_version = actual + 1
                    envelope = dict(append.envelope)
                    envelope["streamVersion"] = next_version

                    # payloadDigest binds the payload to the envelope. It is
                    # computed here, never accepted from a caller.
                    envelope["payloadDigest"] = digest(envelope["payload"])

                    cursor = conn.execute(
                        "INSERT INTO events (event_id, stream_id, stream_version, "
                        "event_type, schema_version, envelope_json, payload_digest, "
                        "chain_digest) VALUES (?,?,?,?,?,?,?,?)",
                        (
                            envelope["eventId"],
                            append.stream_id,
                            next_version,
                            envelope["eventType"],
                            envelope["schemaVersion"],
                            "",  # rewritten below once globalSequence is known
                            envelope["payloadDigest"],
                            "",
                        ),
                    )
                    global_sequence = int(cursor.lastrowid or 0)
                    envelope["globalSequence"] = global_sequence

                    # Validate the FINAL envelope against the generated
                    # contract before it becomes durable. An invalid event can
                    # never reach the ledger.
                    require("EventEnvelope", envelope)
                    self._validate_event_admission(append, envelope)

                    chain = chain_next(chain, envelope["payloadDigest"], envelope["eventId"])
                    conn.execute(
                        "UPDATE events SET envelope_json = ?, chain_digest = ? "
                        "WHERE global_sequence = ?",
                        (self._seal_json(
                            envelope, table="events", column="envelope_json", key=envelope["eventId"]
                         ), chain, global_sequence),
                    )

                    state_json = self._seal_json(
                        append.state, table="aggregates", column="state_json", key=append.stream_id
                    )
                    conn.execute(
                        "INSERT INTO aggregates (stream_id, kind, version, state_json, "
                        "state_digest) VALUES (?,?,?,?,?) "
                        "ON CONFLICT(stream_id) DO UPDATE SET version=excluded.version, "
                        "state_json=excluded.state_json, state_digest=excluded.state_digest",
                        (
                            append.stream_id,
                            append.kind,
                            next_version,
                            state_json,
                            digest(append.state),
                        ),
                    )

                    # This scratch stream is ledger-only, not a publishable
                    # capability/event feed; admission already binds its kind.
                    if append.stream_id != "offline_probe-manhattan-r0":
                        conn.execute(
                            "INSERT INTO outbox (event_id, global_sequence, status, attempts) "
                            "VALUES (?,?, 'pending', 0)",
                            (envelope["eventId"], global_sequence),
                        )

                    written.append(envelope)

                result = {
                    "commandId": command_id,
                    "status": "applied",
                    "eventIds": [e["eventId"] for e in written],
                    "globalSequences": [e["globalSequence"] for e in written],
                    "streamVersions": [
                        {"streamId": e["streamId"], "version": e["streamVersion"]}
                        for e in written
                    ],
                    "replayed": False,
                }

                conn.execute(
                    "INSERT INTO idempotency (idempotency_key, operation_fingerprint, "
                    "command_id, result_json, global_sequence) VALUES (?,?,?,?,?)",
                    (
                        idempotency_key,
                        operation_fingerprint,
                        command_id,
                        self._seal_json(
                            result, table="idempotency", column="result_json", key=idempotency_key
                        ),
                        written[-1]["globalSequence"] if written else None,
                    ),
                )
                if authority_precommit is not None:
                    authority_precommit()

            return result

    # -- post-commit dispatch ---------------------------------------------

    def dispatch(self) -> int:
        """Deliver committed events to subscribers, then mark dispatched.

        At-least-once by construction: a crash between handler success and the
        status update replays the handler. Subscribers must be idempotent;
        the conformance suite asserts a replayed dispatch produces no
        duplicate subscriber effect (ADR-0105).
        """
        delivered = 0
        for event_id in self.pending_outbox():
            with self._lock:
                row = self._conn.execute(
                    "SELECT event_id, envelope_json, stream_id FROM events WHERE event_id = ?", (event_id,)
                ).fetchone()
                if row is None:
                    raise IntegrityViolation(
                        "outbox references event %s with no ledger row" % event_id
                    )
                if row["stream_id"] == "offline_probe-manhattan-r0":
                    # Defense in depth for historical pending rows; do not
                    # dispatch or mark delivered anything from this stream.
                    continue
                envelope = self._open_json(
                    row["envelope_json"], table="events", column="envelope_json", key=row["event_id"]
                )
            for handler in self._subscribers:
                handler(envelope)
            with self.transaction() as conn:
                conn.execute(
                    "UPDATE outbox SET status = 'dispatched', attempts = attempts + 1 "
                    "WHERE event_id = ?",
                    (event_id,),
                )
            delivered += 1
        return delivered

    # -- integrity ---------------------------------------------------------

    def verify_chain(self) -> str:
        """Recompute the ledger hash chain. Raises on any mismatch."""
        chain = GENESIS_CHAIN
        with self._lock:
            rows = self._conn.execute(
                "SELECT event_id, payload_digest, chain_digest, envelope_json, "
                "global_sequence, stream_id, stream_version FROM events "
                "ORDER BY global_sequence ASC"
            ).fetchall()
        last_by_stream: Dict[str, int] = {}
        for row in rows:
            envelope = self._open_json(
                row["envelope_json"], table="events", column="envelope_json", key=row["event_id"]
            )
            recomputed_payload = digest(envelope["payload"])
            if recomputed_payload != row["payload_digest"]:
                raise IntegrityViolation(
                    "payload digest mismatch at event %s" % row["event_id"]
                )
            chain = chain_next(chain, row["payload_digest"], row["event_id"])
            if chain != row["chain_digest"]:
                raise IntegrityViolation(
                    "ledger chain broken at global_sequence %d" % row["global_sequence"]
                )
            previous = last_by_stream.get(row["stream_id"], 0)
            if row["stream_version"] != previous + 1:
                raise IntegrityViolation(
                    "stream %s versions not monotonic: %d follows %d"
                    % (row["stream_id"], row["stream_version"], previous)
                )
            last_by_stream[row["stream_id"]] = row["stream_version"]
        return chain

    def save_checkpoint(self, manifest: Dict[str, Any]) -> None:
        with self.transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO checkpoints (checkpoint_id, manifest_json, "
                "integrity_digest, global_sequence) VALUES (?,?,?,?)",
                (
                    manifest["checkpointId"],
                    self._seal_json(
                        manifest, table="checkpoints", column="manifest_json", key=manifest["checkpointId"]
                    ),
                    manifest["integrityDigest"],
                    manifest["ledgerPosition"]["globalSequence"],
                ),
            )

    def load_checkpoint(self, checkpoint_id: str) -> Dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT checkpoint_id, manifest_json FROM checkpoints WHERE checkpoint_id = ?",
                (checkpoint_id,),
            ).fetchone()
            if row is None:
                raise NotFound("no checkpoint %s" % checkpoint_id)
            return self._open_json(
                row["manifest_json"], table="checkpoints", column="manifest_json", key=row["checkpoint_id"]
            )

    def latest_checkpoint(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT checkpoint_id, manifest_json FROM checkpoints ORDER BY global_sequence DESC, rowid DESC LIMIT 1"
            ).fetchone()
            return self._open_json(
                row["manifest_json"], table="checkpoints", column="manifest_json", key=row["checkpoint_id"]
            ) if row else None

    def list_checkpoints(self, limit: int = 20) -> List[Dict[str, Any]]:
        """Summarise checkpoints newest-first, from the table's own columns.

        Only the indexed columns are read here. ``createdAt`` and
        ``recoveryState`` live inside the sealed manifest, so a caller that needs
        them must load the manifest explicitly — this method never opens one.
        Ordered exactly as :meth:`latest_checkpoint`.
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT checkpoint_id, integrity_digest, global_sequence "
                "FROM checkpoints ORDER BY global_sequence DESC, rowid DESC LIMIT ?",
                (max(0, int(limit)),),
            ).fetchall()
        return [
            {
                "checkpointId": row["checkpoint_id"],
                "integrityDigest": row["integrity_digest"],
                "globalSequence": row["global_sequence"],
            }
            for row in rows
        ]

    def record_security_rejection(
        self,
        rejection_id: str,
        rejection_kind: str,
        details: Dict[str, Any],
        source_ip: Optional[str] = None,
        actor_id: Optional[str] = None,
        timestamp: Optional[str] = None,
    ) -> None:
        """Append one non-secret security rejection to the durable audit trail."""
        ts = timestamp or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO security_rejections "
                "(rejection_id, timestamp, rejection_kind, source_ip, actor_id, details_json) "
                "VALUES (?,?,?,?,?,?)",
                (rejection_id, ts, rejection_kind, source_ip, actor_id,
                 self._seal_json(
                     details, table="security_rejections", column="details_json", key=rejection_id
                 )),
            )

    def list_security_rejections(self, limit: int = 100) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT rejection_id, timestamp, rejection_kind, source_ip, actor_id, details_json "
                "FROM security_rejections ORDER BY timestamp DESC, rowid DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            {
                "rejectionId": row["rejection_id"],
                "timestamp": row["timestamp"],
                "rejectionKind": row["rejection_kind"],
                "sourceIp": row["source_ip"],
                "actorId": row["actor_id"],
                "details": self._open_json(
                    row["details_json"], table="security_rejections", column="details_json",
                    key=row["rejection_id"],
                ),
            }
            for row in rows
        ]
