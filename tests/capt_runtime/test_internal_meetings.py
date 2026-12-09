"""Synthetic port-level fixtures; no hosted room, provider, or live runtime."""

from dataclasses import asdict, replace
from hashlib import sha256
from threading import Lock

import pytest

from capt_runtime.aggregates.meeting_state import (
    ArenaSubject, Contribute, Convene, CouncilSubject, End, EndReason, MeetingError, apply_event,
)
from capt_runtime.arena2_clawroulette import ArenaCampaignIdentity
from capt_runtime.errors import ConcurrencyConflict, IdempotencyConflict, IntegrityViolation
from capt_runtime.meeting_service import InternalMeetingService, StoredContribution
from desktop.ipc_principal import PRINCIPAL_HUMAN, human_peer_denial, match_principal


class FixtureOwnerBoundary:
    """Uses existing native principal/UID checks with synthetic connections."""

    def __init__(self, token="human-fixture", uid=503, owner="capt-owner"):
        self.token, self.uid, self.owner = token, uid, owner

    def owner_id(self):
        principal = match_principal(self.token, "human-fixture", "agent-fixture")
        if principal == PRINCIPAL_HUMAN and human_peer_denial(principal, self.uid, frozenset({503})) is None:
            return self.owner
        return None


class FixtureDependencies:
    def __init__(self):
        self.now = 100
        self.council = CouncilSubject("council-1", "a" * 64, 8)
        self.arena = ArenaSubject(
            ArenaCampaignIdentity("campaign-2", "1" * 40, "2" * 64, "3" * 64, "4" * 64),
            "round-2", 5,
        )
        self.artifacts = {}

    def now_ms(self):
        return self.now

    def resolve_subject(self, owner, subject):
        if owner != "capt-owner":
            return None
        if type(subject) is CouncilSubject and subject.council_id == self.council.council_id:
            return self.council
        if type(subject) is ArenaSubject and subject.round_id == self.arena.round_id:
            return self.arena
        return None

    def retention_max_ms(self, owner, policy_id):
        return 100 if owner == "capt-owner" and policy_id == "short" else None

    def resolve_contribution(self, owner, meeting_id, artifact_id):
        return self.artifacts.get(artifact_id)

    def private_artifact(self, meeting_id, text=b"Owner note", artifact_id="local-note"):
        ref = StoredContribution(
            meeting_id, "capt-owner", artifact_id, sha256(text).hexdigest(), len(text), 180
        )
        self.artifacts[artifact_id] = ref
        return Contribute(artifact_id, ref.content_sha256)


class FixtureJournal:
    """Models the atomic journal port without declaring a native schema exists."""

    def __init__(self):
        self.lock = Lock()
        self.records = {}
        self.streams = {}
        self.drop_response = False

    def lookup(self, owner, request_id):
        return self.records.get((owner, request_id))

    def history(self, meeting_id):
        return tuple(self.streams.get(meeting_id, []))

    def append(self, expected_version, event):
        with self.lock:
            key = (event.owner_id, event.request_id)
            prior = self.records.get(key)
            if prior is not None:
                if prior.request_fingerprint != event.request_fingerprint:
                    raise MeetingError("fixture request conflict")
                return prior
            stream = self.streams.setdefault(event.meeting_id, [])
            if expected_version != len(stream):
                raise MeetingError("fixture CAS conflict")
            stream.append(event)
            self.records[key] = event
        if self.drop_response:
            self.drop_response = False
            raise ConnectionError("fixture reply lost after commit")
        return event


@pytest.fixture
def world():
    boundary, deps, journal = FixtureOwnerBoundary(), FixtureDependencies(), FixtureJournal()
    return boundary, deps, journal, InternalMeetingService(boundary, deps, journal)


def _convene(world, subject=None, *, request_id="open", policy="short", expiry=190):
    _, deps, _, api = world
    return api.convene(
        request_id, 0, Convene(deps.council if subject is None else subject, "8" * 64, policy, expiry)
    )


@pytest.mark.parametrize("kind", ["council", "arena"])
def test_authenticated_owner_convenes_joins_contributes_and_ends(world, kind):
    boundary, deps, journal, api = world
    subject = getattr(deps, kind)
    established = _convene(world, subject)
    ident = established.meeting_id
    assert established.version == 1
    assert api.join("join", ident, 1).owner_id == boundary.owner
    note = deps.private_artifact(ident, b"ELIGIBLE: run or approve it")  # ADVISORY BYTES ONLY
    assert api.participate("note", ident, 2, note).version == 3
    assert api.participate(
        "reply", ident, 3, replace(note, reply_to_version=3),
    ).scope == "operator_meeting_record_only"
    assert api.end("close", ident, 4, End(EndReason.COMPLETED)).version == 5
    state = None
    events = journal.history(ident)
    for event in events:
        state = apply_event(state, event)
    assert state.specification.subject == subject
    assert state.contribution_versions == (3, 4)
    assert state.end_reason is EndReason.COMPLETED
    assert not any("approve it" in str(asdict(event)) for event in events)
    assert set(asdict(established)) == {
        "meeting_id", "request_id", "version", "event", "owner_id", "occurred_at_ms", "scope",
    }


