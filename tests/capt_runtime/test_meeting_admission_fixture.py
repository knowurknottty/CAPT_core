"""Only synthetic tokens, grants, keys and scratch ledgers."""
import base64
import hashlib
import os
import socket
from dataclasses import replace

import pytest

from capt_runtime.aggregates.meeting_state import (
    Contribute, Convene, CouncilSubject, End, EndReason, MeetingError,
)
from capt_runtime.meeting_admission_fixture import (
    FixtureAdmissionPolicy, FixtureArtifactAccess, open_owner_meeting_fixture,
)
from capt_runtime.meeting_event_store import MeetingLedgerBinding
from capt_runtime.meeting_service import StoredContribution
from test_internal_meetings import FixtureDependencies

DIGEST = "1" * 64


@pytest.fixture
def setup(tmp_path, monkeypatch):
    key = hashlib.sha256(b"synthetic owner meeting admission key").digest()
    monkeypatch.setenv("CAPT_STATE_KEY_B64", base64.b64encode(key).decode())
    left, right = socket.socketpair()
    with left, right:
        yield left, tmp_path.resolve() / "only-scratch", hashlib.sha256(key).hexdigest()


def config(subject=None):
    return FixtureAdmissionPolicy(
        MeetingLedgerBinding("scope", "owner", "1" * 32), os.geteuid(),
        (subject or CouncilSubject("council", DIGEST, 1),),
    )


def open_fixture(setup, policy, *, create=False, token="human-test", now=100, **overrides):
    sock, directory, digest = setup
    kwargs = dict(
        fixture_human_token="human-test", fixture_agent_token="agent-test", policy=policy,
        directory=directory, fixture_key_sha256=digest, now_ms=lambda: now, create=create,
    )
    return open_owner_meeting_fixture(sock, token, **(kwargs | overrides))


@pytest.mark.parametrize("case", ["agent", "foreign-token", "wrong-uid", "same-tokens", "unknown-uid", "closed", "tcp"])
def test_auth_denies_before_creation(setup, case, monkeypatch):
    sock, directory, digest = setup
    policy = config()
    token = {"agent": "agent-test", "foreign-token": "bad"}.get(case, "human-test")
    if case == "wrong-uid":
        policy = replace(policy, owner_uid=os.geteuid() + 1)
    if case == "unknown-uid":
        monkeypatch.setattr("capt_runtime.meeting_admission_fixture.peer_uid", lambda conn: None)
    if case == "closed":
        sock.close()
    replacement = socket.socket(socket.AF_INET) if case == "tcp" else None
    try:
        with pytest.raises(MeetingError, match="native owner authentication required"):
            with open_fixture(
                (replacement or sock, directory, digest), policy, create=True, token=token,
                **({"fixture_agent_token": "human-test"} if case == "same-tokens" else {}),
            ):
                pytest.fail("unauthorized fixture yielded a service")
    finally:
        if replacement is not None:
            replacement.close()
    assert not directory.exists()


def convene(service, policy, *, subject=None, request="convene"):
    return service.convene(request, 0, Convene(
        subject or policy.subjects[0], DIGEST, policy.retention_policy_id, 200,
    ))


