"""Internal port for an owner-only native meeting, not a registered runtime API.

The host must adapt authenticated, peer-bound native operator identity, resolve
authoritative subjects and scoped artifacts, and atomically persist events. Do
not wire directly to chat, agent IPC, MCP, browser, or room-supplied data.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from typing import Protocol

from .aggregates.meeting_state import (
    MAX_CONTRIBUTION_BYTES, ArenaSubject, Contribute, Convene, CouncilSubject, End, Join,
    MeetingAction, MeetingError, MeetingEvent, MeetingState, apply_event, identifier, integer,
    meeting_identifier,
)
from .errors import ConcurrencyConflict


class AuthenticatedOwnerBoundary(Protocol):
    """Returns an owner ID only after native human auth and peer UID validation."""

    def owner_id(self) -> str | None: ...


@dataclass(frozen=True, slots=True)
class StoredContribution:
    """Proof from the scoped artifact resolver, never from a contribution request."""

    meeting_id: str
    owner_id: str
    artifact_id: str
    content_sha256: str
    byte_count: int
    expires_at_ms: int


class MeetingDependencies(Protocol):
    def now_ms(self) -> int: ...

    def resolve_subject(
        self, owner_id: str, subject: CouncilSubject | ArenaSubject
    ) -> CouncilSubject | ArenaSubject | None: ...

    def retention_max_ms(self, owner_id: str, policy_id: str) -> int | None: ...

    def resolve_contribution(
        self, owner_id: str, meeting_id: str, artifact_id: str
    ) -> StoredContribution | None: ...


class MeetingJournal(Protocol):
    """Per-owner dedupe and version CAS must be one durable transaction.

    Return the original persisted event on an exact duplicate; return a
    conflict for same owner/request ID with different fingerprint. A transport
    failure after commit must not be translated into success or auto-replayed.
    A typed stale CAS conflict can be reconciled only by an exact receipt read.
    This does not require or imply a shared snapshot across separate port calls.
    """

    def lookup(self, owner_id: str, request_id: str) -> MeetingEvent | None: ...

    def history(self, meeting_id: str) -> tuple[MeetingEvent, ...]: ...

    def append(self, expected_version: int, event: MeetingEvent) -> MeetingEvent: ...


@dataclass(frozen=True, slots=True)
class MeetingReceipt:
    meeting_id: str
    request_id: str
    version: int
    event: str
    owner_id: str
    occurred_at_ms: int
    scope: str = "operator_meeting_record_only"


def _hash(domain: str, body: object) -> str:
    material = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256((domain + "\x00" + material).encode("ascii")).hexdigest()


def _receipt(event: MeetingEvent) -> MeetingReceipt:
    return MeetingReceipt(
        event.meeting_id, event.request_id, event.version,
        type(event.action).__name__.lower(), event.owner_id, event.occurred_at_ms,
    )


class InternalMeetingService:
    """Accepts only typed commands and a trusted owner boundary; no wire codec."""

    def __init__(
        self, boundary: AuthenticatedOwnerBoundary, dependencies: MeetingDependencies,
        journal: MeetingJournal,
    ) -> None:
        self._boundary = boundary
        self._dependencies = dependencies
        self._journal = journal

    def convene(self, request_id: str, expected_version: int, action: Convene) -> MeetingReceipt:
        if type(action) is not Convene:
            raise MeetingError("invalid convene action")
        return self._record(request_id, None, expected_version, action)

    def join(self, request_id: str, meeting_id: str, expected_version: int) -> MeetingReceipt:
        return self._record(request_id, meeting_id, expected_version, Join())

    def participate(
        self, request_id: str, meeting_id: str, expected_version: int, action: Contribute
    ) -> MeetingReceipt:
        if type(action) is not Contribute:
            raise MeetingError("invalid participation action")
        return self._record(request_id, meeting_id, expected_version, action)

    def end(self, request_id: str, meeting_id: str, expected_version: int, action: End) -> MeetingReceipt:
        if type(action) is not End:
            raise MeetingError("invalid end action")
        return self._record(request_id, meeting_id, expected_version, action)

    @staticmethod
    def _check_receipt_binding(
        event: MeetingEvent, owner: str, request_id: str, meeting_id: str,
        expected_version: int, fingerprint: str, action: MeetingAction,
    ) -> None:
        if (
            type(event) is not MeetingEvent or event.owner_id != owner
            or event.request_id != request_id or event.meeting_id != meeting_id
            or event.version != expected_version + 1 or event.request_fingerprint != fingerprint
            or event.action != action
        ):
            raise MeetingError("meeting request identity conflict")

    def _record(
        self, request_id: str, meeting_id: str | None, expected_version: int,
        action: MeetingAction,
    ) -> MeetingReceipt:
        owner = self._boundary.owner_id()
        if owner is None:
            raise MeetingError("native owner authentication required")
        identifier(owner, "authenticated owner")
        identifier(request_id, "request_id")
        integer(expected_version, "expected_version")
        if type(action) is Convene:
            if expected_version != 0 or meeting_id is not None:
                raise MeetingError("convene requires a new meeting")
            meeting_id = "mtg-" + _hash("capt-meeting-id-v1", [owner, request_id])[:32]
        if meeting_id is None:
            raise MeetingError("missing meeting identity")
        meeting_identifier(meeting_id)
        fingerprint = _hash("capt-meeting-request-v1", [
            owner, meeting_id, request_id, expected_version, type(action).__name__, asdict(action),
        ])
        def existing_receipt() -> MeetingReceipt | None:
            if self._boundary.owner_id() != owner:
                raise MeetingError("native owner authentication required")
            prior = self._journal.lookup(owner, request_id)
            if prior is None:
                return None
            self._check_receipt_binding(
                prior, owner, request_id, meeting_id, expected_version, fingerprint, action,
            )
            return _receipt(prior)

        receipt = existing_receipt()
        if receipt is not None:
            return receipt

        current: MeetingState | None = None
        for persisted in self._journal.history(meeting_id):
            current = apply_event(current, persisted)
        if current is not None and (current.meeting_id != meeting_id or current.owner_id != owner):
            raise MeetingError("meeting owner or identity mismatch")
        version = current.version if current is not None else 0
        if expected_version != version:
            # A winning exact duplicate may have committed after the initial
            # lookup; only its historical receipt can resolve this stale read.
            receipt = existing_receipt()
            if receipt is not None:
                return receipt
            raise MeetingError("stale meeting revision")

        now = self._dependencies.now_ms()
        event = MeetingEvent(meeting_id, version + 1, owner, request_id, fingerprint, now, action)
        next_state = apply_event(current, event)
        if type(action) is Convene:
            subject = self._dependencies.resolve_subject(owner, action.subject)
            if type(subject) is not type(action.subject) or subject != action.subject:
                raise MeetingError("unverified or stale meeting subject")
            retention = self._dependencies.retention_max_ms(owner, action.retention_policy_id)
            if type(retention) is not int or not 0 < action.expires_at_ms - now <= retention:
                raise MeetingError("meeting exceeds authorized retention")
        elif type(action) is Contribute:
            ref = self._dependencies.resolve_contribution(owner, meeting_id, action.artifact_id)
            if (
                type(ref) is not StoredContribution or ref.meeting_id != meeting_id
                or ref.owner_id != owner or ref.artifact_id != action.artifact_id
                or ref.content_sha256 != action.content_sha256
                or type(ref.byte_count) is not int or not 0 < ref.byte_count <= MAX_CONTRIBUTION_BYTES
                or type(ref.expires_at_ms) is not int
                or not now < ref.expires_at_ms <= next_state.specification.expires_at_ms
            ):
                raise MeetingError("unverified or out-of-scope contribution artifact")
        try:
            committed = self._journal.append(version, event)
        except ConcurrencyConflict:
            receipt = existing_receipt()
            if receipt is not None:
                return receipt
            raise
        self._check_receipt_binding(
            committed, owner, request_id, meeting_id, expected_version, fingerprint, action,
        )
        return _receipt(committed)
