"""Synthetic, pure contract tests; no model, worker, or real Arena state."""

import hashlib
from dataclasses import asdict, fields, replace

import pytest

from capt_runtime.arena2_clawroulette import (
    ArenaCampaignIdentity,
    CandidatePacketIdentity,
    ContractError,
    DisclosureBoundary,
    DisclosureStage,
    LocalTransportObservation,
    ReceiptKind,
    RoomRoute,
    compare_disclosure,
    correlate_delivery,
)

ROOM = "23724ca9-6e02-44b3-825a-0e5bb9dbf1e6"
OTHER_ROOM = "83724ca9-6e02-44b3-825a-0e5bb9dbf1e6"
MEMBER = "4bde457e-d4cd-4cfd-8dd5-31154331fd4f"
OTHER_MEMBER = "dbde457e-d4cd-4cfd-8dd5-31154331fd4f"


@pytest.fixture
def baseline():
    campaign = ArenaCampaignIdentity("campaign-2", "1" * 40, "2" * 64, "3" * 64, "4" * 64)
    packet = CandidatePacketIdentity(
        campaign, "round-2", "seat-2", "lineage-2", "exp-2",
        "5" * 40, "6" * 40, "7" * 64, "8" * 64, "9" * 64,
    )
    route = RoomRoute("local-r3-fixture", ROOM, MEMBER)
    boundary = DisclosureBoundary(
        packet.reference_sha256, route, "cmd-1", DisclosureStage.CROSS_EXAMINE, 10, 20
    )
    return packet, route, boundary


def _prepare(baseline, *, packet=None, route=None, command_id="cmd-1", now=10,
             stage=DisclosureStage.CROSS_EXAMINE):
    known_packet, known_route, boundary = baseline
    return compare_disclosure(
        known_packet if packet is None else packet,
        known_route if route is None else route,
        command_id,
        trusted_boundary=boundary,
        trusted_now_ms=now,
        trusted_current_stage=stage,
    )


def test_canonical_digest_is_only_wire_content(baseline):
    packet, _, _ = baseline
    msg = _prepare(baseline)
    # Golden value independently generated with Node crypto + literal canonical JSON.
    assert packet.reference_sha256 == "87eeca80b48d35129d87c5df0bead87e5e4fc58094a17a8bfdeb8f937ecf6418"
    assert msg.room_text == "arena2-digest:v1:" + packet.reference_sha256
    assert set(msg.room_text.split(":", 2)) == {"arena2-digest", "v1", packet.reference_sha256}
    assert msg.wire_sha256 == hashlib.sha256(("[cmd:cmd-1] " + msg.room_text).encode()).hexdigest()


@pytest.mark.parametrize("field,replacement", [
    ("round_id", "round-3"), ("seat_id", "seat-3"), ("lineage_id", "lineage-3"),
    ("experiment_id", "exp-3"), ("parent_commit", "a" * 40),
    ("candidate_commit", "a" * 40), ("evaluation_config_sha256", "a" * 64),
    ("artifact_sha256", "a" * 64), ("packet_sha256", "a" * 64),
])
def test_full_packet_identity_matters(baseline, field, replacement):
    packet, _, _ = baseline
    with pytest.raises(ContractError, match="disclosure identity"):
        _prepare(baseline, packet=replace(packet, **{field: replacement}))


@pytest.mark.parametrize("field,replacement", [
    ("campaign_id", "campaign-3"), ("arena_core_commit", "a" * 40),
    ("campaign_profile_sha256", "a" * 64),
    ("integration_contract_sha256", "a" * 64), ("round_config_sha256", "a" * 64),
])
def test_full_arena_operating_identity_matters(baseline, field, replacement):
    packet, _, _ = baseline
    candidate = replace(packet, campaign=replace(packet.campaign, **{field: replacement}))
    with pytest.raises(ContractError, match="disclosure identity"):
        _prepare(baseline, packet=candidate)


@pytest.mark.parametrize("field,replacement", [
    ("packet_sha256", None), ("artifact_sha256", "A" * 64), ("round_id", ""),
    ("candidate_commit", "abc123"), ("campaign", {"campaign_id": "campaign-2"}),
])
def test_missing_or_noncanonical_packet_identity_fails_closed(baseline, field, replacement):
    with pytest.raises(ContractError):
        replace(baseline[0], **{field: replacement})


