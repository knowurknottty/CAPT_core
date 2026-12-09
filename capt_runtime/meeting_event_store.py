"""Opt-in, private EventStore fixture adapter for an authenticated owner.

No RuntimeService route, default startup, or outbox consumer is registered.
The caller must already own a bound scratch scope and a dedicated fixture key.
"""

from __future__ import annotations

import base64
import hashlib
import os
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import stat
from typing import Any

from . import commands
from .aggregates.meeting_state import (
    ArenaSubject, Contribute, Convene, CouncilSubject, End, EndReason, Join,
    MeetingError, MeetingEvent, MeetingState, apply_event, identifier, integer, meeting_identifier,
)
from .arena2_clawroulette import ArenaCampaignIdentity
from .contracts import require
from .errors import ConcurrencyConflict, IntegrityViolation
from .meeting_service import AuthenticatedOwnerBoundary
from .store import AppendRequest, EventStore, MEETING_EVENT_TYPES

_GENESIS_STREAM = "meeting-ledger-binding"
_DB_NAME = "meeting-events.sqlite3"
_MARKER_NAME = "meeting-scope.v1"
_ID128 = re.compile(r"[a-f0-9]{32}")
_SHA256 = re.compile(r"[a-f0-9]{64}")
_EVENTS = {
    Convene: "MeetingConvened",
    Join: "MeetingJoined",
    Contribute: "MeetingContributionRecorded",
    End: "MeetingEnded",
}


def _hash(*values: str) -> str:
    return hashlib.sha256("\x00".join(values).encode("ascii")).hexdigest()


def _timestamp(ms: int) -> str:
    try:
        return (datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=ms)).isoformat(
            timespec="milliseconds"
        ).replace("+00:00", "Z")
    except OverflowError as exc:
        raise MeetingError("timestamp outside persistence range") from exc


@dataclass(frozen=True, slots=True)
class MeetingLedgerBinding:
    """Supplied by trusted fixture configuration, not a command payload."""

    scope_id: str
    owner_id: str
    ledger_id: str

    def __post_init__(self) -> None:
        identifier(self.scope_id, "scope_id")
        identifier(self.owner_id, "owner_id")
        identifier(self.ledger_id, "ledger_id", _ID128)
        if int(self.ledger_id, 16) == 0:
            raise MeetingError("zero ledger identity")

    def fields(self) -> dict[str, str]:
        return {"scopeId": self.scope_id, "ownerId": self.owner_id, "ledgerId": self.ledger_id}

    @property
    def marker(self) -> bytes:
        return (_hash("meeting-ledger-marker-v1", self.scope_id, self.owner_id, self.ledger_id) + "\n").encode("ascii")


def _ensure_fixture_key(expected_sha256: str) -> None:
    identifier(expected_sha256, "fixture_key_sha256", _SHA256)
    # Never permit EventStore's global Keychain/file fallback in this fixture.
    try:
        raw = base64.b64decode(os.environ.get("CAPT_STATE_KEY_B64", ""), validate=True)
    except ValueError as exc:
        raise MeetingError("dedicated meeting fixture key required") from exc
    if len(raw) != 32 or hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise MeetingError("dedicated meeting fixture key required")


def _private(path: Path, *, directory: bool) -> None:
    try:
        attrs = path.lstat()
    except OSError as exc:
        raise MeetingError("meeting store path missing") from exc
    valid_type = stat.S_ISDIR(attrs.st_mode) if directory else stat.S_ISREG(attrs.st_mode)
    if not valid_type or attrs.st_uid != os.getuid() or attrs.st_mode & 0o077:
        raise MeetingError("meeting store path must be private, owned, and not a symlink")
    if not directory and attrs.st_nlink != 1:
        raise MeetingError("meeting store file must not be hard-linked")


def _must_be_owner(boundary: AuthenticatedOwnerBoundary, binding: MeetingLedgerBinding) -> None:
    if boundary.owner_id() != binding.owner_id:
        raise MeetingError("authenticated native meeting ledger owner required")


def _stream(meeting_id: str) -> str:
    meeting_identifier(meeting_id)
    return "meeting-" + meeting_id


def _subject_out(subject: ArenaSubject | CouncilSubject) -> dict[str, Any]:
    if type(subject) is CouncilSubject:
        return {"kind": "council", "councilId": subject.council_id,
                "councilDigest": subject.council_digest, "revision": subject.revision}
    if type(subject) is ArenaSubject:
        c = subject.campaign
        return {"kind": "arena2", "campaignId": c.campaign_id,
                "arenaCoreCommit": c.arena_core_commit, "campaignProfileSha256": c.campaign_profile_sha256,
                "integrationContractSha256": c.integration_contract_sha256,
                "roundConfigSha256": c.round_config_sha256, "roundId": subject.round_id,
                "revision": subject.revision}
    raise MeetingError("unknown meeting subject")


