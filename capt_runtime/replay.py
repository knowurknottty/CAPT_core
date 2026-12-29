"""Deterministic state reconstruction from the event ledger (ADR-0108).

Two paths, guaranteed to agree:
  * full replay      — fold every event from the origin
  * checkpoint replay — trust a verified checkpoint, fold only the tail

Reducers are pure and idempotent at the (stream, version) level, so applying
a duplicate event is a no-op rather than a double-count.
"""

from __future__ import annotations

from typing import Any, Dict

from .aggregates import (
    ArtifactPromotionAggregate,
    BotAggregate,
    CapabilityAggregate,
    ClaimAggregate,
    CloudflareResourceBindingAggregate,
    CognitiveCandidateAggregate,
    CohortAggregate,
    CouncilAggregate,
    DelegateAssignmentAggregate,
    DriverRunAggregate,
    HumanApprovalAggregate,
    LabBoardAggregate,
    MissionAggregate,
    PromptProposalAggregate,
    ReplayForkAggregate,
    SkillCandidateAggregate,
    TaskAggregate,
    ToolExecutionAggregate,
)
from .checkpoint import verify_checkpoint
from .driver_run import DriverRunAggregate as _DispatchBoundaryAggregate
from .contracts import digest
from .errors import IntegrityViolation
from .store import GENESIS_CHAIN, MEETING_EVENT_TYPES, EventStore, chain_next


class ReplayState(object):
    """Rebuilt runtime state plus the versions it was rebuilt to."""

    __slots__ = ("aggregates", "versions", "applied", "skipped")

    def __init__(self) -> None:
        self.aggregates: Dict[str, Dict[str, Any]] = {}
        self.versions: Dict[str, int] = {}
        self.applied = 0
        self.skipped = 0

    def digest(self) -> str:
        """Content digest of the whole rebuilt state, for equivalence tests."""
        return digest(
            {
                "aggregates": self.aggregates,
                "versions": self.versions,
            }
        )

    def summary(self) -> Dict[str, Any]:
        return {
            "streams": len(self.aggregates),
            "applied": self.applied,
            "skipped": self.skipped,
            "digest": self.digest(),
        }


