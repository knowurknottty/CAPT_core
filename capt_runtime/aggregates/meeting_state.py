"""Native operator meeting event vocabulary and deterministic reducer.

A meeting is not a Council topology, Arena round decision, or execution grant.
Only an authenticated command-service boundary may construct ledger events.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum
import re

from ..arena2_clawroulette import ArenaCampaignIdentity

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}")
_DIGEST = re.compile(r"(?:sha256:)?[a-f0-9]{64}")
_MEETING = re.compile(r"mtg-[a-f0-9]{32}")
MAX_CONTRIBUTIONS = 128
MAX_DURATION_MS = 24 * 60 * 60 * 1000
MAX_CONTRIBUTION_BYTES = 16_384


class MeetingError(ValueError):
    """Meeting admission or replay failed closed."""


def identifier(value: str, name: str, pattern: re.Pattern[str] = _ID) -> None:
    if type(value) is not str or not pattern.fullmatch(value):
        raise MeetingError(f"invalid {name}")


def meeting_identifier(value: str) -> None:
    identifier(value, "meeting_id", _MEETING)


def integer(value: int, name: str, *, minimum: int = 0) -> None:
    if type(value) is not int or not minimum <= value <= 2**53 - 1:
        raise MeetingError(f"invalid {name}")


@dataclass(frozen=True, slots=True)
class CouncilSubject:
    council_id: str
    council_digest: str
    revision: int

    def __post_init__(self) -> None:
        identifier(self.council_id, "council_id")
        identifier(self.council_digest, "council_digest", _DIGEST)
        integer(self.revision, "subject_revision", minimum=1)


@dataclass(frozen=True, slots=True)
class ArenaSubject:
    campaign: ArenaCampaignIdentity
    round_id: str
    revision: int

    def __post_init__(self) -> None:
        if type(self.campaign) is not ArenaCampaignIdentity:
            raise MeetingError("incomplete Arena subject")
        identifier(self.round_id, "round_id")
        integer(self.revision, "subject_revision", minimum=1)


@dataclass(frozen=True, slots=True)
class Convene:
    subject: CouncilSubject | ArenaSubject
    purpose_sha256: str
    retention_policy_id: str
    expires_at_ms: int

    def __post_init__(self) -> None:
        if type(self.subject) not in (CouncilSubject, ArenaSubject):
            raise MeetingError("unknown meeting subject")
        identifier(self.purpose_sha256, "purpose_sha256", _DIGEST)
        identifier(self.retention_policy_id, "retention_policy_id")
        integer(self.expires_at_ms, "expires_at_ms", minimum=1)


@dataclass(frozen=True, slots=True)
class Join:
    """Explicitly enter the owner seat; convening alone does not join."""


@dataclass(frozen=True, slots=True)
class Contribute:
    artifact_id: str
    content_sha256: str
    reply_to_version: int | None = None

    def __post_init__(self) -> None:
        identifier(self.artifact_id, "artifact_id")
        identifier(self.content_sha256, "content_sha256", _DIGEST)
        if self.reply_to_version is not None:
            integer(self.reply_to_version, "reply_to_version", minimum=1)


class EndReason(str, Enum):
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


@dataclass(frozen=True, slots=True)
class End:
    reason: EndReason

    def __post_init__(self) -> None:
        if type(self.reason) is not EndReason:
            raise MeetingError("invalid end reason")


MeetingAction = Convene | Join | Contribute | End


@dataclass(frozen=True, slots=True)
class MeetingEvent:
    meeting_id: str
    version: int
    owner_id: str
    request_id: str
    request_fingerprint: str
    occurred_at_ms: int
    action: MeetingAction

    def __post_init__(self) -> None:
        meeting_identifier(self.meeting_id)
        integer(self.version, "version", minimum=1)
        identifier(self.owner_id, "owner_id")
        identifier(self.request_id, "request_id")
        identifier(self.request_fingerprint, "request_fingerprint", _DIGEST)
        integer(self.occurred_at_ms, "occurred_at_ms", minimum=1)
        if type(self.action) not in (Convene, Join, Contribute, End):
            raise MeetingError("unknown meeting action")


@dataclass(frozen=True, slots=True)
class MeetingState:
    meeting_id: str
    version: int
    owner_id: str
    specification: Convene
    last_event_at_ms: int
    joined: bool = False
    end_reason: EndReason | None = None
    contribution_versions: tuple[int, ...] = ()


def apply_event(current: MeetingState | None, event: MeetingEvent) -> MeetingState:
    """Fold exactly one event; malformed, stale, or cross-owner replay fails."""
    if type(event) is not MeetingEvent:
        raise MeetingError("invalid meeting event")
    action = event.action
    if current is None:
        if type(action) is not Convene or event.version != 1:
            raise MeetingError("meeting was not convened")
        if not 0 < action.expires_at_ms - event.occurred_at_ms <= MAX_DURATION_MS:
            raise MeetingError("invalid meeting lifetime")
        return MeetingState(
            event.meeting_id, 1, event.owner_id, action, event.occurred_at_ms
        )

    if event.meeting_id != current.meeting_id or event.owner_id != current.owner_id:
        raise MeetingError("meeting owner or identity mismatch")
    if event.version != current.version + 1 or event.occurred_at_ms < current.last_event_at_ms:
        raise MeetingError("meeting revision or time mismatch")
    if current.end_reason is not None:
        raise MeetingError("meeting ended")
    expired = event.occurred_at_ms >= current.specification.expires_at_ms
    if expired and not (type(action) is End and action.reason is EndReason.EXPIRED):
        raise MeetingError("meeting expired")

    delta = dict(version=event.version, last_event_at_ms=event.occurred_at_ms)
    if type(action) is Join:
        if current.joined:
            raise MeetingError("owner already joined")
        return replace(current, joined=True, **delta)
    if type(action) is Contribute:
        if not current.joined:
            raise MeetingError("owner must join before contributing")
        if len(current.contribution_versions) >= MAX_CONTRIBUTIONS:
            raise MeetingError("meeting contribution limit reached")
        if (
            action.reply_to_version is not None
            and action.reply_to_version not in current.contribution_versions
        ):
            raise MeetingError("reply must reference an earlier contribution in this meeting")
        return replace(
            current, contribution_versions=(*current.contribution_versions, event.version), **delta
        )
    if type(action) is End:
        if action.reason is EndReason.EXPIRED and not expired:
            raise MeetingError("meeting has not expired")
        return replace(current, end_reason=action.reason, **delta)
    raise MeetingError("meeting already convened")
