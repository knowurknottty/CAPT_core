"""Isolated typed admission fixture; intentionally no product registration or wire codec."""
from __future__ import annotations

import socket
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from desktop.ipc_principal import (
    PRINCIPAL_HUMAN, human_peer_denial, match_principal, peer_uid,
)

from .aggregates.meeting_state import ArenaSubject, CouncilSubject, MeetingError, identifier, integer
from .meeting_event_store import MeetingLedgerBinding, PrivateMeetingJournal
from .meeting_service import InternalMeetingService, StoredContribution

Subject = CouncilSubject | ArenaSubject


@dataclass(frozen=True, slots=True)
class FixtureArtifactAccess:
    binding: MeetingLedgerBinding
    subject: Subject
    contribution: StoredContribution


@dataclass(frozen=True, slots=True)
class FixtureAdmissionPolicy:
    """Trusted immutable fixture config, never supplied through an action."""

    binding: MeetingLedgerBinding
    owner_uid: int
    subjects: tuple[Subject, ...]
    artifacts: tuple[FixtureArtifactAccess, ...] = ()
    retention_policy_id: str = "fixture-retention"
    retention_max_ms: int = 60_000

    def __post_init__(self) -> None:
        if type(self.binding) is not MeetingLedgerBinding:
            raise MeetingError("fixture ledger binding required")
        integer(self.owner_uid, "fixture peer uid")
        integer(self.retention_max_ms, "fixture retention", minimum=1)
        identifier(self.retention_policy_id, "fixture retention policy")
        if type(self.subjects) is not tuple or any(
            type(s) not in (CouncilSubject, ArenaSubject) for s in self.subjects
        ):
            raise MeetingError("immutable typed fixture subjects required")
        if type(self.artifacts) is not tuple or any(
            type(g) is not FixtureArtifactAccess or type(g.contribution) is not StoredContribution
            or type(g.binding) is not MeetingLedgerBinding
            or type(g.subject) not in (CouncilSubject, ArenaSubject)
            for g in self.artifacts
        ):
            raise MeetingError("immutable typed fixture artifact grants required")


class _OwnerSession:
    def __init__(self, owner: str, conn: socket.socket, uid: int) -> None:
        self._owner: str | None = owner
        self._conn = conn
        self._uid = uid

    def owner_id(self) -> str | None:
        if self._owner is None or peer_uid(self._conn) != self._uid:
            return None
        return self._owner

    def invalidate(self) -> None:
        self._owner = None


@dataclass(frozen=True, slots=True)
class _Dependencies:
    policy: FixtureAdmissionPolicy
    journal: PrivateMeetingJournal
    now_ms: Callable[[], int]

    def resolve_subject(self, owner_id: str, subject: Subject) -> Subject | None:
        if owner_id == self.policy.binding.owner_id and subject in self.policy.subjects:
            return subject
        return None

    def retention_max_ms(self, owner_id: str, policy_id: str) -> int | None:
        if owner_id == self.policy.binding.owner_id and policy_id == self.policy.retention_policy_id:
            return self.policy.retention_max_ms
        return None

    def resolve_contribution(self, owner_id: str, meeting_id: str, artifact_id: str) -> StoredContribution | None:
        if owner_id != self.policy.binding.owner_id:
            return None
        state = self.journal.rehydrate().get(meeting_id)
        if state is None:
            return None
        matches = [
            ref for grant in self.policy.artifacts
            if grant.binding == self.policy.binding and grant.subject == state.specification.subject
            and grant.subject in self.policy.subjects
            and (ref := grant.contribution).owner_id == owner_id
            and ref.meeting_id == meeting_id and ref.artifact_id == artifact_id
        ]
        return matches[0] if len(matches) == 1 else None


@contextmanager
def open_owner_meeting_fixture(
    conn: socket.socket,
    presented_token: str,
    *,
    fixture_human_token: str,
    fixture_agent_token: str,
    policy: FixtureAdmissionPolicy,
    directory: Path,
    fixture_key_sha256: str,
    now_ms: Callable[[], int],
    create: bool = False,
) -> Iterator[InternalMeetingService]:
    """Authenticate an accepted local peer before touching a trusted scratch directory.

    The host owns the context lifetime and supplies the already-accepted socket
    and all keyword arguments. This is not a socket server; no request-supplied
    owner, role, UID, catalog, token configuration, or ledger path is accepted.
    """
    if (
        type(policy) is not FixtureAdmissionPolicy or type(create) is not bool
        or type(conn) is not socket.socket or conn.family != socket.AF_UNIX
        or conn.type != socket.SOCK_STREAM or type(presented_token) is not str
        or any(type(t) is not str or not t or not t.isascii()
               for t in (fixture_human_token, fixture_agent_token))
        or fixture_human_token == fixture_agent_token or not presented_token.isascii()
    ):
        raise MeetingError("native owner authentication required")
    try:
        conn.getpeername()
    except OSError as exc:
        raise MeetingError("native owner authentication required") from exc
    principal = match_principal(presented_token, fixture_human_token, fixture_agent_token)
    if (
        principal != PRINCIPAL_HUMAN
        or human_peer_denial(principal, peer_uid(conn), frozenset({policy.owner_uid}))
    ):
        raise MeetingError("native owner authentication required")

    boundary = _OwnerSession(policy.binding.owner_id, conn, policy.owner_uid)
    if create:
        journal = PrivateMeetingJournal.create(
            directory, policy.binding, boundary=boundary, fixture_key_sha256=fixture_key_sha256, now_ms=now_ms()
        )
    else:
        journal = PrivateMeetingJournal.reopen(
            directory, policy.binding, boundary=boundary, fixture_key_sha256=fixture_key_sha256
        )
    try:
        yield InternalMeetingService(boundary, _Dependencies(policy, journal, now_ms), journal)
    finally:
        boundary.invalidate()
        journal.close()