def _apply(state: ReplayState, envelope: Dict[str, Any]) -> None:
    """Fold one event. Duplicate or stale events are skipped, not applied."""
    stream_id = envelope["streamId"]
    version = envelope["streamVersion"]
    current_version = state.versions.get(stream_id, 0)

    if version <= current_version:
        # Already folded: duplicate delivery or replayed segment overlap.
        state.skipped += 1
        return
    if version != current_version + 1:
        raise IntegrityViolation(
            "gap in stream %s: have version %d, next event is %d"
            % (stream_id, current_version, version)
        )

    payload = envelope["payload"]
    event_type = payload["eventType"]
    # Historical replay projections may carry only the payload discriminant.
    # Inspect an optional envelope discriminant without making it mandatory.
    envelope_type = envelope.get("eventType")
    if (
        stream_id.startswith("meeting-")
        or (isinstance(event_type, str) and event_type in MEETING_EVENT_TYPES)
        or (isinstance(envelope_type, str) and envelope_type in MEETING_EVENT_TYPES)
    ):
        raise IntegrityViolation("private meeting events require meeting-only replay")
    if stream_id.startswith("manifest_phase-") != event_type.startswith("ManifestPhase"):
        raise IntegrityViolation("manifest phase event/stream mismatch")
    current = state.aggregates.get(stream_id)

    _CREATION_EVENTS = (
        "MissionCreated",
        "TaskCreated",
        "CapabilityGranted",
        "DriverRunCreated",
        "ClaimCreated",
        "HumanApprovalRequested",
        "PromptProposalCreated",
        "ArtifactPromotionPrepared",
        "BotRegistered",
        "CognitiveCandidateProposed",
        "DelegateAssigned",
        "SkillCandidateCreated",
        "LabBoardItemCreated",
        "CohortCreated",
        "CouncilAdmitted",
        "ReplayForkCreated",
        "CloudflareResourceBindingCreated",
        "ToolExecutionPrepared",
        "OfflineProbeAccountOpened",
        "ManifestPhaseAttached",
    )
    if event_type not in _CREATION_EVENTS and current is None:
        # A mutation event on a stream with no prior state means the ledger is
        # truncated or reordered. Fail loudly rather than fabricate state.
        raise IntegrityViolation(
            "event %s (%s) mutates stream %s which has no prior state"
            % (envelope["eventId"], event_type, stream_id)
        )

    def existing() -> Dict[str, Any]:
        assert current is not None  # guaranteed by the guard above
        return current

    if event_type.startswith("ManifestPhase"):
        from .manifest_phase_runtime import validate_context, reduce_event
        validate_context(current,envelope,state.aggregates.get,
                         [v for k,v in state.aggregates.items() if k.startswith("manifest_phase-")])
        nxt=reduce_event(current,payload)
    elif event_type.startswith("OfflineProbe"):
        from .manifest_probe_runtime import STREAM, reduce_event, validate_context
        if stream_id != STREAM:
            raise IntegrityViolation("offline probe stream mismatch")
        from .manifest_phase_runtime import deny_r0_overlap
        deny_r0_overlap(payload,[v for k,v in state.aggregates.items() if k.startswith("manifest_phase-")])
        validate_context(current, envelope, state.aggregates.get, state.versions.get)
        nxt = reduce_event(current, payload)
    elif event_type == "MissionCreated":
        nxt = MissionAggregate.create(payload["missionSpec"])
    elif event_type == "PolicyEvaluated":
        nxt = MissionAggregate.record_policy_decision(
            existing(), payload["policyDecision"]["policyDecisionId"]
        )
        if nxt["state"] == "draft" and payload["policyDecision"]["effect"] in (
            "allow",
            "allow_with_conditions",
        ):
            nxt = MissionAggregate.transition(nxt, "authorized")
    elif event_type == "MissionStateChanged":
        nxt = MissionAggregate.transition(existing(), payload["toState"])
    elif event_type == "TaskCreated":
        nxt = TaskAggregate.create(payload["task"])
    elif event_type == "ToolExecutionPrepared":
        nxt = ToolExecutionAggregate.create(payload["execution"])
    elif event_type in (
        "ToolExecutionAdmitted", "ToolExecutionDispatching",
        "ToolExecutionEffectObserved", "ToolExecutionSettling", "ToolExecutionTerminated",
    ):
        snapshot = payload["execution"]
        expected_states = {
            "ToolExecutionAdmitted": {"admitted"},
            "ToolExecutionDispatching": {"dispatching"},
            "ToolExecutionEffectObserved": {"effect_observed"},
            "ToolExecutionSettling": {"settling"},
            "ToolExecutionTerminated": {"completed", "failed", "cancelled", "indeterminate"},
        }
        if snapshot["state"] not in expected_states[event_type]:
            raise IntegrityViolation("ToolExecution replay event type does not match state")
        nxt = ToolExecutionAggregate.replay_transition(existing(), snapshot)
    elif event_type == "TaskTransitioned":
        nxt = TaskAggregate.transition(existing(), payload["toState"])
    elif event_type == "TaskResultSubmitted":
        nxt = TaskAggregate.record_result(existing(), payload["resultRef"])
        nxt = TaskAggregate.transition(nxt, payload["toState"])
    elif event_type == "CapabilityGranted":
        nxt = CapabilityAggregate.grant(payload["grant"])
    elif event_type == "CapabilityLeaseActivated":
        nxt = CapabilityAggregate.activate_lease(existing(), payload["lease"])
    elif event_type == "CapabilityUseReserved":
        nxt = CapabilityAggregate.reserve(
            existing(), payload["reservation"], payload["reservation"]["reservedAt"]
        )
    elif event_type == "CapabilityUseFinalized":
        nxt = CapabilityAggregate.finalize(existing(), payload["consumption"])
    elif event_type == "CapabilityReservationReconciled":
        nxt = CapabilityAggregate.reconcile(existing(), payload["reconciliation"])
    elif event_type in ("CapabilityGrantRevoked", "CapabilityLeaseRevoked"):
        nxt = CapabilityAggregate.revoke(existing(), payload["revocation"])
    elif event_type == "DriverRunCreated":
        nxt = DriverRunAggregate.create(payload["driverRun"])
    elif event_type == "DriverRunStateChanged":
        nxt = DriverRunAggregate.transition(existing(), payload["toState"])
    elif event_type == "DriverRunDispatchBoundaryRecorded":
        previous = existing()
        if payload["driverRunId"] != previous["driverRunId"]:
            raise IntegrityViolation("DriverRun dispatch event identity mismatch")
        if payload["previousDispatchBoundary"] != previous.get("dispatchBoundary", "unknown"):
            raise IntegrityViolation("DriverRun dispatch predecessor mismatch")
        nxt = _DispatchBoundaryAggregate.record_dispatch_boundary(
            previous, payload["dispatchBoundary"], payload["recordedAt"]
        )
    elif event_type == "ClaimCreated":
        nxt = ClaimAggregate.propose(payload["claim"])
    elif event_type == "EvidenceRecorded":
        nxt = ClaimAggregate.attach_evidence(
            existing(), payload["evidence"]["evidenceId"]
        )
    elif event_type == "ClaimVerified":
        nxt = ClaimAggregate.record_verification(existing(), payload["verification"])
    elif event_type == "ClaimGuardDecided":
        nxt = ClaimAggregate.decide(existing(), payload["decision"])
    elif event_type == "HumanApprovalRequested":
        nxt = HumanApprovalAggregate.create(payload["request"])
    elif event_type == "HumanApprovalDecided":
        decision = payload["decision"]
        nxt = HumanApprovalAggregate.decide(
            existing(), decision, decision.get("decidedAt") or envelope.get("occurredAt", "")
        )
    elif event_type == "HumanApprovalRevoked":
        nxt = HumanApprovalAggregate.revoke(existing(), payload["revocation"])
    elif event_type in ("HumanApprovalConsumed", "HumanApprovalConsumedForCapability"):
        consumption = payload["consumption"]
        nxt = HumanApprovalAggregate.consume(
            existing(), consumption["useId"], consumption["consumedAt"]
        )
    elif event_type == "CloudflareResourceAdoptionApprovalConsumed":
        consumption = payload["consumption"]
        nxt = HumanApprovalAggregate.consume(
            existing(), consumption["useId"], consumption["consumedAt"]
        )
    elif event_type == "CloudflareResourceBindingCreated":
        nxt = CloudflareResourceBindingAggregate.create(payload["binding"])
    elif event_type == "ArtifactPromotionPrepared":
        nxt = ArtifactPromotionAggregate.prepare(payload["promotion"])
    elif event_type == "ArtifactPromotionAuthorized":
        nxt = ArtifactPromotionAggregate.authorize(
            existing(), payload["authorizedBy"], payload["authorizedAt"]
        )
    elif event_type == "ArtifactPromotionAdopted":
        nxt = ArtifactPromotionAggregate.adopt(
            existing(), payload["receipt"], payload["adoptedAt"]
        )
    elif event_type == "ArtifactPromotionDiscarded":
        nxt = ArtifactPromotionAggregate.discard(
            existing(), payload["reason"], payload["discardedAt"]
        )
    elif event_type == "BotRegistered":
        nxt = BotAggregate.create(payload["bot"])
    elif event_type == "CognitiveCandidateProposed":
        nxt = CognitiveCandidateAggregate.create(payload["candidate"])
    elif event_type == "DelegateAssigned":
        nxt = DelegateAssignmentAggregate.create(payload["assignment"])
    elif event_type == "DelegateAssignmentTransitioned":
        nxt = DelegateAssignmentAggregate.transition(
            existing(), payload["toState"], payload["actor"], payload.get("reason"),
            payload["transitionedAt"],
        )
    elif event_type == "CognitiveCandidateDecided":
        nxt = CognitiveCandidateAggregate.decide(
            existing(), payload["decision"], payload["decidedBy"],
            payload["decidedAt"], payload.get("reason"),
        )
    elif event_type == "SkillCandidateCreated":
        nxt = SkillCandidateAggregate.create(payload["candidate"])
    elif event_type == "SkillCandidateTransitioned":
        nxt = SkillCandidateAggregate.transition(
            existing(), payload["toState"], payload["actor"], payload.get("reason")
        )
    elif event_type == "LabBoardItemCreated":
        nxt = LabBoardAggregate.create(payload["item"])
    elif event_type == "LabBoardItemTransitioned":
        nxt = LabBoardAggregate.transition(
            existing(), payload["toState"], payload["actor"], payload.get("reason"),
            envelope["occurredAt"],
        )
    elif event_type == "CohortCreated":
        nxt = CohortAggregate.replay_create(payload["snapshot"])
    elif event_type == "CouncilAdmitted":
        nxt = CouncilAggregate.replay_create(payload["plan"])
    elif event_type == "CouncilAnalysisRecorded":
        nxt = CouncilAggregate.replay_record_analysis(existing(), payload["analysis"])
    elif event_type == "CohortSnapshotPersisted":
        nxt = CohortAggregate.replay_replace(existing(), payload["snapshot"])
    elif event_type == "CohortSteered":
        steer = payload["steer"]
        nxt = CohortAggregate.steer(
            existing(),
            steer["directive"],
            steer.get("reason", "operator steering"),
            steer["steeredBy"],
            steer["steeredAt"],
        )
    elif event_type == "ReplayForkCreated":
        nxt = ReplayForkAggregate.create(payload["fork"])
    elif event_type == "PromptProposalCreated":
        nxt = PromptProposalAggregate.replay_create(payload["proposal"])
    elif event_type == "PromptProposalRevised":
        nxt = PromptProposalAggregate.revise(existing(), payload["revision"])
    elif event_type == "PromptProposalCancelled":
        cancellation = payload["cancellation"]
        if cancellation["proposalId"] != existing()["proposalId"]:
            raise IntegrityViolation("prompt proposal cancellation identity mismatch")
        nxt = PromptProposalAggregate.cancel(existing(), cancellation["reason"])
    elif event_type in ("CheckpointCreated", "MissionResumed"):
        # Bookkeeping events: they advance the stream version but carry no
        # aggregate state change.
        nxt = existing()
    else:
        raise IntegrityViolation("no reducer for event type %r" % event_type)

    state.aggregates[stream_id] = nxt
    state.versions[stream_id] = version
    state.applied += 1


