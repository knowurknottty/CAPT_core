"""Executable specification only: abstract anchor transitions, no runtime imports."""

from collections import deque
from dataclasses import dataclass, replace
import hashlib
import json

import pytest


@dataclass(frozen=True)
class Intent:
    instance: str = "fixture-instance"
    schema: str = "profile-one"
    policy: int = 4
    writer: int = 1
    command: str = "fixture-command"
    fingerprint: str = "canonical-command-digest"
    event_id: str = "reserved-fixture-event"
    occurrence: str = "fixed-timestamp"
    stream: str = "fixture-stream"
    version: int = 2
    sequence: int = 2
    payload: str = "fixed-payload"

    def head(self, prior):
        fields = ["logical-successor-v1", prior, self.instance, self.schema,
                  self.policy, self.writer, self.command, self.fingerprint,
                  self.event_id, self.occurrence, self.stream, self.version,
                  self.sequence, self.payload]
        material = json.dumps(fields, separators=(",", ":")).encode()
        return hashlib.sha256(material).hexdigest()


INTENT = Intent()
PRIOR = "fixture-existing-certified-head"
EXPECTED = INTENT.head(PRIOR)
OTHER = replace(INTENT, event_id="different-valid-identity").head(PRIOR)


@dataclass(frozen=True)
class State:
    # Truth about capabilities/durability is injected by the modeled event.
    anchor: str = "none"                 # none, pending, certified, aborted
    local: str = PRIOR                   # prior, expected, conflicting, missing
    prepare_seen: bool = False
    cert_seen: bool = False
    available: bool = True               # fresh independently verified anchor
    in_flight: bool = False              # a timed-out request may still arrive
    writer: int = 1
    old_writer_fenced: bool = False
    recovery: bool = False
    restore_verified: bool = False
    storage_agrees: bool = True          # signed active enrollment matches
    proved_no_commit: bool = False       # assumed durable recovery evidence
    local_apply_count: int = 0
    cert_count: int = 0


def normal_view(s):
    """Current evidence, not historical receipt lookup or recovery access."""
    if not s.available or not s.storage_agrees:
        return None
    if s.local == PRIOR and s.anchor in {"none", "pending", "aborted"}:
        return PRIOR
    if s.local == EXPECTED and s.anchor == "certified" and s.cert_seen:
        return EXPECTED
    return None


def acknowledgement_allowed(s):
    return normal_view(s) == EXPECTED


