"""Pure Arena² / ClawRoulette compatibility primitives, not a transport or authority.

Only a future trusted RuntimeService boundary may supply disclosure records and
locally corroborated transport observations. Nothing here parses peer text or
reads an inbox, writes CAPT state, makes a grant, issues an MCP tool, or sends a
frame. A transport link is not native execution, verification, or promotion.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from enum import Enum
from uuid import UUID

ARENA2_PROTOCOL = "arena2-digest:v1"
TRANSPORT_PROTOCOL = "recorded-durable-v3"

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_DIGEST = re.compile(r"[a-f0-9]{64}")
_COMMIT = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")


class ContractError(ValueError):
    """An incomplete or mismatched identity must not create a link."""


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _match(value: str, pattern: re.Pattern[str], field: str) -> None:
    if type(value) is not str or not pattern.fullmatch(value):
        raise ContractError(f"invalid {field}")


def _uuid(value: str, field: str) -> None:
    if type(value) is not str:
        raise ContractError(f"invalid {field}")
    try:
        parsed = UUID(value)
    except ValueError as exc:
        raise ContractError(f"invalid {field}") from exc
    if str(parsed) != value or parsed.int == 0:
        raise ContractError(f"invalid {field}")


def _positive_int(value: int, field: str) -> None:
    if type(value) is not int or value <= 0:
        raise ContractError(f"invalid {field}")


@dataclass(frozen=True, slots=True)
class ArenaCampaignIdentity:
    campaign_id: str
    arena_core_commit: str
    campaign_profile_sha256: str
    integration_contract_sha256: str
    round_config_sha256: str

    def __post_init__(self) -> None:
        _match(self.campaign_id, _ID, "campaign_id")
        _match(self.arena_core_commit, _COMMIT, "arena_core_commit")
        for field in (
            "campaign_profile_sha256",
            "integration_contract_sha256",
            "round_config_sha256",
        ):
            _match(getattr(self, field), _DIGEST, field)


@dataclass(frozen=True, slots=True)
class CandidatePacketIdentity:
    campaign: ArenaCampaignIdentity
    round_id: str
    seat_id: str
    lineage_id: str
    experiment_id: str
    parent_commit: str
    candidate_commit: str
    evaluation_config_sha256: str
    artifact_sha256: str
    packet_sha256: str

    def __post_init__(self) -> None:
        if type(self.campaign) is not ArenaCampaignIdentity:
            raise ContractError("incomplete campaign identity")
        for field in ("round_id", "seat_id", "lineage_id", "experiment_id"):
            _match(getattr(self, field), _ID, field)
        for field in ("parent_commit", "candidate_commit"):
            _match(getattr(self, field), _COMMIT, field)
        for field in ("evaluation_config_sha256", "artifact_sha256", "packet_sha256"):
            _match(getattr(self, field), _DIGEST, field)

    @property
    def reference_sha256(self) -> str:
        """Domain-separated digest of the fixed identity, not the Arena config hash."""
        identity = json.dumps(
            asdict(self), sort_keys=True, separators=(",", ":"), ensure_ascii=True
        ).encode("ascii")
        return _sha256(ARENA2_PROTOCOL.encode("ascii") + b"\x00" + identity)


@dataclass(frozen=True, slots=True)
class RoomRoute:
    """The trusted local route ID identifies the pinned R3 transport instance."""

    transport_id: str
    room_id: str
    member_id: str
    protocol: str = TRANSPORT_PROTOCOL

    def __post_init__(self) -> None:
        _match(self.transport_id, _ID, "transport_id")
        _uuid(self.room_id, "room_id")
        _uuid(self.member_id, "member_id")
        if type(self.protocol) is not str or self.protocol != TRANSPORT_PROTOCOL:
            raise ContractError("not a recorded durable v3 route")


class DisclosureStage(str, Enum):
    CROSS_EXAMINE = "CROSS_EXAMINE"
    INVERT_SIMPLIFY = "INVERT_SIMPLIFY"
    DUEL = "DUEL"
    CONVERGE = "CONVERGE"
    CHECKPOINT = "CHECKPOINT"


@dataclass(frozen=True, slots=True)
class DisclosureBoundary:
    """Trusted comparison inputs, NOT a mintable grant or a verified credential.

    The future caller must load these from its native authorization boundary,
    never construct them from MCP arguments, peer text, or transport responses.
    The committed reference covers the full private packet identity, route,
    command ID and the already-authorized post-disclosure stage. This
    comparison does not perform the independent commitment, room membership,
    data classification, recording consent, or verification steps.
    """

    reference_sha256: str
    route: RoomRoute
    command_id: str
    stage: DisclosureStage
    valid_from_ms: int
    expires_at_ms: int

    def __post_init__(self) -> None:
        _match(self.reference_sha256, _DIGEST, "reference_sha256")
        if type(self.route) is not RoomRoute:
            raise ContractError("incomplete route")
        _match(self.command_id, _ID, "command_id")
        if type(self.stage) is not DisclosureStage:
            raise ContractError("not an authorized disclosure stage")
        _positive_int(self.valid_from_ms, "valid_from_ms")
        _positive_int(self.expires_at_ms, "expires_at_ms")
        if self.valid_from_ms >= self.expires_at_ms:
            raise ContractError("invalid disclosure window")


@dataclass(frozen=True, slots=True)
class DigestMessage:
    """One eligible digest announcement; producing it does not dispatch it."""

    reference_sha256: str
    route: RoomRoute
    command_id: str

    def __post_init__(self) -> None:
        _match(self.reference_sha256, _DIGEST, "reference_sha256")
        _match(self.command_id, _ID, "command_id")
        if type(self.route) is not RoomRoute:
            raise ContractError("incomplete route")

    @property
    def room_text(self) -> str:
        return f"{ARENA2_PROTOCOL}:{self.reference_sha256}"

    @property
    def wire_sha256(self) -> str:
        # The existing R3 daemon adds this prefix; the adapter must not.
        return _sha256(f"[cmd:{self.command_id}] {self.room_text}".encode("ascii"))


def compare_disclosure(
    packet: CandidatePacketIdentity,
    route: RoomRoute,
    command_id: str,
    *,
    trusted_boundary: DisclosureBoundary,
    trusted_now_ms: int,
    trusted_current_stage: DisclosureStage,
) -> DigestMessage:
    """Compare exact purpose and time; does not reserve, consume, or send."""
    if type(packet) is not CandidatePacketIdentity or type(route) is not RoomRoute:
        raise ContractError("incomplete packet or route")
    if type(trusted_boundary) is not DisclosureBoundary:
        raise ContractError("missing trusted disclosure boundary")
    _match(command_id, _ID, "command_id")
    _positive_int(trusted_now_ms, "trusted_now_ms")
    if (
        type(trusted_current_stage) is not DisclosureStage
        or trusted_current_stage is not trusted_boundary.stage
    ):
        raise ContractError("disclosure stage mismatch")
    if not trusted_boundary.valid_from_ms <= trusted_now_ms < trusted_boundary.expires_at_ms:
        raise ContractError("outside disclosure window")
    if (
        packet.reference_sha256 != trusted_boundary.reference_sha256
        or route != trusted_boundary.route
        or command_id != trusted_boundary.command_id
    ):
        raise ContractError("disclosure identity mismatch")
    return DigestMessage(packet.reference_sha256, route, command_id)


class ReceiptKind(str, Enum):
    OWN_ECHO = "own_echo"
    DURABLE_LOOKUP = "durable_lookup"


@dataclass(frozen=True, slots=True)
class LocalTransportObservation:
    """Normalized from trustworthy local journal, not parsed from a peer claim."""

    route: RoomRoute
    command_id: str
    kind: ReceiptKind
    sequence: int
    wire_sha256: str
    reply_to: None

    def __post_init__(self) -> None:
        if type(self.route) is not RoomRoute:
            raise ContractError("incomplete receipt route")
        _match(self.command_id, _ID, "command_id")
        if type(self.kind) is not ReceiptKind:
            raise ContractError("not a confirmed local receipt kind")
        _positive_int(self.sequence, "sequence")
        _match(self.wire_sha256, _DIGEST, "wire_sha256")
        if self.reply_to is not None:
            raise ContractError("digest messages must not be replies")


@dataclass(frozen=True, slots=True)
class TransportLink:
    """Correlates a transport delivery only; carries no executable authority."""

    reference_sha256: str
    route: RoomRoute
    command_id: str
    receipt_kind: ReceiptKind
    sequence: int


def correlate_delivery(
    message: DigestMessage, *, trusted_observation: LocalTransportObservation
) -> TransportLink:
    """Compare a prior local intent with locally corroborated delivery.

    Receipt correlation may occur after disclosure expiry: it explains a
    historical event and does not permit sending a replacement.
    """
    if (
        type(message) is not DigestMessage
        or type(trusted_observation) is not LocalTransportObservation
    ):
        raise ContractError("missing local intent or observation")
    if (
        message.route != trusted_observation.route
        or message.command_id != trusted_observation.command_id
        or message.wire_sha256 != trusted_observation.wire_sha256
    ):
        raise ContractError("receipt does not match local intent")
    return TransportLink(
        message.reference_sha256,
        message.route,
        message.command_id,
        trusted_observation.kind,
        trusted_observation.sequence,
    )