def ledger_identity_to_sequence(store: EventStore, target_sequence: int) -> Dict[str, Any]:
    """Return immutable append-only ledger-prefix identity through a sequence."""
    store.verify_chain()
    head = store.head_sequence()
    if target_sequence < 0:
        raise ValueError("target_sequence must be >= 0")
    if target_sequence > head:
        raise ValueError(
            "target_sequence %d exceeds ledger head %d" % (target_sequence, head)
        )
    chain = GENESIS_CHAIN
    event_id = None
    for envelope in store.read_events(after_sequence=0):
        sequence = int(envelope["globalSequence"])
        if sequence > target_sequence:
            break
        chain = chain_next(chain, envelope["payloadDigest"], envelope["eventId"])
        event_id = envelope["eventId"]
    return {
        "globalSequence": int(target_sequence),
        "eventId": event_id,
        "chainDigest": chain,
    }


def replay_to_sequence(store: EventStore, target_sequence: int) -> ReplayState:
    """Reconstruct authoritative state exactly through ``target_sequence``."""
    store.verify_chain()
    head = store.head_sequence()
    if target_sequence < 0:
        raise ValueError("target_sequence must be >= 0")
    if target_sequence > head:
        raise ValueError(
            "target_sequence %d exceeds ledger head %d" % (target_sequence, head)
        )
    state = ReplayState()
    for envelope in store.read_events(after_sequence=0):
        if int(envelope["globalSequence"]) > target_sequence:
            break
        _apply(state, envelope)
    return state


