"""Fixture-only tests of actual encrypted, private CAPT EventStore persistence."""

import base64
import hashlib
import os
from pathlib import Path
from socket import AF_UNIX, socketpair
import subprocess
import sys
from dataclasses import replace

import pytest

from capt_runtime import commands
from capt_runtime.aggregates.meeting_state import Contribute, Convene, End, EndReason, MeetingError
from capt_runtime.contracts import require
from capt_runtime.errors import ConcurrencyConflict, ContractViolation, IntegrityViolation
from capt_runtime.meeting_event_store import MeetingLedgerBinding, PrivateMeetingJournal
from capt_runtime.meeting_service import InternalMeetingService
from capt_runtime.replay import ReplayState, _apply, full_replay
from capt_runtime.store import AppendRequest, EventStore
from desktop.ipc_principal import (
    PRINCIPAL_HUMAN, human_peer_denial, match_principal, peer_uid,
)
from test_internal_meetings import FixtureDependencies


class LocalPrincipalBoundary:
    """Authenticate through actual socket peer credentials, with fixture tokens."""

    def __init__(self, connection, token="fixture-human", allowed=None):
        self.connection, self.token = connection, token
        self.allowed = frozenset({os.geteuid()}) if allowed is None else allowed

    def owner_id(self):
        principal = match_principal(self.token, "fixture-human", "fixture-agent")
        if principal != PRINCIPAL_HUMAN:
            return None
        if human_peer_denial(principal, peer_uid(self.connection), self.allowed) is not None:
            return None
        return "capt-owner"


@pytest.fixture
def local(tmp_path, monkeypatch):
    key = hashlib.sha256(b"not a credential: private meeting fixture only").digest()
    monkeypatch.setenv("CAPT_STATE_KEY_B64", base64.b64encode(key).decode("ascii"))
    key_sha = hashlib.sha256(key).hexdigest()
    a, b = socketpair(AF_UNIX)
    with a, b:
        yield tmp_path.resolve(), key_sha, LocalPrincipalBoundary(a)


def _binding(scope="scope-a", ledger="1" * 32):
    return MeetingLedgerBinding(scope, "capt-owner", ledger)


def _open(local, binding=None, dirname="meeting"):
    root, key_sha, boundary = local
    bind = _binding() if binding is None else binding
    return PrivateMeetingJournal.create(
        root / dirname, bind, boundary=boundary, fixture_key_sha256=key_sha, now_ms=99,
    )


def _reopen(local, binding=None, dirname="meeting"):
    root, key_sha, boundary = local
    return PrivateMeetingJournal.reopen(
        root / dirname, _binding() if binding is None else binding,
        boundary=boundary, fixture_key_sha256=key_sha,
    )


def _convene(service, deps, *, name="open", arena=False):
    return service.convene(name, 0, Convene(
        deps.arena if arena else deps.council, "8" * 64, "short", 190
    ))


@pytest.mark.parametrize("use_arena", [False, True])
def test_disk_rehydrates_both_subjects_and_contains_only_opaque_contribution(local, use_arena):
    root, _, boundary = local
    deps = FixtureDependencies()
    journal = _open(local)
    service = InternalMeetingService(boundary, deps, journal)
    opened = _convene(service, deps, arena=use_arena)
    meeting_id = opened.meeting_id
    service.join("join", meeting_id, 1)
    text = b"synthetic private original text; never stored in meeting ledger"
    ref = deps.private_artifact(meeting_id, text)
    service.participate("note", meeting_id, 2, ref)
    service.end("end", meeting_id, 3, End(EndReason.COMPLETED))
    prior_chain = journal._store.verify_chain()
    journal.close()
    assert text not in (root / "meeting" / "meeting-events.sqlite3").read_bytes()
    journal = _reopen(local)
    try:
        assert journal._store.verify_chain() == prior_chain
        state = journal.rehydrate()[meeting_id]
        assert state.end_reason is EndReason.COMPLETED
        assert state.specification.subject == (deps.arena if use_arena else deps.council)
        assert journal.history(meeting_id)[2].action == ref
        assert InternalMeetingService(boundary, deps, journal).convene(
            "open", 0, Convene(state.specification.subject, "8" * 64, "short", 190)
        ) == opened
        assert len(journal._store.pending_outbox()) == 5  # no outbox drain registered
    finally:
        journal.close()