@pytest.mark.parametrize("subject_kind", ["council", "arena"])
def test_actual_peer_exact_subject_and_same_receipt_across_reconnect(setup, subject_kind):
    subject = FixtureDependencies().arena if subject_kind == "arena" else None
    policy = config(subject)
    with open_fixture(setup, policy, create=True) as service:
        latest = policy.subjects[0]
        with pytest.raises(MeetingError, match="unverified or stale"):
            convene(service, policy, subject=replace(latest, revision=latest.revision + 1))
        opened = convene(service, policy)
        meeting = opened.meeting_id
        service.join("join", meeting, 1)
    with pytest.raises(MeetingError, match="authentication required"):
        service.join("join", meeting, 1)

    action = Contribute("artifact", DIGEST)
    ref = StoredContribution(meeting, policy.binding.owner_id, "artifact", DIGEST, 8, 190)
    policy = replace(policy, artifacts=(FixtureArtifactAccess(policy.binding, latest, ref),))
    with open_fixture(setup, policy) as service:
        assert convene(service, policy) == opened
        first = service.participate("p1", meeting, 2, action)
    left, right = socket.socketpair()
    with left, right, open_fixture((left, *setup[1:]), policy, now=191) as service:
        assert service.participate("p1", meeting, 2, action) == first
        with pytest.raises(MeetingError, match="unverified or out-of-scope"):
            service.participate("p2", meeting, 3, action)
        with pytest.raises(MeetingError, match="identity conflict"):
            service.participate("p1", meeting, 2, replace(action, content_sha256="2" * 64))
        closed = service.end("end", meeting, 3, End(EndReason.COMPLETED))
        assert closed.version == 4
    with open_fixture(setup, policy, now=192) as service:
        assert service.end("end", meeting, 3, End(EndReason.COMPLETED)) == closed
        with pytest.raises(MeetingError, match="meeting ended"):
            service.participate("after-end", meeting, 4, action)


@pytest.mark.parametrize("case", ["scope", "ledger", "grant-owner", "subject", "revision", "meeting", "digest", "duplicate", "too-late"])
def test_artifact_must_bind_every_dimension_before_append(setup, case):
    policy = config()
    subject = policy.subjects[0]
    with open_fixture(setup, policy, create=True) as service:
        meeting = convene(service, policy).meeting_id
        service.join("join", meeting, 1)
        other_meeting = convene(service, policy, request="also-convene").meeting_id
    action = Contribute("artifact", DIGEST)
    valid = FixtureArtifactAccess(
        policy.binding, subject, StoredContribution(meeting, policy.binding.owner_id, "artifact", DIGEST, 9, 199),
    )
    binding, ref = valid.binding, valid.contribution
    invalid = {
        "scope": replace(valid, binding=replace(binding, scope_id="other")),
        "ledger": replace(valid, binding=replace(binding, ledger_id="2" * 32)),
        "grant-owner": replace(valid, contribution=replace(ref, owner_id="foreign-owner")),
        "subject": replace(valid, subject=replace(subject, council_id="other")),
        "revision": replace(valid, subject=replace(subject, revision=2)),
        "meeting": replace(valid, contribution=replace(ref, meeting_id=other_meeting)),
        "digest": replace(valid, contribution=replace(ref, content_sha256="2" * 64)),
        "duplicate": valid,
        "too-late": replace(valid, contribution=replace(ref, expires_at_ms=201)),
    }[case]
    grants = (invalid, invalid) if case == "duplicate" else (invalid,)
    with open_fixture(setup, replace(policy, artifacts=grants)) as service:
        with pytest.raises(MeetingError, match="unverified or out-of-scope"):
            service.participate("same-request", meeting, 2, action)
    with open_fixture(setup, replace(policy, artifacts=(valid,))) as service:
        assert service.participate("same-request", meeting, 2, action).version == 3


def test_same_owner_and_subject_cannot_open_other_ledger(setup):
    policy = config()
    with open_fixture(setup, policy, create=True) as service:
        convene(service, policy)
    other = replace(policy, binding=replace(policy.binding, ledger_id="2" * 32))
    with pytest.raises(MeetingError, match="scope marker mismatch"):
        with open_fixture(setup, other):
            pytest.fail("foreign ledger admitted")


def test_closed_host_connection_cannot_admit_next_action(setup):
    policy = config()
    with open_fixture(setup, policy, create=True) as service:
        convene(service, policy)
        setup[0].close()
        with pytest.raises(MeetingError, match="authentication required"):
            convene(service, policy, request="no")
    left, right = socket.socketpair()
    with left, right, open_fixture((left, *setup[1:]), policy) as service:
        # This is a new request, not a receipt recovered from the closed context.
        assert convene(service, policy, request="no").version == 1