def full_replay(store: EventStore) -> ReplayState:
    """Fold the entire verified ledger from origin."""
    return replay_to_sequence(store, store.head_sequence())


def checkpoint_replay(store: EventStore, manifest: Dict[str, Any]) -> ReplayState:
    """Verify exact checkpoint history, reconstruct its prefix, then fold tail.

    Never seeds a historical version with the present-day aggregate snapshot.
    """
    verify_checkpoint(manifest)
    position = int(manifest["ledgerPosition"]["globalSequence"])
    state = replay_to_sequence(store, position)

    prefix_identity = ledger_identity_to_sequence(store, position)
    if prefix_identity["chainDigest"] != manifest["ledgerDigest"]:
        raise IntegrityViolation(
            "checkpoint ledger digest mismatch at globalSequence %d" % position
        )
    if prefix_identity["eventId"] != manifest["ledgerPosition"].get("eventId"):
        raise IntegrityViolation(
            "checkpoint ledgerPosition.eventId mismatch at globalSequence %d" % position
        )

    # Required canonical fields plus optional extension arrays. The ledger
    # prefix digest binds every event even when an older compatible manifest
    # predates a newer optional version-array field.
    fields = (
        "missionVersions",
        "taskVersions",
        "capabilityVersions",
        "driverRunVersions",
        "claimVersions",
        "humanApprovalVersions",
        "promptProposalVersions",
        "artifactPromotionVersions",
        "cohortVersions",
        "councilVersions",
        "replayForkVersions",
        "toolExecutionVersions",
        "botVersions",
        "cognitiveCandidateVersions",
        "delegateAssignmentVersions",
        "skillCandidateVersions",
        "labBoardVersions",
        "sandboxLeaseVersions",
        "cloudflareResourceBindingVersions",
        "offlineProbeVersions",
    )
    for field in fields:
        for entry in manifest.get(field, []):
            actual = state.versions.get(entry["streamId"])
            if actual != entry["version"]:
                raise IntegrityViolation(
                    "checkpoint stream %s version mismatch: manifest %s, replay %s"
                    % (entry["streamId"], entry["version"], actual)
                )

    for envelope in store.read_events(after_sequence=position):
        _apply(state, envelope)
    return state

def replay_equivalent(left: ReplayState, right: ReplayState) -> bool:
    """Deterministic state equality by content digest."""
    return left.digest() == right.digest()