def test_new_contribution_shape_does_not_admit_text_or_scoring_fields(local):
    _, _, boundary = local
    deps = FixtureDependencies()
    journal = _open(local)
    try:
        service = InternalMeetingService(boundary, deps, journal)
        meeting_id = _convene(service, deps).meeting_id
        service.join("join", meeting_id, 1)
        service.participate("note", meeting_id, 2, deps.private_artifact(meeting_id))
        _, _, envelope = journal._store.read_stream("meeting-" + meeting_id)
        for field in ("text", "score", "authorization", "verification"):
            suspect = dict(envelope, payload={**envelope["payload"], field: "synthetic"})
            with pytest.raises(ContractViolation):
                require("EventEnvelope", suspect)
    finally:
        journal.close()


def test_identical_ids_across_bound_scopes_have_independent_receipts(local):
    _, _, boundary = local
    deps = FixtureDependencies()
    a = _open(local)
    other = _binding("scope-b", "2" * 32)
    b = _open(local, other, "meeting-b")
    try:
        first = _convene(InternalMeetingService(boundary, deps, a), deps)
        second = _convene(InternalMeetingService(boundary, deps, b), deps)
        assert first.meeting_id == second.meeting_id
        assert a._store.head_chain() != b._store.head_chain()
        InternalMeetingService(boundary, deps, a).join("join", first.meeting_id, 1)
        assert b.lookup("capt-owner", "join") is None
        assert not b.rehydrate()[first.meeting_id].joined
        assert len(a.history(first.meeting_id)) == 2
    finally:
        a.close()
        b.close()
    # Foreign scope and unique ledger ID are both denied on reopen.
    for wrong in (other, replace(_binding(), ledger_id="3" * 32)):
        with pytest.raises(MeetingError, match="marker mismatch"):
            _reopen(local, wrong)


def test_schema_valid_meeting_event_rejected_by_generic_store_and_replay(local):
    root, _, boundary = local
    deps = FixtureDependencies()
    private = _open(local)
    default = EventStore(str(root / "generic.sqlite3"))
    try:
        r = _convene(InternalMeetingService(boundary, deps, private), deps)
        stream = "meeting-" + r.meeting_id
        envelope, = private._store.read_stream(stream)
        require("EventEnvelope", envelope)
        request = AppendRequest(stream, "meeting", 0, envelope, private._store.load_state(stream))
        with pytest.raises(IntegrityViolation, match="bound private ledger"):
            default.commit_command([request], "denied", "unused", "denied")
        assert default.head_sequence() == 0
        assert default.read_stream(stream) == []
        with pytest.raises(IntegrityViolation, match="meeting-only replay"):
            full_replay(private._store)
        foreign = dict(envelope, eventId="fixture-foreign",
                       payload=dict(envelope["payload"], scopeId="foreign"))
        ordinary_payload = {"eventType": "MissionResumed", "checkpointId": "cp-fixture",
                            "resumedFromGlobalSequence": 1}
        ordinary_event = dict(envelope, eventType="MissionResumed", eventId="fixture-ordinary",
                              payload=ordinary_payload)
        for bad in (ordinary_event, foreign):
            request = AppendRequest(stream, "meeting", 1, bad, {})
            with pytest.raises(IntegrityViolation):
                private._store.commit_command([request], "other", "unused", "other")
        assert private._store.head_sequence() == 2
    finally:
        default.close()
        private.close()