def _subject_in(payload: dict[str, Any]) -> ArenaSubject | CouncilSubject:
    if payload["kind"] == "council":
        return CouncilSubject(payload["councilId"], payload["councilDigest"], payload["revision"])
    if payload["kind"] == "arena2":
        return ArenaSubject(
            ArenaCampaignIdentity(
                payload["campaignId"], payload["arenaCoreCommit"], payload["campaignProfileSha256"],
                payload["integrationContractSha256"], payload["roundConfigSha256"]
            ), payload["roundId"], payload["revision"]
        )
    raise IntegrityViolation("unknown meeting subject kind")


def _event_payload(binding: MeetingLedgerBinding, event: MeetingEvent) -> dict[str, Any]:
    action = event.action
    data = {
        "eventType": _EVENTS[type(action)], **binding.fields(),
        "meetingId": event.meeting_id, "requestId": event.request_id,
        "requestFingerprint": event.request_fingerprint, "occurredAtMs": event.occurred_at_ms,
    }
    if type(action) is Convene:
        data.update(subject=_subject_out(action.subject), purposeSha256=action.purpose_sha256,
                    retentionPolicyId=action.retention_policy_id, expiresAtMs=action.expires_at_ms)
    elif type(action) is Contribute:
        data.update(artifactId=action.artifact_id, contentSha256=action.content_sha256,
                    replyToVersion=action.reply_to_version)
    elif type(action) is End:
        data["reason"] = action.reason.value
    return data


def _validate_bound_envelope(envelope: dict[str, Any], binding: MeetingLedgerBinding) -> None:
    payload = envelope["payload"]
    kind = envelope["eventType"]
    if kind not in MEETING_EVENT_TYPES or kind != payload["eventType"]:
        raise IntegrityViolation("ordinary or mismatched event in private meeting ledger")
    if any(payload.get(k) != v for k, v in binding.fields().items()):
        raise IntegrityViolation("foreign meeting ledger identity")
    if envelope.get("actor") != {"actorId": binding.owner_id, "kind": "human", "displayName": None}:
        raise IntegrityViolation("invalid durable meeting actor")
    if any(envelope.get(k) is not None for k in ("missionId", "taskId", "claimId")):
        raise IntegrityViolation("meeting event must not carry execution or claim identity")
    stream = _GENESIS_STREAM if kind == "MeetingLedgerBound" else _stream(payload["meetingId"])
    if envelope["streamId"] != stream or envelope["correlationId"] != stream:
        raise IntegrityViolation("meeting event stream identity mismatch")
    if kind != "MeetingLedgerBound" and envelope["occurredAt"] != _timestamp(payload["occurredAtMs"]):
        raise IntegrityViolation("meeting event time identity mismatch")
    if kind == "MeetingLedgerBound":
        if envelope["streamVersion"] != 1 or envelope["globalSequence"] != 1:
            raise IntegrityViolation("meeting binding must be the first event")
    elif envelope["globalSequence"] < 2:
        raise IntegrityViolation("meeting event has no prior ledger binding")
    request_id = "bind" if kind == "MeetingLedgerBound" else payload["requestId"]
    command_id = _command_id(binding, request_id, genesis=(kind == "MeetingLedgerBound"))
    if envelope["eventId"] != command_id + "-event" or envelope["causationId"] != command_id:
        raise IntegrityViolation("meeting event command identity mismatch")


def _decode(envelope: dict[str, Any], binding: MeetingLedgerBinding) -> MeetingEvent:
    require("EventEnvelope", envelope)
    _validate_bound_envelope(envelope, binding)
    p = envelope["payload"]
    op = p["eventType"]
    if op == "MeetingConvened":
        action = Convene(_subject_in(p["subject"]), p["purposeSha256"],
                         p["retentionPolicyId"], p["expiresAtMs"])
    elif op == "MeetingJoined":
        action = Join()
    elif op == "MeetingContributionRecorded":
        action = Contribute(p["artifactId"], p["contentSha256"], p["replyToVersion"])
    elif op == "MeetingEnded":
        action = End(EndReason(p["reason"]))
    else:
        raise IntegrityViolation("meeting lifecycle event required")
    return MeetingEvent(p["meetingId"], envelope["streamVersion"], binding.owner_id,
                        p["requestId"], p["requestFingerprint"], p["occurredAtMs"], action)