def step(s, event):
    """Return same state on deny; one frozen command, two writer generations."""
    if event == "anchor_outage":
        return replace(s, available=False, prepare_seen=False, cert_seen=False)
    if event == "anchor_return":
        return replace(s, available=True)
    if event == "restore_registry_conflict":
        return replace(s, storage_agrees=False, restore_verified=False)
    if event == "power_loss":
        return replace(s, prepare_seen=False, cert_seen=False, recovery=True)
    if event == "prepare_transport_pending":
        if (s.anchor == "none" and not s.in_flight and s.local == PRIOR
                and s.available and s.storage_agrees and not s.recovery and s.writer == 1):
            return replace(s, in_flight=True)
    if event == "deliver_pending":
        if s.anchor == "none" and s.in_flight and s.available:
            if s.writer != INTENT.writer or not s.storage_agrees:
                return replace(s, in_flight=False)
            return replace(s, anchor="pending", in_flight=False)
    if event == "lookup_exact_intent":
        if s.available and s.anchor == "pending":
            return replace(s, prepare_seen=True)
    if event in {"prepare_delivered", "prepare_reply_lost"}:
        if (s.anchor == "none" and not s.in_flight and s.local == PRIOR
                and s.available and s.storage_agrees and not s.recovery and s.writer == 1):
            return replace(s, anchor="pending", prepare_seen=event == "prepare_delivered")
    if event == "expiry_only":
        # Clock expiry stops further issuance, not an OS/process revocation.
        return replace(s, recovery=True, prepare_seen=False)
    if event == "fence_old_writer":
        return replace(s, writer=2, old_writer_fenced=True, recovery=True, prepare_seen=False)
    if event in {"local_commit", "stale_writer_commit"}:
        if event == "stale_writer_commit" and not s.old_writer_fenced:
            return s
        caller = s.writer if event == "local_commit" else 1
        if (caller == s.writer == INTENT.writer and not s.old_writer_fenced and not s.recovery
                and s.anchor == "pending" and s.prepare_seen and s.available
                and s.storage_agrees and s.local == PRIOR and s.local_apply_count == 0):
            return replace(s, local=EXPECTED, local_apply_count=1)
    if event == "recover_no_commit_evidence":
        if (s.anchor == "pending" and s.recovery and s.old_writer_fenced
                and s.local == PRIOR and s.local_apply_count == 0):
            return replace(s, proved_no_commit=True)
    if event == "abort_exact":
        if (s.available and s.storage_agrees and s.anchor == "pending"
                and s.proved_no_commit and s.local == PRIOR):
            return replace(s, anchor="aborted", prepare_seen=False)
    if event in {"certify", "certify_reply_lost"}:
        if (s.anchor == "pending" and s.local == EXPECTED and s.available
                and s.storage_agrees and s.cert_count == 0
                and ((not s.recovery and s.prepare_seen) or s.old_writer_fenced)):
            return replace(s, anchor="certified", cert_count=1, prepare_seen=False,
                           cert_seen=event == "certify")
    if event == "lookup_exact_cert":
        if s.anchor == "certified" and s.local == EXPECTED and s.available and s.storage_agrees:
            return replace(s, cert_seen=True)
    if event == "inject_conflicting_successor":
        if s.anchor == "pending":
            return replace(s, local=OTHER, recovery=True, prepare_seen=False, cert_seen=False)
    if event == "inject_rollback":
        if s.anchor == "certified":
            return replace(s, local=PRIOR, recovery=True, cert_seen=False, restore_verified=False)
    if event in {"verify_equal_head_restore", "verify_stale_head_restore",
                 "verify_foreign_identity_restore", "verify_old_enrollment_restore"}:
        # A verified staged candidate needs both old cryptographic identity
        # and current enrollment, which have different meanings.
        candidate = (
            "foreign-instance" if event == "verify_foreign_identity_restore" else INTENT.instance,
            PRIOR if event == "verify_stale_head_restore" else EXPECTED,
            1 if event == "verify_old_enrollment_restore" else 2,
        )
        if (s.anchor == "certified" and s.available and s.old_writer_fenced
                and s.storage_agrees and candidate == (INTENT.instance, EXPECTED, s.writer)):
            return replace(s, restore_verified=True)
    if event == "activate_staged_restore":
        if (s.restore_verified and s.anchor == "certified" and s.available
                and s.storage_agrees and s.old_writer_fenced):
            return replace(s, local=EXPECTED, cert_seen=False)
    return s


def run(*events):
    s = State()
    for event in events:
        s = step(s, event)
    return s


@pytest.mark.parametrize("event", ["local_commit", "recover_no_commit_evidence", "abort_exact",
                                   "certify", "activate_staged_restore"])
def test_no_mutation_before_prepared_intent(event):
    assert step(State(), event) == State()


def test_prepare_ack_loss_and_late_delivery():
    lost = run("prepare_reply_lost")
    assert lost.anchor == "pending"
    assert step(lost, "local_commit") == step(lost, "prepare_delivered") == lost
    uncertain = run("prepare_transport_pending", "lookup_exact_intent")
    assert uncertain.anchor == "none" and uncertain.in_flight
    assert step(uncertain, "prepare_delivered") == uncertain
    delivered = run("prepare_transport_pending", "deliver_pending", "lookup_exact_intent",
                    "local_commit")
    assert delivered.local_apply_count == 1
    stale_delivery = run("prepare_transport_pending", "fence_old_writer", "deliver_pending")
    assert stale_delivery.anchor == "none" and not stale_delivery.in_flight


def test_no_public_view_or_success_while_unfinalized():
    local = run("prepare_delivered", "local_commit")
    assert local.local == EXPECTED and local.anchor == "pending"
    assert normal_view(local) is None
    assert not acknowledgement_allowed(local)
    cert = step(local, "certify")
    assert normal_view(cert) == EXPECTED and acknowledgement_allowed(cert)


def test_certification_response_lost_does_not_redispatch():
    s = run("prepare_delivered", "local_commit", "certify_reply_lost", "power_loss")
    assert s.anchor == "certified" and not acknowledgement_allowed(s)
    for event in ("abort_exact", "certify", "prepare_delivered", "local_commit"):
        assert step(s, event) == s
    recovered = step(s, "lookup_exact_cert")
    assert acknowledgement_allowed(recovered)
    assert recovered.cert_count == recovered.local_apply_count == 1


@pytest.mark.parametrize("field, changed", [
    ("instance", "foreign"), ("schema", "other-profile"), ("policy", 3),
    ("writer", 2), ("command", "other-command"), ("fingerprint", "other-digest"),
    ("event_id", "other-event"), ("occurrence", "different-time"),
    ("stream", "other-stream"), ("version", 3), ("sequence", 3),
    ("payload", "same-visible-result-different-event"),
])
def test_logical_successor_commits_to_each_input(field, changed):
    assert replace(INTENT, **{field: changed}).head(PRIOR) != EXPECTED
    assert INTENT.head("different-parent") != EXPECTED
    foreign = run("prepare_delivered", "inject_conflicting_successor", "fence_old_writer")
    assert foreign.local == OTHER
    assert step(foreign, "certify") == foreign and not acknowledgement_allowed(foreign)