@pytest.mark.parametrize("malformed", [{}, None, ["bad"], "not-a-payload"])
def test_ordinary_malformed_payload_retains_contract_failure_and_rolls_back(malformed):
    stream = "mission-synthetic"
    occurred = "2026-12-09T00:00:00Z"
    fingerprint = commands.fingerprint("resume_fixture", {})
    metadata = commands.command("cmd-fixture", "idem-fixture", fingerprint, "fixture",
                                "capt-owner", "human", occurred)
    payload = {"eventType": "MissionResumed", "checkpointId": "cp-fixture",
               "resumedFromGlobalSequence": 1}
    envelope = commands.envelope("event-fixture", stream, "MissionResumed",
                                 payload, metadata, occurred)
    require("EventEnvelope", envelope)
    envelope["payload"] = malformed
    store = EventStore(":memory:")
    try:
        with pytest.raises(ContractViolation):
            store.commit_command([AppendRequest(stream, "mission", 0, envelope, {})],
                                 "idem-fixture", fingerprint, "cmd-fixture")
        assert store.head_sequence() == 0
        assert store.pending_outbox() == []
        assert store.all_aggregates() == []
        assert store.find_idempotent("idem-fixture") is None
    finally:
        store.close()


def test_schema_valid_ordinary_event_on_reserved_stream_denied_and_vice_versa(local):
    root, _, boundary = local
    deps = FixtureDependencies()
    bound = _open(local)
    ordinary = EventStore(str(root / "other.sqlite3"))
    try:
        r = _convene(InternalMeetingService(boundary, deps, bound), deps)
        stream = "meeting-" + r.meeting_id
        meeting, = bound._store.read_stream(stream)
        historical = dict(
            meeting, eventId="fixture-resumed", eventType="MissionResumed",
            payload={"eventType": "MissionResumed", "checkpointId": "cp-fixture",
                     "resumedFromGlobalSequence": 1},
        )
        require("EventEnvelope", historical)
        with pytest.raises(IntegrityViolation, match="bound private ledger"):
            ordinary.commit_command(
                [AppendRequest(stream, "meeting", 0, historical, {})], "hist", "h", "hist"
            )
        normal_stream = "mission-synthetic"
        wrong = dict(meeting, eventId="fixture-wrong", streamId=normal_stream, correlationId=normal_stream)
        require("EventEnvelope", wrong)
        with pytest.raises(IntegrityViolation, match="bound private ledger"):
            ordinary.commit_command(
                [AppendRequest(normal_stream, "mission", 0, wrong, {})], "wrong", "w", "wrong"
            )
        with pytest.raises(IntegrityViolation, match="meeting event stream identity"):
            bound._store.commit_command(
                [AppendRequest(normal_stream, "meeting", 0, wrong, {})], "wrong", "w", "wrong"
            )
        assert ordinary.head_sequence() == 0
        assert bound._store.head_sequence() == 2
        with pytest.raises(IntegrityViolation, match="publication is disabled"):
            bound._store.dispatch()
    finally:
        ordinary.close()
        bound.close()


def test_reopen_does_not_follow_symlinked_store_file(local):
    root, _, _ = local
    journal = _open(local)
    journal.close()
    db = root / "meeting" / "meeting-events.sqlite3"
    target = root / "unrelated.sqlite3"
    db.rename(target)
    db.symlink_to(target)
    with pytest.raises(MeetingError, match="not a symlink"):
        _reopen(local)


@pytest.mark.parametrize("stream,header,payload_type", [
    ("meeting-mtg-ordinary", None, "MissionResumed"),
    ("mission-synthetic", "MeetingJoined", "MissionResumed"),
    ("mission-synthetic", None, "MeetingJoined"),
])
def test_generic_fold_rejects_meeting_in_any_discriminant_when_header_is_optional(
    stream, header, payload_type
):
    event = {"streamId": stream, "streamVersion": 1, "payload": {"eventType": payload_type}}
    if header is not None:
        event["eventType"] = header
    state = ReplayState()
    with pytest.raises(IntegrityViolation, match="meeting-only replay"):
        _apply(state, event)
    assert state.aggregates == {}
    assert state.applied == 0