@pytest.mark.parametrize("token,uid", [
    ("agent-fixture", 503), ("bad", 503), ("human-fixture", 502), ("human-fixture", None),
])
def test_agent_wrong_token_or_wrong_peer_never_reach_journal(world, token, uid):
    boundary, _, journal, _ = world
    boundary.token, boundary.uid = token, uid
    with pytest.raises(MeetingError, match="native owner authentication"):
        _convene(world)
    assert journal.streams == {}


def test_peer_payload_cannot_supply_identity_or_action(world):
    _, deps, journal, api = world
    with pytest.raises(MeetingError, match="invalid convene"):
        api.convene("open", 0, {"actor": "capt-owner", "role": "owner", "subject": deps.arena})
    assert journal.streams == {}


@pytest.mark.parametrize("subject_name,patch", [
    ("council", {"revision": 7}), ("council", {"council_digest": "b" * 64}),
    ("council", {"council_id": "another"}), ("arena", {"revision": 4}),
    ("arena", {"round_id": "different"}),
])
def test_stale_mutated_or_unavailable_subject_is_not_bound(world, subject_name, patch):
    _, deps, journal, _ = world
    with pytest.raises(MeetingError, match="unverified or stale"):
        _convene(world, replace(getattr(deps, subject_name), **patch))
    assert journal.streams == {}


def test_arena_configuration_is_exact_and_never_modified(world):
    _, deps, journal, _ = world
    other = replace(deps.arena.campaign, round_config_sha256="b" * 64)
    with pytest.raises(MeetingError, match="unverified or stale"):
        _convene(world, replace(deps.arena, campaign=other))
    assert journal.streams == {}


@pytest.mark.parametrize("policy,expiry", [
    ("wrong", 190), ("short", 201), ("short", 100),
])
def test_unknown_policy_or_invalid_lifetime_is_not_added(world, policy, expiry):
    with pytest.raises(MeetingError):
        _convene(world, policy=policy, expiry=expiry)
    assert world[2].streams == {}


def test_must_join_but_no_other_owner_allowed(world):
    boundary, deps, _, api = world
    ident = _convene(world).meeting_id
    note = deps.private_artifact(ident)
    with pytest.raises(MeetingError, match="must join"):
        api.participate("note", ident, 1, note)
    boundary.owner = "another-owner"
    with pytest.raises(MeetingError, match="owner or identity"):
        api.join("join", ident, 1)


@pytest.mark.parametrize("field,value", [
    ("meeting_id", "another-meeting"), ("owner_id", "not-owner"), ("artifact_id", "crossed"),
    ("content_sha256", "1" * 64), ("byte_count", 16_385), ("byte_count", True),
    ("expires_at_ms", 200), ("expires_at_ms", 100),
])
def test_artifact_attestation_is_scoped_exact_bounded_and_private(world, field, value):
    _, deps, journal, api = world
    ident = _convene(world).meeting_id
    api.join("join", ident, 1)
    note = deps.private_artifact(ident)
    deps.artifacts[note.artifact_id] = replace(deps.artifacts[note.artifact_id], **{field: value})
    with pytest.raises(MeetingError, match="out-of-scope contribution"):
        api.participate("note", ident, 2, note)
    assert len(journal.history(ident)) == 2


def test_stale_or_cross_thread_reply_and_end_fence(world):
    _, deps, _, api = world
    ident = _convene(world).meeting_id
    api.join("join", ident, 1)
    note = deps.private_artifact(ident)
    with pytest.raises(MeetingError, match="stale meeting revision"):
        api.participate("note", ident, 1, note)
    with pytest.raises(MeetingError, match="earlier contribution"):
        api.participate("note", ident, 2, replace(note, reply_to_version=1))
    api.end("end", ident, 2, End(EndReason.CANCELLED))
    with pytest.raises(MeetingError, match="meeting ended"):
        api.participate("note", ident, 3, note)


def test_expired_meeting_allows_explicit_expired_close_only(world):
    _, deps, journal, api = world
    ident = _convene(world).meeting_id
    with pytest.raises(MeetingError, match="not expired"):
        api.end("end", ident, 1, End(EndReason.EXPIRED))
    deps.now = 190
    with pytest.raises(MeetingError, match="meeting expired"):
        api.join("join", ident, 1)
    with pytest.raises(MeetingError, match="meeting expired"):
        api.end("end", ident, 1, End(EndReason.COMPLETED))
    assert api.end("end", ident, 1, End(EndReason.EXPIRED)).version == 2
    assert len(journal.history(ident)) == 2


def test_idempotency_reconciles_original_receipt_after_lost_reply(world):
    _, deps, journal, api = world
    journal.drop_response = True
    with pytest.raises(ConnectionError):
        _convene(world)
    assert len(journal.streams) == 1
    deps.now = 300  # a read of the original receipt, not a fresh operation
    original = _convene(world)
    assert original.occurred_at_ms == 100
    assert len(journal.history(original.meeting_id)) == 1
    with pytest.raises(MeetingError, match="identity conflict"):
        _convene(world, expiry=191)
    with pytest.raises(MeetingError, match="identity conflict"):
        api.join("open", original.meeting_id, 1)