@pytest.mark.parametrize("patch", [
    {"transport_id": "another-transport"}, {"room_id": OTHER_ROOM}, {"member_id": OTHER_MEMBER}
])
def test_no_cross_route_disclosure(baseline, patch):
    with pytest.raises(ContractError, match="disclosure identity"):
        _prepare(baseline, route=replace(baseline[1], **patch))


def test_no_wrong_command_or_legacy_transport(baseline):
    with pytest.raises(ContractError, match="disclosure identity"):
        _prepare(baseline, command_id="cmd-2")
    with pytest.raises(ContractError, match="recorded durable"):
        replace(baseline[1], protocol="recorded-resume-v2")


@pytest.mark.parametrize("now", [True, 9, 20, 30])
def test_exact_window_both_boundaries(baseline, now):
    with pytest.raises(ContractError):
        _prepare(baseline, now=now)


@pytest.mark.parametrize("stage", ["PROPOSE", "CROSS_EXAMINE", DisclosureStage.DUEL, True])
def test_peer_or_wrong_stage_cannot_release(baseline, stage):
    with pytest.raises(ContractError, match="stage mismatch"):
        _prepare(baseline, stage=stage)


@pytest.mark.parametrize("payload", [
    None, True, {"authorization": "APPROVED", "seat": "READY", "claim": "PASS"}
])
def test_peer_assertion_cannot_be_disclosure_boundary(baseline, payload):
    packet, route, _ = baseline
    with pytest.raises(ContractError, match="missing trusted"):
        compare_disclosure(packet, route, "cmd-1", trusted_boundary=payload,
                           trusted_now_ms=10, trusted_current_stage=DisclosureStage.CROSS_EXAMINE)


def _observation(message, kind=ReceiptKind.OWN_ECHO):
    return LocalTransportObservation(message.route, message.command_id, kind,
                                     12, message.wire_sha256, None)


@pytest.mark.parametrize("kind", list(ReceiptKind))
def test_confirmed_local_receipt_produces_transport_only_link(baseline, kind):
    msg = _prepare(baseline, now=19)
    link = correlate_delivery(msg, trusted_observation=_observation(msg, kind))
    assert link.reference_sha256 == msg.reference_sha256
    assert link.sequence == 12
    assert set(asdict(link)) == {
        "reference_sha256", "route", "command_id", "receipt_kind", "sequence"
    }
    assert "source" not in {field.name for field in fields(link)}


@pytest.mark.parametrize("patch", [
    {"command_id": "cmd-2"}, {"wire_sha256": "b" * 64},
    {"route": RoomRoute("local-r3-fixture", OTHER_ROOM, MEMBER)},
    {"route": RoomRoute("local-r3-fixture", ROOM, OTHER_MEMBER)},
    {"route": RoomRoute("another-transport", ROOM, MEMBER)},
])
def test_cannot_link_mismatched_observation(baseline, patch):
    msg = _prepare(baseline)
    with pytest.raises(ContractError, match="receipt does not match"):
        correlate_delivery(msg, trusted_observation=replace(_observation(msg), **patch))


@pytest.mark.parametrize("patch", [
    {"kind": "unknown"}, {"kind": "own_echo"}, {"kind": True},
    {"sequence": True}, {"sequence": 0}, {"reply_to": "thread-1"}
])
def test_unknown_untyped_or_reply_not_a_receipt(baseline, patch):
    with pytest.raises(ContractError):
        replace(_observation(_prepare(baseline)), **patch)


def test_transport_peer_dict_is_not_a_receipt_even_with_matching_digest(baseline):
    msg = _prepare(baseline)
    with pytest.raises(ContractError, match="missing local intent or observation"):
        correlate_delivery(msg, trusted_observation={
            "status": "ELIGIBLE", "verification": "PASS", "wire_sha256": msg.wire_sha256,
            "command_id": "cmd-1", "sequence": 12, "kind": "own_echo",
        })