def test_existing_generic_database_path_is_never_opened_via_private_reopen(local):
    root, key_sha, boundary = local
    default_root = root / "generic"
    default_root.mkdir(mode=0o700)
    db = default_root / "meeting-events.sqlite3"
    store = EventStore(str(db))
    store.close()
    before = db.read_bytes()
    with pytest.raises(MeetingError, match="path missing"):
        PrivateMeetingJournal.reopen(
            default_root, _binding(), boundary=boundary, fixture_key_sha256=key_sha,
        )
    assert db.read_bytes() == before


def test_me01_fabricated_matching_marker_can_reach_constructor_then_fails_genesis(
    local, monkeypatch,
):
    root, _, _ = local
    directory = root / "unrelated-same-key"
    directory.mkdir(mode=0o700)
    db = directory / "meeting-events.sqlite3"
    generic = EventStore(str(db))
    generic.close()
    marker = directory / "meeting-scope.v1"
    marker.write_bytes(_binding().marker)
    marker.chmod(0o600)

    constructor_calls = []
    original = EventStore.__init__

    def observed_constructor(store, path):
        constructor_calls.append(path)
        return original(store, path)

    monkeypatch.setattr(EventStore, "__init__", observed_constructor)
    with pytest.raises(IntegrityViolation, match="has no binding"):
        _reopen(local, dirname=directory.name)
    assert constructor_calls == [str(db)]


@pytest.mark.parametrize("token,wrong_uid", [("fixture-agent", False), ("fixture-human", True)])
def test_live_unix_peers_without_human_identity_or_valid_uid_are_denied(local, token, wrong_uid):
    root, key_sha, authenticated = local
    journal = _open(local)
    journal.close()
    with pytest.raises(MeetingError, match="native meeting ledger owner"):
        boundary = LocalPrincipalBoundary(
            authenticated.connection, token=token, allowed=frozenset({os.geteuid() + 1})
            if wrong_uid else None,
        )
        PrivateMeetingJournal.reopen(root / "meeting", _binding(), boundary=boundary,
                                     fixture_key_sha256=key_sha)
    assert peer_uid(authenticated.connection) == os.geteuid()


def test_rechecks_owner_on_existing_handle(local):
    _, _, boundary = local
    journal = _open(local)
    boundary.token = "fixture-agent"
    try:
        with pytest.raises(MeetingError, match="native meeting ledger owner"):
            journal.rehydrate()
        with pytest.raises(MeetingError, match="native meeting ledger owner"):
            journal.lookup("capt-owner", "open")
        with pytest.raises(MeetingError, match="native meeting ledger owner"):
            journal.history("mtg-" + "a" * 32)
    finally:
        journal.close()


def test_scope_marker_cannot_relabel_an_existing_ledger(local):
    root, _, _ = local
    new_binding = _binding("foreign", "2" * 32)
    journal = _open(local)
    journal.close()
    (root / "meeting" / "meeting-scope.v1").write_bytes(new_binding.marker)
    with pytest.raises(IntegrityViolation, match="foreign meeting ledger identity"):
        _reopen(local, new_binding)


def test_rejects_missing_fixture_key_before_ephemeral_creation(local, monkeypatch):
    root, key_sha, boundary = local
    monkeypatch.delenv("CAPT_STATE_KEY_B64")
    with pytest.raises(MeetingError, match="fixture key"):
        PrivateMeetingJournal.create(root / "not-created", _binding(), boundary=boundary,
                                     fixture_key_sha256=key_sha, now_ms=99)
    assert not (root / "not-created").exists()