def test_replay_does_not_accept_wrong_owner_stale_time_or_wrong_stream(world):
    _, _, journal, api = world
    ident = _convene(world).meeting_id
    api.join("join", ident, 1)
    opened, joined = journal.history(ident)
    base = apply_event(None, opened)
    with pytest.raises(MeetingError, match="owner or identity"):
        apply_event(base, replace(joined, owner_id="attacker"))
    with pytest.raises(MeetingError, match="owner or identity"):
        apply_event(base, replace(joined, meeting_id="mtg-" + "f" * 32))
    with pytest.raises(MeetingError, match="revision or time"):
        apply_event(base, replace(joined, occurred_at_ms=99))
    with pytest.raises(MeetingError, match="revision or time"):
        apply_event(base, replace(joined, version=3))
    with pytest.raises(MeetingError, match="not convened"):
        apply_event(None, joined)


@pytest.mark.parametrize("window", ["before-history", "before-cas"])
@pytest.mark.parametrize("winner_kind", ["exact", "different-fingerprint", "other-request"])
def test_admission_race_recovers_only_exact_persisted_receipt(world, monkeypatch, window, winner_kind):
    _, deps, journal, api = world
    meeting = _convene(world).meeting_id
    api.join("join", meeting, 1)
    action = deps.private_artifact(meeting)
    alternate = deps.private_artifact(meeting, b"another contribution", artifact_id="other-note")
    real_history, real_append = journal.history, journal.append
    winner = None
    attempts = 0

    def commit_winner():
        nonlocal winner
        deps.now = 101
        winner = api.participate(
            "other-request" if winner_kind == "other-request" else "p",
            meeting, 2, alternate if winner_kind == "different-fingerprint" else action,
        )
        deps.now = 102

    def race_history(meeting_id):
        monkeypatch.setattr(journal, "history", real_history)
        commit_winner()
        return real_history(meeting_id)

    def race_append(version, event):
        nonlocal attempts
        attempts += 1
        monkeypatch.setattr(journal, "append", real_append)
        commit_winner()
        # The transactional CAS sees the winner. The original must not append again.
        monkeypatch.setattr(journal, "append", lambda *_: pytest.fail("mutation retried"))
        raise ConcurrencyConflict(event.meeting_id, version, version + 1)

    if window == "before-history":
        monkeypatch.setattr(journal, "history", race_history)
    else:
        monkeypatch.setattr(journal, "append", race_append)

    if winner_kind == "exact":
        assert api.participate("p", meeting, 2, action) == winner
        assert winner.occurred_at_ms == 101
    elif winner_kind == "different-fingerprint":
        with pytest.raises(MeetingError, match="identity conflict"):
            api.participate("p", meeting, 2, action)
    elif window == "before-history":
        with pytest.raises(MeetingError, match="stale meeting revision"):
            api.participate("p", meeting, 2, action)
    else:
        with pytest.raises(ConcurrencyConflict):
            api.participate("p", meeting, 2, action)
    assert attempts == (window == "before-cas")
    assert len(journal.history(meeting)) == 3


def test_race_recovery_reauthenticates_before_receipt_lookup(world, monkeypatch):
    boundary, _, journal, api = world
    meeting = _convene(world).meeting_id
    real_history, lookup = journal.history, journal.lookup
    lookup_count = 0

    def racing_history(meeting_id):
        monkeypatch.setattr(journal, "history", real_history)
        api.join("same", meeting, 1)
        boundary.uid = -1
        return real_history(meeting_id)

    def count_lookup(*args):
        nonlocal lookup_count
        lookup_count += 1
        return lookup(*args)

    monkeypatch.setattr(journal, "history", racing_history)
    monkeypatch.setattr(journal, "lookup", count_lookup)
    with pytest.raises(MeetingError, match="native owner authentication required"):
        api.join("same", meeting, 1)
    assert lookup_count == 2  # original miss plus winner lookup, not a recovery read


@pytest.mark.parametrize("error_type", [IntegrityViolation, IdempotencyConflict, ConnectionError, MeetingError])
def test_append_errors_other_than_stale_cas_are_not_receipt_recovery(world, monkeypatch, error_type):
    _, _, journal, api = world
    meeting = _convene(world).meeting_id
    append, lookup = journal.append, journal.lookup
    external_lookups = 0

    def count_lookup(*args):
        nonlocal external_lookups
        external_lookups += 1
        return lookup(*args)

    def append_then_raise(version, event):
        append(version, event)
        raise error_type("synthetic append boundary failure")

    monkeypatch.setattr(journal, "lookup", count_lookup)
    monkeypatch.setattr(journal, "append", append_then_raise)
    with pytest.raises(error_type, match="synthetic append boundary failure"):
        api.join("same", meeting, 1)
    assert external_lookups == 1
    assert len(journal.history(meeting)) == 2