def _command_id(binding: MeetingLedgerBinding, request_id: str, *, genesis: bool = False) -> str:
    op = "meeting-genesis-" if genesis else "meeting-command-"
    return op + _hash(binding.scope_id, binding.owner_id, binding.ledger_id, request_id)


class _BoundEventStore(EventStore):
    def __init__(self, path: Path, binding: MeetingLedgerBinding) -> None:
        self.binding = binding
        super().__init__(str(path))

    def _validate_event_admission(self, append: AppendRequest, envelope: dict[str, Any]) -> None:
        _validate_bound_envelope(envelope, self.binding)
        kind = "meeting-ledger-binding" if envelope["eventType"] == "MeetingLedgerBound" else "meeting"
        if append.stream_id != envelope["streamId"] or append.kind != kind:
            raise IntegrityViolation("invalid private meeting append routing")

    def dispatch(self) -> int:
        raise IntegrityViolation("private meeting outbox publication is disabled")


class PrivateMeetingJournal:
    """Dedicated fixture, with no default service registration.

    A filesystem owner/process with direct DB and key access remains inside
    the trusted storage boundary. This wrapper is not a same-UID sandbox.
    """

    def __init__(
        self, store: _BoundEventStore, binding: MeetingLedgerBinding,
        boundary: AuthenticatedOwnerBoundary,
    ) -> None:
        if type(store) is not _BoundEventStore or store.binding != binding:
            raise MeetingError("matching bound private EventStore required")
        _must_be_owner(boundary, binding)
        self._store = store
        self._binding = binding
        self._boundary = boundary

    @classmethod
    def create(
        cls, directory: Path, binding: MeetingLedgerBinding,
        *, boundary: AuthenticatedOwnerBoundary, fixture_key_sha256: str, now_ms: int,
    ) -> "PrivateMeetingJournal":
        _must_be_owner(boundary, binding)
        _ensure_fixture_key(fixture_key_sha256)
        integer(now_ms, "now_ms", minimum=1)
        if not directory.is_absolute() or directory.parent.resolve(strict=True) != directory.parent:
            raise MeetingError("explicit canonical scratch directory required")
        # This entrypoint can never open an existing directory or database.
        directory.mkdir(mode=0o700, exist_ok=False)
        _private(directory, directory=True)
        store = _BoundEventStore(directory / _DB_NAME, binding)
        try:
            at = _timestamp(now_ms)
            cid = _command_id(binding, "bind", genesis=True)
            fp = commands.fingerprint("bind_private_meeting_ledger", binding.fields())
            metadata = commands.command(cid, cid, fp, _GENESIS_STREAM, binding.owner_id, "human", at)
            payload = {"eventType": "MeetingLedgerBound", **binding.fields()}
            envelope = commands.envelope(cid + "-event", _GENESIS_STREAM, "MeetingLedgerBound",
                                         payload, metadata, at)
            store.commit_command([AppendRequest(_GENESIS_STREAM, "meeting-ledger-binding", 0,
                                               envelope, binding.fields())], cid, fp, cid)
            marker = directory / _MARKER_NAME
            with os.fdopen(os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
                f.write(binding.marker)
                f.flush()
                os.fsync(f.fileno())
            directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
            journal = cls(store, binding, boundary)
            journal.rehydrate()
            return journal
        except BaseException:
            store.close()
            raise

    @classmethod
    def reopen(
        cls, directory: Path, binding: MeetingLedgerBinding, *,
        boundary: AuthenticatedOwnerBoundary, fixture_key_sha256: str,
    ) -> "PrivateMeetingJournal":
        _must_be_owner(boundary, binding)
        _ensure_fixture_key(fixture_key_sha256)
        if not directory.is_absolute() or directory.resolve(strict=True) != directory:
            raise MeetingError("explicit canonical scratch directory required")
        _private(directory, directory=True)
        marker = directory / _MARKER_NAME
        _private(marker, directory=False)
        with marker.open("rb") as f:
            if f.read(66) != binding.marker:
                raise MeetingError("meeting scope marker mismatch")
        db = directory / _DB_NAME
        for candidate in (db, directory / (_DB_NAME + "-wal"), directory / (_DB_NAME + "-shm")):
            if candidate == db or candidate.exists() or candidate.is_symlink():
                _private(candidate, directory=False)
        store = _BoundEventStore(db, binding)
        journal = cls(store, binding, boundary)
        try:
            journal.rehydrate()
        except BaseException:
            store.close()
            raise
        return journal

    def _check_owner(self, owner_id: str | None = None) -> None:
        _must_be_owner(self._boundary, self._binding)
        if owner_id is not None and owner_id != self._binding.owner_id:
            raise MeetingError("foreign meeting ledger owner")

    def rehydrate(self) -> dict[str, MeetingState]:
        """Read and fold the bound ledger only, never initialize or dispatch."""
        self._check_owner()
        self._store.verify_chain()
        records = self._store.read_events()
        if not records or records[0]["eventType"] != "MeetingLedgerBound":
            raise IntegrityViolation("private meeting ledger has no binding")
        require("EventEnvelope", records[0])
        _validate_bound_envelope(records[0], self._binding)
        state: dict[str, MeetingState] = {}
        for expected_sequence, envelope in enumerate(records[1:], start=2):
            event = _decode(envelope, self._binding)
            if envelope["globalSequence"] != expected_sequence:
                raise IntegrityViolation("meeting ledger global sequence gap")
            state[event.meeting_id] = apply_event(state.get(event.meeting_id), event)
        # Rehydrate from the validated append-only events, not mutable snapshots.
        persisted = sorted(self._store.all_aggregates())
        expected = sorted([(_GENESIS_STREAM, "meeting-ledger-binding", 1)] + [
            (_stream(i), "meeting", s.version) for i, s in state.items()
        ])
        if persisted != expected:
            raise IntegrityViolation("meeting ledger has mixed or stale aggregate index")
        for i, s in state.items():
            # EventStore JSON roundtrips tuples to arrays.
            expected_state = asdict(s)
            expected_state["contribution_versions"] = list(s.contribution_versions)
            if self._store.load_state(_stream(i)) != expected_state:
                raise IntegrityViolation("meeting ledger snapshot differs from replay")
        return state

    def close(self) -> None:
        self._store.close()

    def history(self, meeting_id: str) -> tuple[MeetingEvent, ...]:
        self._check_owner()
        return tuple(_decode(x, self._binding) for x in self._store.read_stream(_stream(meeting_id)))

    def lookup(self, owner_id: str, request_id: str) -> MeetingEvent | None:
        self._check_owner(owner_id)
        identifier(request_id, "request_id")
        cid = _command_id(self._binding, request_id)
        result = self._store.idempotent_result(cid)
        if result is None:
            return None
        stream_versions = result["streamVersions"]
        if len(stream_versions) != 1 or result["eventIds"] != [cid + "-event"]:
            raise IntegrityViolation("meeting durable receipt is not a single matching event")
        stream = stream_versions[0]
        records = self._store.read_stream(stream["streamId"])
        version = stream["version"]
        if type(version) is not int or not 1 <= version <= len(records):
            raise IntegrityViolation("meeting durable receipt points to missing record")
        envelope = records[version - 1]
        event = _decode(envelope, self._binding)
        if (event.request_id != request_id or envelope["eventId"] != cid + "-event"
                or event.version != version or envelope["streamId"] != stream["streamId"]):
            raise IntegrityViolation("meeting durable receipt identity mismatch")
        return event

    def append(self, expected_version: int, event: MeetingEvent) -> MeetingEvent:
        self._check_owner(event.owner_id)
        integer(expected_version, "expected_version")
        if event.version != expected_version + 1:
            raise MeetingError("unexpected meeting event version")
        prior = self.lookup(event.owner_id, event.request_id)
        if prior is not None:
            if prior.request_fingerprint != event.request_fingerprint:
                raise MeetingError("meeting durable request conflict")
            return prior
        stream = _stream(event.meeting_id)
        current = None
        for persisted in self.history(event.meeting_id):
            current = apply_event(current, persisted)
        actual_version = current.version if current is not None else 0
        if actual_version != expected_version:
            raise ConcurrencyConflict(stream, expected_version, actual_version)
        state = apply_event(current, event)
        at = _timestamp(event.occurred_at_ms)
        cid = _command_id(self._binding, event.request_id)
        fp = "sha256:" + event.request_fingerprint
        md = commands.command(cid, cid, fp, stream, self._binding.owner_id, "human", at)
        payload = _event_payload(self._binding, event)
        envelope = commands.envelope(cid + "-event", stream, payload["eventType"], payload, md, at)
        self._store.commit_command([AppendRequest(stream, "meeting", expected_version, envelope,
                                                asdict(state))], cid, fp, cid)
        persisted = self.lookup(event.owner_id, event.request_id)
        if persisted is None:
            raise IntegrityViolation("meeting commit without durable receipt")
        return persisted