def test_cas_race_and_idempotency_do_not_duplicate_admission(local, monkeypatch):
    _, _, boundary = local
    deps = FixtureDependencies()
    a = _open(local)
    b = _reopen(local)
    service_a, service_b = InternalMeetingService(boundary, deps, a), InternalMeetingService(boundary, deps, b)
    try:
        meeting_id = _convene(service_a, deps).meeting_id
        commit = a._store.commit_command

        def commit_race(*args, **kwargs):
            service_b.join("wins", meeting_id, 1)
            return commit(*args, **kwargs)

        monkeypatch.setattr(a._store, "commit_command", commit_race)
        with pytest.raises(ConcurrencyConflict):
            service_a.join("loses", meeting_id, 1)
        assert a.lookup("capt-owner", "loses") is None
        r = service_a.join("wins", meeting_id, 1)
        assert r.version == 2
        assert len(a.history(meeting_id)) == 2
        with pytest.raises(MeetingError, match="identity conflict"):
            service_b.end("wins", meeting_id, 2, End(EndReason.COMPLETED))
    finally:
        a.close()
        b.close()


def test_unauthorized_native_revision_does_not_append(local):
    _, _, boundary = local
    deps = FixtureDependencies()
    journal = _open(local)
    try:
        service = InternalMeetingService(boundary, deps, journal)
        with pytest.raises(MeetingError, match="stale meeting subject"):
            service.convene("open", 0, Convene(
                replace(deps.council, revision=7), "8" * 64, "short", 190
            ))
        assert journal._store.head_sequence() == 1
        assert journal.lookup("capt-owner", "open") is None
    finally:
        journal.close()


def test_crash_after_commit_rehydrates_original_receipt(local):
    root, key_sha, boundary = local
    journal = _open(local)
    journal.close()
    repo = Path(__file__).resolve().parents[2]
    body = """
import os, runpy, sys
from pathlib import Path
from socket import AF_UNIX, socketpair
fx = runpy.run_path(sys.argv[3])
a, b = socketpair(AF_UNIX)
boundary = fx["LocalPrincipalBoundary"](a)
binding = fx["_binding"]()
journal = fx["PrivateMeetingJournal"].reopen(Path(sys.argv[1]), binding, boundary=boundary,
                                              fixture_key_sha256=sys.argv[2])
deps = fx["FixtureDependencies"]()
fn = journal._store.commit_command
def lost_after_commit(*args, **kwargs):
    fn(*args, **kwargs)
    os._exit(79)
journal._store.commit_command = lost_after_commit
service = fx["InternalMeetingService"](boundary, deps, journal)
fx["_convene"](service, deps)
os._exit(80)
"""
    env = dict(os.environ, PYTHONPATH=os.pathsep.join((str(repo), str(Path(__file__).parent))))
    result = subprocess.run(
        [sys.executable, "-B", "-c", body, str(root / "meeting"), key_sha, __file__],
        cwd=repo, env=env, capture_output=True, timeout=15,
    )
    assert result.returncode == 79, result.stderr.decode()
    journal = _reopen(local)
    try:
        deps = FixtureDependencies()
        receipt = _convene(InternalMeetingService(boundary, deps, journal), deps)
        assert receipt.version == 1
        assert len(journal.history(receipt.meeting_id)) == 1
        assert journal._store.head_sequence() == 2
    finally:
        journal.close()


def test_durable_exact_receipt_wins_between_journal_lookup_and_history(local, monkeypatch):
    _, _, boundary = local
    original = _open(local)
    duplicate = _reopen(local)
    deps = FixtureDependencies()
    original_api = InternalMeetingService(boundary, deps, original)
    duplicate_api = InternalMeetingService(boundary, deps, duplicate)
    try:
        meeting = _convene(original_api, deps).meeting_id
        real_lookup = original.lookup
        misses = 0
        winner = None

        def interleaved_lookup(owner_id, request_id):
            nonlocal misses, winner
            prior = real_lookup(owner_id, request_id)
            if request_id == "same-join" and prior is None:
                misses += 1
                if misses == 2:
                    deps.now = 102
                    winner = duplicate_api.join(request_id, meeting, 1)
            return prior

        monkeypatch.setattr(original, "lookup", interleaved_lookup)
        assert original_api.join("same-join", meeting, 1) == winner
        assert misses == 2
        assert original.history(meeting)[-1].occurred_at_ms == 102
        assert len(original.history(meeting)) == 2
    finally:
        original.close()
        duplicate.close()