def test_freshness_and_expiry_fail_closed():
    s = run("prepare_delivered", "local_commit", "expiry_only")
    assert step(s, "certify") == s   # clock expiry alone is not physical fencing
    assert step(s, "local_commit") == s
    recovered = step(step(s, "fence_old_writer"), "certify")
    assert acknowledgement_allowed(recovered)
    unavailable = step(recovered, "anchor_outage")
    assert normal_view(unavailable) is None and not acknowledgement_allowed(unavailable)
    assert not acknowledgement_allowed(step(unavailable, "anchor_return"))


def test_abort_requires_positive_fence_and_no_effect_proof():
    crash = run("prepare_delivered", "power_loss")
    assert step(crash, "abort_exact") == crash
    assert step(crash, "recover_no_commit_evidence") == crash
    s = step(step(crash, "fence_old_writer"), "recover_no_commit_evidence")
    assert step(s, "abort_exact").anchor == "aborted"
    actual_commit_lost = run("prepare_delivered", "local_commit", "power_loss", "fence_old_writer")
    assert step(actual_commit_lost, "recover_no_commit_evidence") == actual_commit_lost


def test_rollback_and_restore_require_original_identity_and_fresh_fencing():
    rollback = run("prepare_delivered", "local_commit", "certify", "inject_rollback")
    assert not acknowledgement_allowed(rollback) and normal_view(rollback) is None
    assert step(rollback, "lookup_exact_cert") == rollback
    assert step(rollback, "verify_equal_head_restore") == rollback
    fenced = step(rollback, "fence_old_writer")
    assert step(fenced, "local_commit") == fenced
    assert step(fenced, "stale_writer_commit") == fenced
    assert step(fenced, "activate_staged_restore") == fenced
    for event in ("verify_stale_head_restore", "verify_foreign_identity_restore",
                  "verify_old_enrollment_restore"):
        assert step(fenced, event) == fenced
    verified = step(fenced, "verify_equal_head_restore")
    conflict = step(verified, "restore_registry_conflict")
    assert step(conflict, "activate_staged_restore") == conflict
    restored = step(verified, "activate_staged_restore")
    assert restored.local == EXPECTED and not acknowledgement_allowed(restored)
    assert acknowledgement_allowed(step(restored, "lookup_exact_cert"))


EVENTS = (
    "anchor_outage", "anchor_return", "restore_registry_conflict", "power_loss",
    "prepare_transport_pending", "deliver_pending", "lookup_exact_intent",
    "prepare_delivered", "prepare_reply_lost", "expiry_only", "fence_old_writer",
    "local_commit", "stale_writer_commit", "recover_no_commit_evidence",
    "abort_exact", "certify", "certify_reply_lost", "lookup_exact_cert",
    "inject_conflicting_successor", "inject_rollback", "verify_equal_head_restore",
    "verify_stale_head_restore", "verify_foreign_identity_restore",
    "verify_old_enrollment_restore", "activate_staged_restore",
)


def test_exhaustive_reachable_graph():
    start = State()
    queue, seen = deque([start]), {start}
    checked = 0
    while queue:
        s = queue.popleft()
        assert 0 <= s.cert_count <= s.local_apply_count <= 1
        if s.anchor == "aborted":
            assert s.local_apply_count == s.cert_count == 0
        if normal_view(s) == EXPECTED or acknowledgement_allowed(s):
            assert s.anchor == "certified" and s.local == EXPECTED
            assert s.available and s.cert_seen and s.storage_agrees
        assert normal_view(s) != OTHER
        if s.anchor != "certified" and s.local == EXPECTED:
            assert normal_view(s) is None
        for event in EVENTS:
            t = step(s, event)
            checked += 1
            if t.local_apply_count > s.local_apply_count:
                assert s.anchor == "pending" and s.prepare_seen and s.available
                assert not s.recovery and not s.old_writer_fenced and s.storage_agrees
            if t.cert_count > s.cert_count:
                assert s.local == EXPECTED and s.anchor == "pending" and s.available
            if t not in seen:
                queue.append(t)
                seen.add(t)
    print(f"{len(seen)} reachable states; {checked} modeled transitions checked")
    assert len(seen) > 100 and checked == len(seen) * len(EVENTS)
