# DO NOT EDIT. This file is GENERATED from contracts/schema/.
#
# generator:      contracts/tools/generate.py
# regenerate:     python3 contracts/tools/generate.py
# drift check:    python3 contracts/tools/check_drift.py
# schema version: 1.0.0
# source digest:  sha256:d7820b91ff69ec9b75e0bdba29976d57365cc929ba777238112208a4b8ec7bbf
#
# The JSON Schema source is normative (ADR-0101). Edits made here are
# erased on the next generation and will fail the CI drift check.

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional, Union

try:  # Python 3.8+
    from typing import Literal
except ImportError:  # pragma: no cover
    from typing_extensions import Literal  # type: ignore

CONTRACT_SCHEMA_VERSION = "1.0.0"
RUNTIME_VERSION = "0.1.0"


@dataclass(frozen=True)
class BotCognitionPolicy(object):
    """BotCognitionPolicy"""

    promotionMode: PromotionMode


@dataclass(frozen=True)
class BotCollaborationPolicy(object):
    """BotCollaborationPolicy"""

    maxSpawnDepth: int
    mayDelegate: bool


@dataclass(frozen=True)
class BotLocalityPolicy(object):
    """BotLocalityPolicy"""

    defaultRuntime: str
    privateData: str


@dataclass(frozen=True)
class BotManifest(object):
    """Persistent Bot identity and policy composition. Live credentials and capability leases are intentionally absent."""

    botId: Identifier
    cognitionPolicy: BotCognitionPolicy
    collaboration: BotCollaborationPolicy
    createdAt: Timestamp
    createdBy: ActorRef
    displayName: str
    localityPolicy: BotLocalityPolicy
    modelStrategy: BotModelStrategy
    role: str
    roleKind: BotRoleKind
    schemaVersion: SchemaVersion
    authorityTemplateRef: Optional[Identifier] = None
    missionId: Optional[Identifier] = None


@dataclass(frozen=True)
class BotModelStrategy(object):
    """BotModelStrategy"""

    fallbacks: List[str]
    primary: Optional[str]


class BotRoleKind(str, Enum):
    """BotRoleKind"""

    CREW = "crew"
    DELEGATE = "delegate"


@dataclass(frozen=True)
class CognitiveCandidate(object):
    """CognitiveCandidate"""

    botId: Identifier
    candidateId: Identifier
    confidence: float
    content: str
    kind: CognitiveKind
    promotionMode: PromotionMode
    proposedAt: Timestamp
    proposedBy: ActorRef
    provenance: str
    schemaVersion: SchemaVersion
    sensitivity: str
    sourceRefs: List[str]
    state: CognitiveCandidateState
    decidedAt: Optional[Timestamp] = None
    decidedBy: Optional[ActorRef] = None
    decisionReason: Optional[str] = None


class CognitiveCandidateState(str, Enum):
    """CognitiveCandidateState"""

    PROPOSED = "proposed"
    PROMOTED = "promoted"
    REJECTED = "rejected"
    REVOKED = "revoked"


class CognitiveKind(str, Enum):
    """CognitiveKind"""

    OBSERVATION = "observation"
    USER_FACT = "user_fact"
    DERIVED_FACT = "derived_fact"
    PREFERENCE = "preference"
    DECISION = "decision"
    HYPOTHESIS = "hypothesis"
    BELIEF = "belief"
    CONTRADICTION = "contradiction"
    OPEN_QUESTION = "open_question"
    PROCEDURE = "procedure"
    SKILL = "skill"
    RELATIONSHIP = "relationship"


@dataclass(frozen=True)
class DelegateAssignment(object):
    """Durable coordination binding for a transient delegate. Grants no capability authority."""

    assignmentId: Identifier
    createdAt: Timestamp
    createdBy: ActorRef
    delegateBotId: Identifier
    depth: int
    expiresAt: Timestamp
    lastTransitionAt: Timestamp
    missionId: Identifier
    parentBotId: Identifier
    schemaVersion: SchemaVersion
    state: DelegateAssignmentState
    taskId: Optional[Identifier] = None
    transitionReason: Optional[str] = None


class DelegateAssignmentState(str, Enum):
    """DelegateAssignmentState"""

    ACTIVE = "active"
    COMPLETED = "completed"
    REVOKED = "revoked"
    EXPIRED = "expired"


@dataclass(frozen=True)
class LabBoardItem(object):
    """LabBoardItem"""

    createdAt: Timestamp
    createdBy: ActorRef
    evidenceRefs: List[str]
    itemId: Identifier
    schemaVersion: SchemaVersion
    state: LabBoardState
    title: str
    updatedAt: Timestamp
    blockerReason: Optional[str] = None
    humanRequest: Optional[str] = None
    missionId: Optional[Identifier] = None
    ownerRef: Optional[str] = None


class LabBoardState(str, Enum):
    """LabBoardState"""

    INBOX = "inbox"
    READY = "ready"
    ACTIVE = "active"
    VERIFYING = "verifying"
    WAITING_AGENT = "waiting_agent"
    WAITING_HUMAN = "waiting_human"
    HUMAN_TASK = "human_task"
    BLOCKED_HUMAN = "blocked_human"
    DONE = "done"


class PromotionMode(str, Enum):
    """PromotionMode"""

    LOCKED = "locked"
    GOVERNED = "governed"
    AUTONOMOUS = "autonomous"


@dataclass(frozen=True)
class SkillCandidate(object):
    """SkillCandidate"""

    botId: Identifier
    createdAt: Timestamp
    createdBy: ActorRef
    lifecycleState: SkillLifecycleState
    name: str
    provenanceRefs: List[str]
    requiredAuthority: List[str]
    revision: int
    schemaVersion: SchemaVersion
    skillId: Identifier
    sourceKind: str
    decisionReason: Optional[str] = None


class SkillLifecycleState(str, Enum):
    """SkillLifecycleState"""

    IDEA = "idea"
    DRAFT = "draft"
    REVIEW = "review"
    SANDBOX = "sandbox"
    TEST = "test"
    RED_TEAM = "red_team"
    SHADOW = "shadow"
    APPROVED = "approved"
    ACTIVE = "active"
    REJECTED = "rejected"
    REVOKED = "revoked"
    SUPERSEDED = "superseded"


@dataclass(frozen=True)
class Capability(object):
    """Definition of what an operation permits."""

    capabilityId: Identifier
    consequential: bool
    name: str
    operations: List[str]
    schemaVersion: SchemaVersion
    dependsOn: List[Identifier] = field(default_factory=list)


@dataclass(frozen=True)
class CapabilityConsumptionRecord(object):
    """CapabilityConsumptionRecord"""

    consumptionId: Identifier
    finalizedAt: Timestamp
    leaseId: Identifier
    outcome: ConsumptionOutcome
    reservationId: Identifier
    schemaVersion: SchemaVersion
    sideEffectIdentity: Optional[str] = None


@dataclass(frozen=True)
class CapabilityGrant(object):
    """Scoped, conditioned, versioned authorization. policyDecisionId and policyBundleDigest are REQUIRED: authority cannot exist without a recorded decision (ledger Finding I)."""

    capabilityId: Identifier
    conditions: List[GrantCondition]
    grantId: Identifier
    issuedAt: Timestamp
    issuedBy: ActorRef
    operations: List[str]
    policyBundleDigest: Digest
    policyDecisionId: Identifier
    schemaVersion: SchemaVersion
    scope: ResourceScope
    subject: ActorRef
    validFrom: Timestamp
    validUntil: Timestamp
    approvalRequestId: Optional[str] = None
    externalCommitments: List[ExternalCommitment] = field(default_factory=list)
    maxUses: Optional[int] = None


@dataclass(frozen=True)
class CapabilityLease(object):
    """Binds a grant to mission + task + execution context. A lease may only NARROW its parent grant (ADR-0107)."""

    activatedAt: Timestamp
    executionContextId: Identifier
    grantId: Identifier
    leaseId: Identifier
    missionId: Identifier
    operations: List[str]
    schemaVersion: SchemaVersion
    scope: ResourceScope
    taskId: Identifier
    validFrom: Timestamp
    validUntil: Timestamp
    maxUses: Optional[int] = None


@dataclass(frozen=True)
class CapabilityRequirement(object):
    """CapabilityRequirement"""

    capabilityId: Identifier
    operations: List[str]
    requirementId: Identifier
    scope: ResourceScope


@dataclass(frozen=True)
class CapabilityReservation(object):
    """One intended consequential use. Created BEFORE the effect; finalized after (ledger Finding E)."""

    idempotencyKey: Identifier
    leaseId: Identifier
    operation: str
    operationFingerprint: Digest
    reservationId: Identifier
    reservedAt: Timestamp
    schemaVersion: SchemaVersion
    state: ReservationState


@dataclass(frozen=True)
class CapabilityReservationReconciliation(object):
    """Human-only closure of an open or awaiting_reconciliation reservation. Terminal: the reservation can never be finalized or retried afterwards."""

    disposition: ReconciliationDisposition
    evidenceDigest: Digest
    priorState: str
    reason: str
    reconciledAt: Timestamp
    reconciledBy: ActorRef
    reconciliationId: Identifier
    reservationId: Identifier
    schemaVersion: SchemaVersion


@dataclass(frozen=True)
class CapabilityRevocation(object):
    """Revocation is terminal and irreversible. Re-authorization requires a new grant with a new PolicyDecision."""

    reason: str
    revocationId: Identifier
    revokedAt: Timestamp
    revokedBy: ActorRef
    schemaVersion: SchemaVersion
    targetId: Identifier
    targetKind: RevocationTargetKind


class CapabilityState(str, Enum):
    """CapabilityState"""

    GRANTED = "granted"
    LEASED = "leased"
    RESERVED = "reserved"
    CONSUMED = "consumed"
    REVOKED = "revoked"
    EXPIRED = "expired"


class ConsumptionOutcome(str, Enum):
    """'indeterminate' NEVER permits automatic retry (invariant 12, ADR-0108)."""

    SUCCEEDED = "succeeded"
    FAILED = "failed"
    INDETERMINATE = "indeterminate"


@dataclass(frozen=True)
class FilesystemScope(object):
    """FilesystemScope"""

    kind: Literal["filesystem"]
    recursive: bool
    rootPath: str


@dataclass(frozen=True)
class IsolatedWorktreeCondition(object):
    """IsolatedWorktreeCondition"""

    kind: Literal["isolated_worktree"]
    worktreeRoot: str


@dataclass(frozen=True)
class NoNetworkCondition(object):
    """NoNetworkCondition"""

    kind: Literal["no_network"]


@dataclass(frozen=True)
class RequiresApprovalCondition(object):
    """RequiresApprovalCondition"""

    approverRole: str
    kind: Literal["requires_approval"]


@dataclass(frozen=True)
class RequiresDryRunCondition(object):
    """RequiresDryRunCondition"""

    kind: Literal["requires_dry_run"]


# discriminated on 'kind'
GrantCondition = Union[RequiresApprovalCondition, RequiresDryRunCondition, IsolatedWorktreeCondition, NoNetworkCondition]


@dataclass(frozen=True)
class NetworkScope(object):
    """NetworkScope"""

    hosts: List[str]
    kind: Literal["network"]


@dataclass(frozen=True)
class NoneScope(object):
    """Explicit empty scope. Used for non-consequential capabilities. Distinct from a missing scope, which is invalid."""

    kind: Literal["none"]


class ReconciliationDisposition(str, Enum):
    """A human's recorded finding about an unresolved reservation. None of them permits a retry of the original operation (invariant 12, ADR-0108)."""

    NO_EXTERNAL_EFFECT = "no_external_effect"
    NOT_EXECUTED = "not_executed"
    EFFECT_ACCEPTED = "effect_accepted"


@dataclass(frozen=True)
class RepositoryScope(object):
    """RepositoryScope"""

    kind: Literal["repository"]
    refPattern: str
    repositoryId: Identifier


class ReservationState(str, Enum):
    """ReservationState"""

    OPEN = "open"
    FINALIZED = "finalized"
    AWAITING_RECONCILIATION = "awaiting_reconciliation"
    RECONCILED = "reconciled"


@dataclass(frozen=True)
class ToolScope(object):
    """ToolScope"""

    kind: Literal["tool"]
    toolIds: List[Identifier]


# discriminated on 'kind'
ResourceScope = Union[FilesystemScope, RepositoryScope, NetworkScope, ToolScope, NoneScope]


class RevocationTargetKind(str, Enum):
    """RevocationTargetKind"""

    GRANT = "grant"
    LEASE = "lease"


@dataclass(frozen=True)
class ArtifactHashEntry(object):
    """ArtifactHashEntry"""

    digest: Digest
    path: str


@dataclass(frozen=True)
class AwaitingReconciliationRecoveryState(object):
    """AwaitingReconciliationRecoveryState"""

    kind: Literal["awaiting_reconciliation"]
    openReservationIds: List[Identifier]


@dataclass(frozen=True)
class CheckpointManifest(object):
    """Self-verifying description of runtime state at a ledger position. integrityDigest is computed over the canonicalized manifest with integrityDigest itself removed (ADR-0109)."""

    activeLeaseIds: List[Identifier]
    activeReservationIds: List[Identifier]
    artifactHashes: List[ArtifactHashEntry]
    capabilityVersions: List[StreamVersionEntry]
    checkpointId: Identifier
    claimVersions: List[StreamVersionEntry]
    createdAt: Timestamp
    driverRunVersions: List[StreamVersionEntry]
    integrityDigest: Digest
    ledgerDigest: Digest
    ledgerPosition: LedgerPosition
    missionVersions: List[StreamVersionEntry]
    pendingOutboxEventIds: List[Identifier]
    policyBundleDigest: Digest
    recoveryState: RecoveryState
    runtimeVersion: str
    schemaVersion: SchemaVersion
    taskVersions: List[StreamVersionEntry]
    artifactPromotionVersions: List[StreamVersionEntry] = field(default_factory=list)
    botVersions: List[StreamVersionEntry] = field(default_factory=list)
    cloudflareResourceBindingVersions: List[StreamVersionEntry] = field(default_factory=list)
    cognitiveCandidateVersions: List[StreamVersionEntry] = field(default_factory=list)
    cohortVersions: List[StreamVersionEntry] = field(default_factory=list)
    councilVersions: List[StreamVersionEntry] = field(default_factory=list)
    delegateAssignmentVersions: List[StreamVersionEntry] = field(default_factory=list)
    humanApprovalVersions: List[StreamVersionEntry] = field(default_factory=list)
    labBoardVersions: List[StreamVersionEntry] = field(default_factory=list)
    offlineProbeVersions: List[StreamVersionEntry] = field(default_factory=list)
    promptProposalVersions: List[StreamVersionEntry] = field(default_factory=list)
    replayForkVersions: List[StreamVersionEntry] = field(default_factory=list)
    sandboxLeaseVersions: List[StreamVersionEntry] = field(default_factory=list)
    skillCandidateVersions: List[StreamVersionEntry] = field(default_factory=list)
    toolExecutionVersions: List[StreamVersionEntry] = field(default_factory=list)


@dataclass(frozen=True)
class CleanRecoveryState(object):
    """CleanRecoveryState"""

    kind: Literal["clean"]


@dataclass(frozen=True)
class DegradedRecoveryState(object):
    """DegradedRecoveryState"""

    kind: Literal["degraded"]
    reason: str


@dataclass(frozen=True)
class LedgerPosition(object):
    """LedgerPosition"""

    eventId: Optional[str]
    globalSequence: int


# discriminated on 'kind'
RecoveryState = Union[CleanRecoveryState, AwaitingReconciliationRecoveryState, DegradedRecoveryState]


@dataclass(frozen=True)
class StreamVersionEntry(object):
    """Explicit array of pairs rather than a free-form map, so the shape is closed and generator-friendly in both languages."""

    streamId: StreamId
    version: AggregateVersion


@dataclass(frozen=True)
class ClaimGuardDecision(object):
    """ClaimGuard controls emission/promotion. It cannot itself produce verification evidence; verificationId must reference an independently produced VerificationResult."""

    claimId: Identifier
    decidedAt: Timestamp
    decidedBy: ActorRef
    decisionId: Identifier
    rationale: str
    schemaVersion: SchemaVersion
    verdict: ClaimGuardVerdict
    qualification: Optional[str] = None
    verificationId: Optional[Identifier] = None


class ClaimGuardVerdict(str, Enum):
    """ClaimGuardVerdict"""

    ACCEPT = "accept"
    QUALIFY = "qualify"
    REJECT = "reject"
    ESCALATE = "escalate"


class ClaimKind(str, Enum):
    """completion is the strictest: it requires verified status plus required evidence (spec 12.2)."""

    COMPLETION = "completion"
    OBSERVATION = "observation"
    CAPABILITY_ASSERTION = "capability_assertion"
    VERIFICATION_SUMMARY = "verification_summary"


class ClaimPromotionState(str, Enum):
    """ClaimPromotionState"""

    PROPOSED = "proposed"
    VERIFIED = "verified"
    ACCEPTED = "accepted"
    QUALIFIED = "qualified"
    REJECTED = "rejected"
    ESCALATED = "escalated"
    SUPPRESSED = "suppressed"


@dataclass(frozen=True)
class ClaimRecord(object):
    """ClaimRecord"""

    claimId: Identifier
    evidenceIds: List[Identifier]
    kind: ClaimKind
    missionId: Identifier
    promotionState: ClaimPromotionState
    proposedAt: Timestamp
    proposedBy: ActorRef
    schemaVersion: SchemaVersion
    statement: str
    sourceProposalId: Optional[Identifier] = None
    taskId: Optional[Identifier] = None
    verificationId: Optional[Identifier] = None


class ActorKind(str, Enum):
    """ActorKind"""

    HUMAN = "human"
    GOVERNANCE_KERNEL = "governance_kernel"
    COGNITIVE_PLANE = "cognitive_plane"
    EXECUTION_PLANE = "execution_plane"
    VERIFICATION_PLANE = "verification_plane"
    CLAIM_AUTHORITY = "claim_authority"
    EXTERNAL_DRIVER = "external_driver"
    SYSTEM = "system"


@dataclass(frozen=True)
class ActorRef(object):
    """Who performed an action. 'kind' carries the authority domain and is checked by authority invariants."""

    actorId: Identifier
    kind: ActorKind
    displayName: Optional[str] = None


@dataclass(frozen=True)
class AgentIdentity(object):
    """An autonomous agent principal operating under delegated authority. Additive plane-convergence extension (ADR-DT-PLANE-CONV)."""

    agentId: Identifier
    delegatedBy: Identifier
    principalId: Identifier
    schemaVersion: SchemaVersion
    displayName: Optional[str] = None


AggregateVersion = int


@dataclass(frozen=True)
class ArtifactCandidate(object):
    """An untrusted object produced by a driver, awaiting validation. Additive plane-convergence extension (ADR-DT-PLANE-CONV)."""

    candidateId: Identifier
    contentDigest: Digest
    driverRunId: Identifier
    path: str
    schemaVersion: SchemaVersion


@dataclass(frozen=True)
class ArtifactManifest(object):
    """A manifest describing a set of artifacts and their digests. Additive plane-convergence extension (ADR-DT-PLANE-CONV)."""

    artifacts: List[ArtifactRecord]
    manifestId: Identifier
    schemaVersion: SchemaVersion


@dataclass(frozen=True)
class ArtifactPromotionDecision(object):
    """The governance/ClaimGuard decision on artifact promotion. Additive plane-convergence extension (ADR-DT-PLANE-CONV)."""

    decidedAt: Timestamp
    decidedBy: Identifier
    decision: str
    schemaVersion: SchemaVersion
    reason: Optional[str] = None
    verificationRef: Optional[str] = None


@dataclass(frozen=True)
class ArtifactRecord(object):
    """A promoted, authoritative artifact. Additive plane-convergence extension (ADR-DT-PLANE-CONV)."""

    artifactId: Identifier
    candidateId: Identifier
    contentDigest: Digest
    path: str
    promotionDecision: ArtifactPromotionDecision
    schemaVersion: SchemaVersion


@dataclass(frozen=True)
class AuthorityChain(object):
    """The unbroken chain of delegations from a root principal to the acting principal. Additive plane-convergence extension (ADR-DT-PLANE-CONV)."""

    chainId: Identifier
    entries: List[Delegation]
    schemaVersion: SchemaVersion


@dataclass(frozen=True)
class Budget(object):
    """Budget"""

    maxOperations: int
    wallClockSeconds: int


@dataclass(frozen=True)
class CapabilitySubject(object):
    """The subject (principal or resource) a capability is issued against. Additive plane-convergence extension (ADR-DT-PLANE-CONV)."""

    schemaVersion: SchemaVersion
    subjectId: Identifier
    subjectKind: str


@dataclass(frozen=True)
class CloudflareResourceAdoptionConsumption(object):
    """One-use human approval consumption bound to a specific Cloudflare resource adoption proposal and resulting binding."""

    bindingId: Identifier
    consumedAt: Timestamp
    inventoryDigest: Digest
    missionId: Identifier
    proposalDigest: Digest
    requestId: Identifier
    schemaVersion: SchemaVersion
    taskId: Identifier
    useId: Identifier


@dataclass(frozen=True)
class CloudflareResourceBinding(object):
    """A human-approved, provenance-bound adoption of one exact existing Cloudflare resource. Discovery alone cannot create this binding."""

    accountId: Identifier
    approvalRequestId: Identifier
    approvedAt: Timestamp
    approvedBy: Identifier
    bindingDigest: Digest
    bindingId: Identifier
    boundAt: Timestamp
    inventoryDigest: Digest
    inventoryFetchedAt: Timestamp
    proposalDigest: Digest
    proposalId: Identifier
    resourceId: str
    resourceKind: CloudflareResourceKind
    resourceName: str
    schemaVersion: SchemaVersion
    state: Literal["active"]
    targetAlias: Identifier
    targetEndpoint: Optional[str]


class CloudflareResourceKind(str, Enum):
    """CloudflareResourceKind"""

    D1_DATABASE = "d1_database"
    QUEUE = "queue"
    WORKER_SCRIPT = "worker_script"
    WORKFLOW = "workflow"


@dataclass(frozen=True)
class CommandMetadata(object):
    """Mandatory envelope for every consequential command (ADR-0108)."""

    actor: ActorRef
    attempt: int
    commandId: Identifier
    correlationId: Identifier
    idempotencyKey: Identifier
    issuedAt: Timestamp
    operationFingerprint: Digest
    replayPolicy: ReplayPolicy
    schemaVersion: SchemaVersion
    causationId: Optional[Identifier] = None


@dataclass(frozen=True)
class ContextPack(object):
    """Governed, idempotent context packet assembled by CAPT from a mandatory memory query. Drivers receive only the authorized slice. Additive M1-memory extension under contract 1.0.0 (ADR-DT-M1-MEM-001)."""

    contextPackDigest: str
    contextPackId: Identifier
    contextUsageAfter: int
    contextUsageBefore: int
    excludedRecords: List[Dict[str, Any]]
    policyVersion: int
    schemaVersion: SchemaVersion
    selectedRecords: List[MemoryRecord]
    tokenBudget: int
    triggerBoundary: int
    compressionActions: List[Dict[str, Any]] = field(default_factory=list)
    driverRunId: Optional[str] = None
    exclusionReasons: List[Dict[str, Any]] = field(default_factory=list)
    missionId: Optional[str] = None
    previousContextPackDigest: Optional[str] = None
    provenanceRetained: Optional[bool] = None
    redactions: List[Dict[str, Any]] = field(default_factory=list)
    staleRecords: List[str] = field(default_factory=list)
    summariesGenerated: List[str] = field(default_factory=list)
    taskId: Optional[str] = None
    unresolvedConflicts: List[Dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class Delegation(object):
    """A bounded transfer of authority from a delegator to a delegate. Must not widen the delegator's own authority. Additive plane-convergence extension (ADR-DT-PLANE-CONV)."""

    delegateId: Identifier
    delegationId: Identifier
    delegatorId: Identifier
    expiresAt: Timestamp
    schemaVersion: SchemaVersion
    scope: str


Digest = str


@dataclass(frozen=True)
class DriverIdentity(object):
    """An external ExecutionDriver principal. Reuses the existing driver-identity attestation discipline (DriverRegistry.SpoofedDriverIdentity, hermes.probe_hermes_identity). Additive plane-convergence extension (ADR-DT-PLANE-CONV)."""

    driverId: Identifier
    executableDigest: Digest
    principalId: Identifier
    schemaVersion: SchemaVersion
    version: str


class ErrorCategory(str, Enum):
    """ErrorCategory"""

    VALIDATION = "validation"
    AUTHORITY = "authority"
    CONCURRENCY = "concurrency"
    IDEMPOTENCY = "idempotency"
    INTEGRITY = "integrity"
    NOT_FOUND = "not_found"
    ILLEGAL_TRANSITION = "illegal_transition"
    CAPABILITY_DENIED = "capability_denied"
    RECONCILIATION_REQUIRED = "reconciliation_required"
    INTERNAL = "internal"


@dataclass(frozen=True)
class ErrorEnvelope(object):
    """ErrorEnvelope"""

    category: ErrorCategory
    code: str
    message: str
    occurredAt: Timestamp
    schemaVersion: SchemaVersion
    actualVersion: Optional[int] = None
    correlationId: Optional[Identifier] = None
    expectedVersion: Optional[int] = None
    streamId: Optional[StreamId] = None


@dataclass(frozen=True)
class ExtensionEnvelope(object):
    """THE ONLY permitted generic payload boundary (ADR-0102). Namespaced, validated, and never present in a security-critical decision field."""

    namespace: str
    payloadDigest: Digest
    payloadJson: str


@dataclass(frozen=True)
class ExternalCommitment(object):
    """Digest-bound reference to an external agreement or artifact. Provenance only: recording a commitment never manufactures CAPT authority."""

    digest: Digest
    kind: str
    reference: Optional[str] = None


@dataclass(frozen=True)
class HumanApprovalCapabilityConsumption(object):
    """Durable one-use transfer of an exact approved HumanApprovalRequest into an exact CapabilityGrant. The approval and grant are committed atomically."""

    capabilityId: Identifier
    conditions: List[GrantCondition]
    consumedAt: Timestamp
    externalCommitments: List[ExternalCommitment]
    grantId: Identifier
    maxUses: int
    missionId: Identifier
    operations: List[str]
    requestId: Identifier
    schemaVersion: SchemaVersion
    scope: ResourceScope
    subject: ActorRef
    taskId: Identifier
    useId: Identifier


@dataclass(frozen=True)
class HumanApprovalConsumption(object):
    """Durable one-use admission of a previously approved model execution."""

    consumedAt: Timestamp
    driverRunId: Identifier
    missionId: Identifier
    operation: str
    promptAssemblyDigest: Digest
    requestId: Identifier
    resource: str
    schemaVersion: SchemaVersion
    taskId: Identifier
    useId: Identifier
    commandIssuedAt: Optional[Timestamp] = None


@dataclass(frozen=True)
class HumanApprovalDecision(object):
    """Operator decision on a HumanApprovalRequest. 'approve' permits only the originally requested scope; 'deny' must prevent execution. Idempotent by idempotencyKey. Additive M1 extension under contract 1.0.0 (ADR-DT-M1-001)."""

    correlationId: Identifier
    decidedAt: Timestamp
    decision: str
    idempotencyKey: Identifier
    operatorId: Identifier
    requestId: Identifier
    schemaVersion: SchemaVersion
    note: Optional[str] = None
    sessionId: Optional[str] = None


@dataclass(frozen=True)
class HumanApprovalRequest(object):
    """A bounded request for operator authorization before a consequential action. Authored by the governance kernel / execution plane; decided by a human operator. Additive M1 extension under contract 1.0.0 (ADR-DT-M1-001)."""

    correlationId: Identifier
    createdAt: Timestamp
    expiresAt: Timestamp
    missionId: Identifier
    operation: str
    policyReason: str
    requestId: Identifier
    requestedBy: ActorRef
    requestedCapability: str
    resource: str
    riskClassification: RiskClassification
    schemaVersion: SchemaVersion
    scope: Dict[str, Any]
    taskId: Identifier
    capabilityConditions: List[GrantCondition] = field(default_factory=list)
    capabilityMaxUses: Optional[int] = None
    capabilitySubject: Optional[ActorRef] = None
    externalCommitments: List[ExternalCommitment] = field(default_factory=list)
    operations: List[str] = field(default_factory=list)
    promptAssemblyDigest: Optional[str] = None
    remainingUses: Optional[int] = None


@dataclass(frozen=True)
class HumanIdentity(object):
    """A human operator principal. Additive plane-convergence extension (ADR-DT-PLANE-CONV)."""

    operatorId: Identifier
    principalId: Identifier
    schemaVersion: SchemaVersion
    displayName: Optional[str] = None


Identifier = str


@dataclass(frozen=True)
class IdentityAttestation(object):
    """Cryptographic or process attestation that a principal is who it claims. Additive plane-convergence extension (ADR-DT-PLANE-CONV)."""

    digest: Digest
    method: str
    schemaVersion: SchemaVersion


@dataclass(frozen=True)
class LearningPromotionDecision(object):
    """Human-governed promotion decision for a model candidate. Additive plane-convergence extension (ADR-DT-PLANE-CONV)."""

    decidedAt: Timestamp
    decidedBy: Identifier
    decision: str
    schemaVersion: SchemaVersion
    reason: Optional[str] = None


@dataclass(frozen=True)
class LearningStrategy(object):
    """A registered learning strategy (GRPO/SFT/DPO/ORPO/KTO/RLOO). Interfaces only; no live training in M0. Additive plane-convergence extension (ADR-DT-PLANE-CONV)."""

    kind: str
    schemaVersion: SchemaVersion
    strategyId: Identifier
    enabled: Optional[bool] = None


@dataclass(frozen=True)
class MemoryQuery(object):
    """Typed mandatory memory query emitted by CAPT when a retrieval trigger fires. No anonymous text blobs. Additive M1-memory extension under contract 1.0.0 (ADR-DT-M1-MEM-001)."""

    actor: str
    contextUsage: int
    correlationId: Identifier
    missionId: Identifier
    purpose: str
    recordLimit: int
    requestedMemoryClasses: List[str]
    requestingSubsystem: str
    schemaVersion: SchemaVersion
    taskId: Identifier
    tokenBudget: int
    triggerBoundary: int
    causationId: Optional[str] = None
    consentScope: Optional[str] = None
    driverRunId: Optional[str] = None
    projectScope: Optional[str] = None
    provenanceRequirement: Optional[str] = None
    relevanceCriteria: Optional[str] = None
    sensitivityAllowance: Optional[str] = None
    timeRange: Optional[Any] = None
    trustThreshold: Optional[float] = None


@dataclass(frozen=True)
class MemoryRecord(object):
    """A returned memory record with full provenance and governance metadata. No anonymous text blobs. Additive M1-memory extension under contract 1.0.0 (ADR-DT-M1-MEM-001)."""

    consent: str
    digest: str
    memoryClass: str
    owner: str
    provenance: str
    recordId: Identifier
    sensitivity: str
    source: str
    trust: str
    verificationStatus: str
    conflictState: Optional[str] = None
    createdAt: Optional[str] = None
    downstreamUseRestriction: Optional[str] = None
    expiresAt: Optional[str] = None
    lastVerifiedAt: Optional[str] = None
    retrievalReason: Optional[str] = None
    retrievalScore: Optional[float] = None
    stale: Optional[bool] = None


@dataclass(frozen=True)
class MemoryTriggerPolicy(object):
    """CAPT-owned mandatory memory trigger policy. The trigger interval is a fixed 32,768 tokens; each trigger type has an independent step count. Drivers and the desktop may not widen a higher-authority bound. Additive M1-memory extension under contract 1.0.0 (ADR-DT-M1-MEM-001)."""

    checkpointTriggerSteps: int
    compressionTriggerSteps: int
    consolidationTriggerSteps: int
    hardStopTriggerSteps: int
    modelSafeLimitSteps: int
    policyVersion: int
    retrievalTriggerSteps: int
    schemaVersion: SchemaVersion
    source: str
    triggerIntervalTokens: Any
    operatorId: Optional[str] = None
    policyDigest: Optional[str] = None
    previousPolicyDigest: Optional[str] = None


@dataclass(frozen=True)
class ModelCandidate(object):
    """A candidate model produced by isolated training, awaiting offline evaluation. Additive plane-convergence extension (ADR-DT-PLANE-CONV)."""

    artifactDigest: Digest
    candidateId: Identifier
    schemaVersion: SchemaVersion
    sourceTrajectoryId: Identifier


@dataclass(frozen=True)
class ModelIdentity(object):
    """A model principal referenced by a driver. Additive plane-convergence extension (ADR-DT-PLANE-CONV)."""

    modelId: Identifier
    modelName: str
    principalId: Identifier
    provider: str
    schemaVersion: SchemaVersion


@dataclass(frozen=True)
class MutationReceipt(object):
    """A receipt for an artifact mutation (create/update/delete) within a workspace. Additive plane-convergence extension (ADR-DT-PLANE-CONV)."""

    artifactPath: str
    contentDigest: Digest
    operation: str
    receiptId: Identifier
    schemaVersion: SchemaVersion
    verified: bool


@dataclass(frozen=True)
class OperatorMissionIntent(object):
    """High-level operator intent submitted to CAPT Runtime to create a bounded mission. The runtime owns all planning: it constructs the MissionSpec, TaskNode, and (when requiresApproval) HumanApprovalRequest from this intent. The desktop never builds aggregates. Additive M1 extension under contract 1.0.0 (ADR-DT-M1-001)."""

    missionId: Identifier
    objective: str
    requiresApproval: bool
    schemaVersion: SchemaVersion
    scope: Dict[str, Any]
    budget: Optional[Any] = None
    capabilityConditions: List[GrantCondition] = field(default_factory=list)
    capabilityMaxUses: Optional[int] = None
    capabilitySubject: Optional[ActorRef] = None
    consequential: Optional[bool] = None
    constraints: List[Dict[str, Any]] = field(default_factory=list)
    correlationId: Optional[Identifier] = None
    expiresAt: Optional[Timestamp] = None
    externalCommitments: List[ExternalCommitment] = field(default_factory=list)
    maxAttempts: Optional[int] = None
    normalizedRequest: Optional[str] = None
    operation: Optional[str] = None
    operations: List[str] = field(default_factory=list)
    policyReason: Optional[str] = None
    rawRequest: Optional[str] = None
    remainingUses: Optional[int] = None
    requestId: Optional[str] = None
    requestedCapability: Optional[str] = None
    resource: Optional[str] = None
    riskClassification: Optional[RiskClassification] = None
    successCriteria: List[Dict[str, Any]] = field(default_factory=list)
    taskId: Optional[str] = None
    terminationCriteria: List[Dict[str, Any]] = field(default_factory=list)
    unresolvedAmbiguities: List[str] = field(default_factory=list)


@dataclass(frozen=True)
class PathScope(object):
    """A bounded filesystem scope for an artifact workspace. Additive plane-convergence extension (ADR-DT-PLANE-CONV)."""

    allowedPaths: List[str]
    rootPath: str
    schemaVersion: SchemaVersion


@dataclass(frozen=True)
class Principal(object):
    """The actor on whose behalf authority is exercised. Identity establishes the actor; delegation transfers bounded authority; governance evaluates; capability issuance grants permission. Additive plane-convergence extension under contract 1.0.0 (ADR-DT-PLANE-CONV)."""

    attestation: IdentityAttestation
    kind: str
    principalId: Identifier
    schemaVersion: SchemaVersion
    displayName: Optional[str] = None


class ReplayPolicy(str, Enum):
    """never: no automatic re-execution. safe: externally idempotent. verify-before-retry: observe external state first (ADR-0108)."""

    NEVER = "never"
    SAFE = "safe"
    VERIFY_BEFORE_RETRY = "verify-before-retry"


@dataclass(frozen=True)
class RevocationRecord(object):
    """A revocation of a principal, delegation, or session. Additive plane-convergence extension (ADR-DT-PLANE-CONV)."""

    reason: str
    revocationId: Identifier
    revokedAt: Timestamp
    schemaVersion: SchemaVersion
    targetId: Identifier


@dataclass(frozen=True)
class RewardSignal(object):
    """A compiled reward signal for a trajectory segment. Additive plane-convergence extension (ADR-DT-PLANE-CONV)."""

    schemaVersion: SchemaVersion
    signalId: Identifier
    trajectoryId: Identifier
    value: float


class RiskClassification(str, Enum):
    """Operator-facing risk band for a bounded approval request. Advisory only; CAPT authority invariants remain the sole enforcement path."""

    NONE = "none"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CONSEQUENTIAL = "consequential"


@dataclass(frozen=True)
class RuntimeIdentity(object):
    """The CAPT runtime instance principal. Additive plane-convergence extension (ADR-DT-PLANE-CONV)."""

    principalId: Identifier
    runtimeId: Identifier
    schemaVersion: SchemaVersion
    version: str


SchemaVersion = Literal["1.0.0"]


SequenceNumber = int


@dataclass(frozen=True)
class SessionIdentity(object):
    """A bounded session under which authority is exercised. A session token alone must never become unrestricted authority. Additive plane-convergence extension (ADR-DT-PLANE-CONV)."""

    expiresAt: Timestamp
    issuedAt: Timestamp
    principalId: Identifier
    schemaVersion: SchemaVersion
    sessionId: str


@dataclass(frozen=True)
class SimulationEnvironment(object):
    """An isolated simulation environment with frozen initial state. Never inherits production authority. Additive plane-convergence extension (ADR-DT-PLANE-CONV)."""

    datasetDigest: Digest
    environmentDigest: Digest
    isSimulation: Any
    schemaVersion: SchemaVersion
    simId: Identifier
    productionAuthority: Optional[Any] = None


@dataclass(frozen=True)
class SimulationMarker(object):
    """An explicit marker that an artifact/result was produced in simulation and must never become production state. Additive plane-convergence extension (ADR-DT-PLANE-CONV)."""

    kind: str
    markerId: Identifier
    schemaVersion: SchemaVersion
    simId: Identifier


StreamId = str


@dataclass(frozen=True)
class TemporalContext(object):
    """Canonical temporal model distinguishing wall-clock, monotonic, logical, causal, mission-relative, lease, policy-effective, evidence-observation, verification, memory-freshness, training-cutoff, and replay times. Additive plane-convergence extension (ADR-DT-PLANE-CONV). Not a Time Plane."""

    causal: str
    logical: int
    missionRelative: float
    monotonic: float
    schemaVersion: SchemaVersion
    wallClock: Timestamp
    evidenceObservation: Optional[str] = None
    leaseExpiration: Optional[str] = None
    memoryFreshness: Optional[str] = None
    policyEffective: Optional[str] = None
    replayTime: Optional[str] = None
    trainingCutoff: Optional[str] = None
    verificationTime: Optional[str] = None


Timestamp = str


@dataclass(frozen=True)
class TrajectoryRecord(object):
    """An immutable record of a mission execution trajectory, admissible to Learning only after verification + ClaimGuard. Additive plane-convergence extension (ADR-DT-PLANE-CONV)."""

    claimGuardPassed: bool
    missionId: Identifier
    schemaVersion: SchemaVersion
    trajectoryId: Identifier
    verified: bool
    evidenceRef: Optional[str] = None


@dataclass(frozen=True)
class WorkspaceDescriptor(object):
    """An isolated worktree/staging directory for artifact production. Additive plane-convergence extension (ADR-DT-PLANE-CONV)."""

    pathScope: PathScope
    rootPath: str
    schemaVersion: SchemaVersion
    workspaceId: Identifier


@dataclass(frozen=True)
class WorkspaceLease(object):
    """A time-boxed, scoped lease over a workspace. Additive plane-convergence extension (ADR-DT-PLANE-CONV)."""

    expiresAt: Timestamp
    issuedAt: Timestamp
    leaseId: Identifier
    schemaVersion: SchemaVersion
    state: str
    workspaceId: Identifier


@dataclass(frozen=True)
class CouncilAnalysisRecord(object):
    """CouncilAnalysisRecord"""

    claims: List[Dict[str, Any]]
    cohortCount: int
    councilDigest: Digest
    disputes: List[Dict[str, Any]]
    distinctModelSources: int
    rawObservations: List[Dict[str, Any]]
    verificationState: Any


@dataclass(frozen=True)
class CouncilClaimObservationRecord(object):
    """CouncilClaimObservationRecord"""

    assumptions: List[str]
    claimId: Identifier
    claimText: str
    cohortId: Identifier
    confidence: float
    evidenceIds: List[Identifier]
    stance: Any
    uncertaintyReason: Optional[str]
    vesselId: Identifier


@dataclass(frozen=True)
class CouncilClaimRecord(object):
    """CouncilClaimRecord"""

    abstainCohorts: List[Identifier]
    assumptions: List[str]
    claimId: Identifier
    claimText: str
    dissentCohorts: List[Identifier]
    dissentVessels: List[Identifier]
    evidenceIds: List[Identifier]
    insufficientCohorts: List[Identifier]
    maxDissentConfidence: float
    maxSupportConfidence: float
    status: Any
    supportCohorts: List[Identifier]
    supportVessels: List[Identifier]
    verificationState: Any


@dataclass(frozen=True)
class CouncilDefinitionRecord(object):
    """CouncilDefinitionRecord"""

    challengePolicy: str
    cohorts: List[Dict[str, Any]]
    councilId: Identifier
    schemaVersion: Any
    synthesisPolicy: str
    tier: Any
    vesselsPerCohort: int


@dataclass(frozen=True)
class CouncilPlanState(object):
    """CouncilPlanState"""

    admittedAt: Timestamp
    analysisHistory: List[CouncilAnalysisRecord]
    cohortCount: int
    councilDigest: Digest
    councilId: Identifier
    definition: CouncilDefinitionRecord
    launchAuthorization: Dict[str, Any]
    logicalVesselCount: int
    tier: Any
    verificationState: Any
    vesselsPerCohort: int


@dataclass(frozen=True)
class AuthoredSkillContext(object):
    """Digest-bound authored skill material selected by CAPT from a pinned external or managed local pack. Context-only; never a grant, policy, claim, proof, or executable Foundry skill."""

    manifestDigest: str
    packName: str
    packVersion: str
    skills: List[AuthoredSkillContextEntry]
    sourceCommit: str
    sourceRef: str
    sourceRepository: str
    sourceTree: str
    trust: Any


@dataclass(frozen=True)
class AuthoredSkillContextEntry(object):
    """Digest-bound authored guidance selected by CAPT for one driver invocation. It grants no authority or capability."""

    content: str
    contentDigest: str
    name: str
    version: str


@dataclass(frozen=True)
class ContextSlice(object):
    """Minimal read-only projection handed to a driver. MUST NOT contain governance, policy, claim, capability-graph, ledger, or aggregate references (ADR-0125)."""

    budgets: DriverBudget
    expectedArtifacts: List[ExpectedArtifact]
    filesystemPolicy: FilesystemPolicy
    lease: Dict[str, Any]
    permittedTools: List[str]
    schemaVersion: SchemaVersion
    terminationConditions: DriverTerminationCondition
    contextPackRef: Optional[Any] = None
    networkPolicy: Optional[NetworkPolicy] = None
    skillContext: Optional[AuthoredSkillContext] = None


class DispatchBoundary(str, Enum):
    """Durable provider dispatch-boundary marker. Records how far an external dispatch progressed before a crash or loss, so reconciliation can decide safe_to_retry vs retry_forbidden vs harvestable without fabricating certainty."""

    NOT_DISPATCHED = "not_dispatched"
    PREPARED = "prepared"
    REQUEST_STARTED = "request_started"
    RESPONSE_STARTED = "response_started"
    RESPONSE_COMPLETED = "response_completed"
    RESULT_PERSISTED = "result_persisted"
    BUDGET_REJECTED = "budget_rejected"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class DriverArtifactCandidate(object):
    """A driver-produced artifact candidate. CAPT validates existence before creating an EvidenceRecord."""

    artifactDigest: str
    artifactPath: str
    candidateId: Identifier
    driverRunId: Identifier
    producedAt: Timestamp
    schemaVersion: SchemaVersion


@dataclass(frozen=True)
class DriverBudget(object):
    """Alias of DriverBudgets; resource ceilings for one run."""

    maxArtifacts: Optional[int] = None
    maxObservations: Optional[int] = None
    maxSeconds: Optional[int] = None
    maxTokens: Optional[int] = None


@dataclass(frozen=True)
class DriverBudgets(object):
    """DriverBudgets"""

    maxArtifacts: Optional[int] = None
    maxObservations: Optional[int] = None
    maxSeconds: Optional[int] = None
    maxTokens: Optional[int] = None


@dataclass(frozen=True)
class DriverCancellationRequest(object):
    """CAPT-authored request to cancel a driver run. The driver cannot self-cancel authoritatively."""

    driverRunId: Identifier
    reason: str
    requestedAt: Timestamp
    schemaVersion: SchemaVersion


@dataclass(frozen=True)
class DriverCapabilities(object):
    """Read-only capability set a driver may be granted. M0-B permits only read/analysis/artifact-candidate operations; RepositoryWrite is forbidden for drivers."""

    budgets: DriverBudget
    filesystemPolicy: FilesystemPolicy
    operations: List[str]
    permittedTools: List[str]
    schemaVersion: SchemaVersion


@dataclass(frozen=True)
class DriverCapabilityDeclaration(object):
    """What a driver declares it can do. A declaration grants NO execution authority (ADR-0120)."""

    declaredOperations: List[str]
    declaredScopes: List[ResourceScope]
    declaredTools: List[str]
    driverId: Identifier
    schemaVersion: SchemaVersion


@dataclass(frozen=True)
class DriverCompatibilityRecord(object):
    """Records the runtime/contract compatibility of a driver at registration time."""

    compatible: bool
    contractSchemaVersion: SchemaVersion
    driverId: Identifier
    runtimeVersion: str
    schemaVersion: SchemaVersion
    notes: Optional[str] = None


@dataclass(frozen=True)
class DriverDescriptor(object):
    """DriverDescriptor"""

    driverId: Identifier
    driverVersion: str
    schemaVersion: SchemaVersion
    supportedOperations: List[str]
    writeCapable: bool


@dataclass(frozen=True)
class DriverError(object):
    """Untrusted driver-reported error. CAPT decides failure disposition; the driver cannot set terminal state authoritatively."""

    driverRunId: Identifier
    errorId: Identifier
    message: str
    reportedAt: Timestamp
    schemaVersion: SchemaVersion


@dataclass(frozen=True)
class DriverProgressSignal(object):
    """DriverProgressSignal"""

    driverRunId: Identifier
    phase: str
    reportedAt: Timestamp
    schemaVersion: SchemaVersion
    signalId: Identifier
    fraction: Optional[float] = None


@dataclass(frozen=True)
class DriverReceiptCandidate(object):
    """Driver-claimed receipt of a step. CAPT validates against the ledger; fake receipts are rejected."""

    claimedAt: Timestamp
    driverRunId: Identifier
    receiptId: Identifier
    schemaVersion: SchemaVersion
    step: str
    contentDigest: Optional[str] = None


@dataclass(frozen=True)
class DriverReconciliationRecord(object):
    """CAPT-authored reconciliation report for a driver run."""

    anomalies: List[str]
    detectedAt: Timestamp
    driverRunId: Identifier
    result: DriverReconciliationResult
    schemaVersion: SchemaVersion


class DriverReconciliationResult(str, Enum):
    """Outcome of a CAPT reconciliation pass over a driver run. No automatic re-execution is implied."""

    RECONCILED_COMPLETED = "reconciled_completed"
    RECONCILED_FAILED = "reconciled_failed"
    RECONCILIATION_REQUIRES_HUMAN = "reconciliation_requires_human"
    SAFE_TO_RETRY = "safe_to_retry"
    RETRY_FORBIDDEN = "retry_forbidden"
    EXTERNAL_STATE_UNKNOWN = "external_state_unknown"


class DriverReconciliationStatus(str, Enum):
    """DriverReconciliationStatus"""

    NOT_REQUIRED = "not_required"
    REQUIRED = "required"
    IN_PROGRESS = "in_progress"
    RESOLVED_EFFECT_OCCURRED = "resolved_effect_occurred"
    RESOLVED_EFFECT_ABSENT = "resolved_effect_absent"
    UNRESOLVABLE = "unresolvable"


@dataclass(frozen=True)
class DriverResumeInput(object):
    """Optional CAPT-authored input to resume a suspended run."""

    driverRunId: Identifier
    schemaVersion: SchemaVersion
    resumeNote: Optional[str] = None


@dataclass(frozen=True)
class DriverRun(object):
    """DriverRun"""

    createdAt: Timestamp
    driverId: Identifier
    driverRunId: Identifier
    missionId: Identifier
    reconciliationStatus: DriverReconciliationStatus
    schemaVersion: SchemaVersion
    state: DriverRunState
    taskId: Identifier
    workOrderVersion: int
    dispatchBoundary: Optional[DispatchBoundary] = None
    dispatchBoundaryUpdatedAt: Optional[Timestamp] = None
    externalRunId: Optional[str] = None
    providerHttpRequestLimit: Optional[int] = None
    providerRequestApprovalId: Optional[Identifier] = None


@dataclass(frozen=True)
class DriverRunCheckpoint(object):
    """Per-run recovery state embedded in the CAPT CheckpointManifest. Trusted only after integrity verification."""

    driverRunId: Identifier
    lastEventGlobalSequence: int
    lastObservationDigest: Optional[str]
    openReservations: int
    reconciliationStatus: DriverReconciliationStatus
    state: DriverRunState
    workOrderVersion: int


class DriverRunState(str, Enum):
    """DriverRunState"""

    CREATED = "created"
    QUEUED = "queued"
    SUBMITTED = "submitted"
    RUNNING = "running"
    SUSPENDED = "suspended"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"
    LOST = "lost"
    RECONCILED = "reconciled"


@dataclass(frozen=True)
class DriverTerminationCondition(object):
    """How CAPT terminates a run on anomaly."""

    onBudgetExceeded: Optional[str] = None
    onTimeout: Optional[str] = None
    onUnexpectedWrite: Optional[Any] = None


@dataclass(frozen=True)
class DriverWorkOrder(object):
    """Alias of ExecutionDriverWorkOrder retained for compatibility."""

    contextSlice: ContextSlice
    driverId: Identifier
    driverRunId: Identifier
    missionId: Identifier
    operations: List[str]
    schemaVersion: SchemaVersion
    taskId: Identifier
    workOrderVersion: int


@dataclass(frozen=True)
class ExecutionDriverDescriptor(object):
    """Authoritative CAPT name for the driver descriptor contract (ADR-0120). Structurally identical to DriverDescriptor."""

    driverId: Identifier
    driverVersion: str
    schemaVersion: SchemaVersion
    supportedOperations: List[str]
    writeCapable: bool


@dataclass(frozen=True)
class ExecutionDriverWorkOrder(object):
    """CAPT-authored instruction to a driver. Operations must be read-only (ADR-0122)."""

    contextSlice: ContextSlice
    driverId: Identifier
    driverRunId: Identifier
    missionId: Identifier
    operations: List[str]
    schemaVersion: SchemaVersion
    taskId: Identifier
    workOrderVersion: int
    memoryPolicyRef: Optional[Any] = None


@dataclass(frozen=True)
class ExpectedArtifact(object):
    """Descriptor for an artifact a driver may create in the CAPT staging area."""

    artifactKind: str
    artifactPath: str


@dataclass(frozen=True)
class FilesystemPolicy(object):
    """FilesystemPolicy"""

    allowedPaths: List[str]
    rootPath: str
    writesAllowed: Any


@dataclass(frozen=True)
class NetworkPolicy(object):
    """M0-B drivers are read-only; outbound network is denied by default."""

    allowedHosts: List[str]
    egressAllowed: Any


@dataclass(frozen=True)
class RequiredReceipt(object):
    """Alias of DriverReceiptCandidate; a driver-claimed step receipt."""

    claimedAt: Timestamp
    driverRunId: Identifier
    receiptId: Identifier
    schemaVersion: SchemaVersion
    step: str
    contentDigest: Optional[str] = None


@dataclass(frozen=True)
class ArtifactPromotionAdoptedPayload(object):
    """ArtifactPromotionAdoptedPayload"""

    adoptedAt: Timestamp
    eventType: Literal["ArtifactPromotionAdopted"]
    promotionId: Identifier
    receipt: ArtifactAdoptionReceipt


@dataclass(frozen=True)
class ArtifactPromotionAuthorizedPayload(object):
    """ArtifactPromotionAuthorizedPayload"""

    authorizedAt: Timestamp
    authorizedBy: Identifier
    contentDigest: Digest
    destinationPath: UpgradeAbsolutePath
    eventType: Literal["ArtifactPromotionAuthorized"]
    evidenceId: Identifier
    promotionId: Identifier
    verificationId: Identifier


@dataclass(frozen=True)
class ArtifactPromotionDiscardedPayload(object):
    """ArtifactPromotionDiscardedPayload"""

    discardedAt: Timestamp
    eventType: Literal["ArtifactPromotionDiscarded"]
    promotionId: Identifier
    reason: str


@dataclass(frozen=True)
class ArtifactPromotionPreparedPayload(object):
    """ArtifactPromotionPreparedPayload"""

    eventType: Literal["ArtifactPromotionPrepared"]
    promotion: ArtifactPromotionState


@dataclass(frozen=True)
class BotRegisteredPayload(object):
    """BotRegisteredPayload"""

    bot: BotManifest
    eventType: Literal["BotRegistered"]


@dataclass(frozen=True)
class CapabilityGrantRevokedPayload(object):
    """CapabilityGrantRevokedPayload"""

    eventType: Literal["CapabilityGrantRevoked"]
    revocation: CapabilityRevocation


@dataclass(frozen=True)
class CapabilityGrantedPayload(object):
    """CapabilityGrantedPayload"""

    eventType: Literal["CapabilityGranted"]
    grant: CapabilityGrant


@dataclass(frozen=True)
class CapabilityLeaseActivatedPayload(object):
    """CapabilityLeaseActivatedPayload"""

    eventType: Literal["CapabilityLeaseActivated"]
    lease: CapabilityLease


@dataclass(frozen=True)
class CapabilityLeaseRevokedPayload(object):
    """CapabilityLeaseRevokedPayload"""

    eventType: Literal["CapabilityLeaseRevoked"]
    revocation: CapabilityRevocation


@dataclass(frozen=True)
class CapabilityReservationReconciledPayload(object):
    """CapabilityReservationReconciledPayload"""

    eventType: Literal["CapabilityReservationReconciled"]
    reconciliation: CapabilityReservationReconciliation


@dataclass(frozen=True)
class CapabilityUseFinalizedPayload(object):
    """CapabilityUseFinalizedPayload"""

    consumption: CapabilityConsumptionRecord
    eventType: Literal["CapabilityUseFinalized"]


@dataclass(frozen=True)
class CapabilityUseReservedPayload(object):
    """CapabilityUseReservedPayload"""

    eventType: Literal["CapabilityUseReserved"]
    reservation: CapabilityReservation


@dataclass(frozen=True)
class CheckpointCreatedPayload(object):
    """CheckpointCreatedPayload"""

    checkpointId: Identifier
    eventType: Literal["CheckpointCreated"]
    integrityDigest: Digest


@dataclass(frozen=True)
class ClaimCreatedPayload(object):
    """ClaimCreatedPayload"""

    claim: ClaimRecord
    eventType: Literal["ClaimCreated"]


@dataclass(frozen=True)
class ClaimGuardDecidedPayload(object):
    """ClaimGuardDecidedPayload"""

    decision: ClaimGuardDecision
    eventType: Literal["ClaimGuardDecided"]


@dataclass(frozen=True)
class ClaimVerifiedPayload(object):
    """ClaimVerifiedPayload"""

    eventType: Literal["ClaimVerified"]
    verification: VerificationResult


@dataclass(frozen=True)
class CloudflareResourceAdoptionApprovalConsumedPayload(object):
    """CloudflareResourceAdoptionApprovalConsumedPayload"""

    consumption: CloudflareResourceAdoptionConsumption
    eventType: Literal["CloudflareResourceAdoptionApprovalConsumed"]


@dataclass(frozen=True)
class CloudflareResourceBindingCreatedPayload(object):
    """CloudflareResourceBindingCreatedPayload"""

    binding: CloudflareResourceBinding
    eventType: Literal["CloudflareResourceBindingCreated"]


@dataclass(frozen=True)
class CognitiveCandidateDecidedPayload(object):
    """CognitiveCandidateDecidedPayload"""

    candidateId: Identifier
    decidedAt: Timestamp
    decidedBy: ActorRef
    decision: str
    eventType: Literal["CognitiveCandidateDecided"]
    reason: Optional[str] = None


@dataclass(frozen=True)
class CognitiveCandidateProposedPayload(object):
    """CognitiveCandidateProposedPayload"""

    candidate: CognitiveCandidate
    eventType: Literal["CognitiveCandidateProposed"]


@dataclass(frozen=True)
class CohortCreatedPayload(object):
    """CohortCreatedPayload"""

    eventType: Literal["CohortCreated"]
    snapshot: CohortSnapshot


@dataclass(frozen=True)
class CohortSnapshotPersistedPayload(object):
    """CohortSnapshotPersistedPayload"""

    eventType: Literal["CohortSnapshotPersisted"]
    snapshot: CohortSnapshot


@dataclass(frozen=True)
class CohortSteeredPayload(object):
    """CohortSteeredPayload"""

    cohortId: Identifier
    eventType: Literal["CohortSteered"]
    steer: CohortSteer


@dataclass(frozen=True)
class CouncilAdmittedPayload(object):
    """CouncilAdmittedPayload"""

    eventType: Literal["CouncilAdmitted"]
    plan: CouncilPlanState


@dataclass(frozen=True)
class CouncilAnalysisRecordedPayload(object):
    """CouncilAnalysisRecordedPayload"""

    analysis: CouncilAnalysisRecord
    eventType: Literal["CouncilAnalysisRecorded"]


@dataclass(frozen=True)
class DelegateAssignedPayload(object):
    """DelegateAssignedPayload"""

    assignment: DelegateAssignment
    eventType: Literal["DelegateAssigned"]


@dataclass(frozen=True)
class DelegateAssignmentTransitionedPayload(object):
    """DelegateAssignmentTransitionedPayload"""

    actor: ActorRef
    assignmentId: Identifier
    eventType: Literal["DelegateAssignmentTransitioned"]
    fromState: DelegateAssignmentState
    toState: DelegateAssignmentState
    transitionedAt: Timestamp
    reason: Optional[str] = None


@dataclass(frozen=True)
class DriverRunCreatedPayload(object):
    """DriverRunCreatedPayload"""

    driverRun: DriverRun
    eventType: Literal["DriverRunCreated"]


@dataclass(frozen=True)
class DriverRunDispatchBoundaryRecordedPayload(object):
    """DriverRunDispatchBoundaryRecordedPayload"""

    dispatchBoundary: DispatchBoundary
    driverRunId: Identifier
    eventType: Literal["DriverRunDispatchBoundaryRecorded"]
    previousDispatchBoundary: Optional[DispatchBoundary] = None
    recordedAt: Optional[Timestamp] = None


@dataclass(frozen=True)
class DriverRunStateChangedPayload(object):
    """DriverRunStateChangedPayload"""

    driverRunId: Identifier
    eventType: Literal["DriverRunStateChanged"]
    fromState: DriverRunState
    toState: DriverRunState


@dataclass(frozen=True)
class EventEnvelope(object):
    """Authoritative durable event. Only the CAPT runtime constructs this (ADR-0110)."""

    actor: ActorRef
    correlationId: Identifier
    eventId: Identifier
    eventType: EventType
    globalSequence: SequenceNumber
    occurredAt: Timestamp
    payload: EventPayload
    payloadDigest: Digest
    schemaVersion: SchemaVersion
    streamId: StreamId
    streamVersion: SequenceNumber
    causationId: Optional[Identifier] = None
    claimId: Optional[Identifier] = None
    extensions: List[ExtensionEnvelope] = field(default_factory=list)
    missionId: Optional[Identifier] = None
    taskId: Optional[Identifier] = None


@dataclass(frozen=True)
class EvidenceRecordedPayload(object):
    """EvidenceRecordedPayload"""

    eventType: Literal["EvidenceRecorded"]
    evidence: EvidenceRecord


@dataclass(frozen=True)
class HumanApprovalConsumedForCapabilityPayload(object):
    """HumanApprovalConsumedForCapabilityPayload"""

    consumption: HumanApprovalCapabilityConsumption
    eventType: Literal["HumanApprovalConsumedForCapability"]


@dataclass(frozen=True)
class HumanApprovalConsumedPayload(object):
    """HumanApprovalConsumedPayload"""

    consumption: HumanApprovalConsumption
    eventType: Literal["HumanApprovalConsumed"]


@dataclass(frozen=True)
class HumanApprovalDecidedPayload(object):
    """HumanApprovalDecidedPayload"""

    decision: HumanApprovalDecision
    eventType: Literal["HumanApprovalDecided"]


@dataclass(frozen=True)
class HumanApprovalRequestedPayload(object):
    """HumanApprovalRequestedPayload"""

    eventType: Literal["HumanApprovalRequested"]
    request: HumanApprovalRequest


@dataclass(frozen=True)
class HumanApprovalRevokedPayload(object):
    """HumanApprovalRevokedPayload"""

    eventType: Literal["HumanApprovalRevoked"]
    revocation: Dict[str, Any]


@dataclass(frozen=True)
class LabBoardItemCreatedPayload(object):
    """LabBoardItemCreatedPayload"""

    eventType: Literal["LabBoardItemCreated"]
    item: LabBoardItem


@dataclass(frozen=True)
class LabBoardItemTransitionedPayload(object):
    """LabBoardItemTransitionedPayload"""

    actor: ActorRef
    eventType: Literal["LabBoardItemTransitioned"]
    fromState: LabBoardState
    itemId: Identifier
    toState: LabBoardState
    reason: Optional[str] = None


@dataclass(frozen=True)
class ManifestPhaseArtifactSettledPayload(object):
    """ManifestPhaseArtifactSettledPayload"""

    artifactDigest: str
    attemptId: str
    covered: Optional[Any]
    eventType: Literal["ManifestPhaseArtifactSettled"]
    fault: Optional[str]
    grantId: str
    nowEpoch: int
    report: Optional[str]
    taskText: Optional[str]
    generationConflicts: List[str] = field(default_factory=list)


@dataclass(frozen=True)
class ManifestPhaseArtifactShapeObservedPayload(object):
    """ManifestPhaseArtifactShapeObservedPayload"""

    attemptId: str
    eventType: Literal["ManifestPhaseArtifactShapeObserved"]
    grantId: str
    nowEpoch: int


@dataclass(frozen=True)
class ManifestPhaseAttachedPayload(object):
    """ManifestPhaseAttachedPayload"""

    accountId: str
    actorId: str
    callListBase64: str
    eventType: Literal["ManifestPhaseAttached"]
    grantId: str
    manifestBase64: str
    manifestDigest: str
    nowEpoch: int
    operatorKeyDigest: str
    operatorPublicKey: str
    runningCommit: str
    scheduleBase64: str
    signature: str
    accountBudgetBase64: Optional[str] = None
    accountBudgetSignature: Optional[str] = None
    accountPolicy: Optional[int] = None
    generationPolicy: Optional[int] = None
    lineagePolicy: Optional[int] = None


@dataclass(frozen=True)
class ManifestPhaseClosedPayload(object):
    """ManifestPhaseClosedPayload"""

    eventType: Literal["ManifestPhaseClosed"]
    grantId: str
    nowEpoch: int
    logicalPolicy: Optional[int] = None


@dataclass(frozen=True)
class ManifestPhaseHTTPHeadObservedPayload(object):
    """ManifestPhaseHTTPHeadObservedPayload"""

    attemptId: str
    eventType: Literal["ManifestPhaseHTTPHeadObserved"]
    grantId: str
    headBase64: str
    nowEpoch: int
    requestProofBase64: str


@dataclass(frozen=True)
class ManifestPhaseLateRecordLookupAbandonedPayload(object):
    """ManifestPhaseLateRecordLookupAbandonedPayload"""

    attemptId: str
    eventType: Literal["ManifestPhaseLateRecordLookupAbandoned"]
    grantId: str
    lastStart: int
    nowEpoch: int


@dataclass(frozen=True)
class ManifestPhaseLateRecordLookupObservedPayload(object):
    """ManifestPhaseLateRecordLookupObservedPayload"""

    attemptId: str
    complete: bool
    eventType: Literal["ManifestPhaseLateRecordLookupObserved"]
    grantId: str
    lastStart: int
    nowEpoch: int
    responseBase64: str
    generationConflicts: List[str] = field(default_factory=list)
    tlsPeerDigest: Optional[str] = None
    transportKind: Optional[Literal["local_tls"]] = None


@dataclass(frozen=True)
class ManifestPhaseLateRecordLookupStartedPayload(object):
    """ManifestPhaseLateRecordLookupStartedPayload"""

    attemptId: str
    eventType: Literal["ManifestPhaseLateRecordLookupStarted"]
    grantId: str
    nowEpoch: int
    requestDigest: str
    terminalPolicy: Optional[int] = None
    transportKind: Optional[Literal["local_tls"]] = None


@dataclass(frozen=True)
class ManifestPhaseOmittedPayload(object):
    """ManifestPhaseOmittedPayload"""

    eventType: Literal["ManifestPhaseOmitted"]
    grantId: str
    invocationId: str
    nowEpoch: int


@dataclass(frozen=True)
class ManifestPhasePausedPayload(object):
    """ManifestPhasePausedPayload"""

    eventType: Literal["ManifestPhasePaused"]
    grantId: str
    nowEpoch: int


@dataclass(frozen=True)
class ManifestPhasePromptPreparedPayload(object):
    """ManifestPhasePromptPreparedPayload"""

    absent: List[int]
    attemptId: str
    covered: List[str]
    eventType: Literal["ManifestPhasePromptPrepared"]
    grantId: str
    inputsDigest: str
    modelKey: Any
    nowEpoch: int
    promptDigest: str
    promptTokens: int
    promptsDigest: str
    requestDigest: str
    rolesBase64: str
    settingsBase64: str
    taskText: str
    templatesBase64: str
    used: List[str]


@dataclass(frozen=True)
class ManifestPhaseRecordLookupObservedPayload(object):
    """ManifestPhaseRecordLookupObservedPayload"""

    attemptId: str
    complete: bool
    eventType: Literal["ManifestPhaseRecordLookupObserved"]
    grantId: str
    lastStart: int
    nowEpoch: int
    responseBase64: str
    generationConflicts: List[str] = field(default_factory=list)
    tlsPeerDigest: Optional[str] = None
    transportKind: Optional[Literal["local_tls"]] = None
    zeroPolicy: Optional[int] = None


@dataclass(frozen=True)
class ManifestPhaseRecordLookupStartedPayload(object):
    """ManifestPhaseRecordLookupStartedPayload"""

    attemptId: str
    eventType: Literal["ManifestPhaseRecordLookupStarted"]
    grantId: str
    nowEpoch: int
    requestDigest: str
    transportKind: Optional[Literal["local_tls"]] = None


@dataclass(frozen=True)
class ManifestPhaseRecordWaitExpiredPayload(object):
    """ManifestPhaseRecordWaitExpiredPayload"""

    attemptId: str
    eventType: Literal["ManifestPhaseRecordWaitExpired"]
    grantId: str
    nowEpoch: int


@dataclass(frozen=True)
class ManifestPhaseRecoveredPayload(object):
    """ManifestPhaseRecoveredPayload"""

    eventType: Literal["ManifestPhaseRecovered"]
    grantId: str
    nowEpoch: int
    generationConflicts: List[str] = field(default_factory=list)
    recoveryPolicy: Optional[int] = None


@dataclass(frozen=True)
class ManifestPhaseReservationReleasedPayload(object):
    """ManifestPhaseReservationReleasedPayload"""

    attemptId: str
    eventType: Literal["ManifestPhaseReservationReleased"]
    grantId: str
    nowEpoch: int


@dataclass(frozen=True)
class ManifestPhaseReservedPayload(object):
    """ManifestPhaseReservedPayload"""

    attemptId: str
    eventType: Literal["ManifestPhaseReserved"]
    grantId: str
    nowEpoch: int
    accountPolicy: Optional[int] = None
    generationPolicy: Optional[int] = None
    lineagePolicy: Optional[int] = None


@dataclass(frozen=True)
class ManifestPhaseRowStoppedPayload(object):
    """ManifestPhaseRowStoppedPayload"""

    eventType: Literal["ManifestPhaseRowStopped"]
    grantId: str
    nowEpoch: int
    rowId: str


@dataclass(frozen=True)
class ManifestPhaseStartedPayload(object):
    """ManifestPhaseStartedPayload"""

    attemptId: str
    eventType: Literal["ManifestPhaseStarted"]
    grantId: str
    nowEpoch: int
    accountPolicy: Optional[int] = None
    fixtureRequestDigest: Optional[str] = None
    generationPolicy: Optional[int] = None
    lineagePolicy: Optional[int] = None
    preparedRequestDigest: Optional[str] = None
    transportKind: Optional[Literal["local_tls"]] = None


@dataclass(frozen=True)
class ManifestPhaseValidationObservedPayload(object):
    """ManifestPhaseValidationObservedPayload"""

    artifactDigest: Optional[str]
    artifactTokens: Optional[int]
    attemptId: str
    eventType: Literal["ManifestPhaseValidationObserved"]
    grantId: str
    nowEpoch: int
    status: Any
    tokenizerDigest: str
    validatorDigest: str
    visibleDigest: str
    generationConflicts: List[str] = field(default_factory=list)


@dataclass(frozen=True)
class ManifestPhaseWireChunkPayload(object):
    """ManifestPhaseWireChunkPayload"""

    attemptId: str
    dataBase64: str
    eventType: Literal["ManifestPhaseWireChunk"]
    grantId: str
    nowEpoch: int
    sequence: int
    recordPolicy: Optional[int] = None


@dataclass(frozen=True)
class ManifestPhaseWireClosedPayload(object):
    """ManifestPhaseWireClosedPayload"""

    attemptId: str
    eventType: Literal["ManifestPhaseWireClosed"]
    fault: Optional[str]
    grantId: str
    nowEpoch: int
    accountingPolicy: Optional[int] = None
    endingPolicy: Optional[int] = None
    generationConflicts: List[str] = field(default_factory=list)
    httpComplete: Optional[bool] = None
    httpEndingPolicy: Optional[int] = None
    httpErrorBase64: Optional[str] = None
    recordBindingPolicy: Optional[int] = None
    recordPolicy: Optional[int] = None


@dataclass(frozen=True)
class MeetingContributionRecordedPayload(object):
    """MeetingContributionRecordedPayload"""

    artifactId: str
    contentSha256: str
    eventType: Any
    ledgerId: str
    meetingId: str
    occurredAtMs: int
    ownerId: str
    replyToVersion: Optional[int]
    requestFingerprint: str
    requestId: str
    scopeId: str


@dataclass(frozen=True)
class MeetingConvenedPayload(object):
    """MeetingConvenedPayload"""

    eventType: Any
    expiresAtMs: int
    ledgerId: str
    meetingId: str
    occurredAtMs: int
    ownerId: str
    purposeSha256: str
    requestFingerprint: str
    requestId: str
    retentionPolicyId: str
    scopeId: str
    subject: MeetingSubject


@dataclass(frozen=True)
class MeetingEndedPayload(object):
    """MeetingEndedPayload"""

    eventType: Any
    ledgerId: str
    meetingId: str
    occurredAtMs: int
    ownerId: str
    reason: Any
    requestFingerprint: str
    requestId: str
    scopeId: str


@dataclass(frozen=True)
class MeetingJoinedPayload(object):
    """MeetingJoinedPayload"""

    eventType: Any
    ledgerId: str
    meetingId: str
    occurredAtMs: int
    ownerId: str
    requestFingerprint: str
    requestId: str
    scopeId: str


@dataclass(frozen=True)
class MeetingLedgerBoundPayload(object):
    """MeetingLedgerBoundPayload"""

    eventType: Any
    ledgerId: str
    ownerId: str
    scopeId: str


@dataclass(frozen=True)
class MissionCreatedPayload(object):
    """MissionCreatedPayload"""

    eventType: Literal["MissionCreated"]
    missionSpec: MissionSpec


@dataclass(frozen=True)
class MissionResumedPayload(object):
    """MissionResumedPayload"""

    checkpointId: Identifier
    eventType: Literal["MissionResumed"]
    resumedFromGlobalSequence: SequenceNumber


@dataclass(frozen=True)
class MissionStateChangedPayload(object):
    """MissionStateChangedPayload"""

    eventType: Literal["MissionStateChanged"]
    fromState: MissionState
    reason: str
    toState: MissionState


@dataclass(frozen=True)
class OfflineProbeAccountOpenedPayload(object):
    """OfflineProbeAccountOpenedPayload"""

    accountId: str
    costLimit: int
    eventType: Literal["OfflineProbeAccountOpened"]
    tokenLimit: int
    providerBound: Optional[bool] = None


@dataclass(frozen=True)
class OfflineProbeAccountReopenedPayload(object):
    """OfflineProbeAccountReopenedPayload"""

    eventType: Literal["OfflineProbeAccountReopened"]
    nowEpoch: int
    signature: str
    statement: Dict[str, Any]


@dataclass(frozen=True)
class OfflineProbeHTTPObservationPayload(object):
    """OfflineProbeHTTPObservationPayload"""

    attemptId: str
    eventType: Literal["OfflineProbeHTTPObservation"]
    grantId: str
    nowEpoch: int
    observation: str
    accountIdentity: Optional[str] = None
    bodyComplete: Optional[bool] = None
    connectedToSendMs: Optional[int] = None
    contentType: Optional[str] = None
    credentialIdentity: Optional[Digest] = None
    dataBase64: Optional[str] = None
    frameDigest: Optional[Digest] = None
    framingValid: Optional[bool] = None
    generationId: Optional[str] = None
    headerDigest: Optional[Digest] = None
    lookupRequestDigest: Optional[Digest] = None
    lookupSequence: Optional[int] = None
    lookupStatus: Optional[int] = None
    observedEpoch: Optional[int] = None
    publicHeaderDigest: Optional[Digest] = None
    requestBytes: Optional[int] = None
    requestDigest: Optional[Digest] = None
    status: Optional[int] = None
    tlsHost: Optional[str] = None
    tlsPeerDigest: Optional[Digest] = None
    tlsVersion: Optional[str] = None


@dataclass(frozen=True)
class OfflineProbePausedPayload(object):
    """OfflineProbePausedPayload"""

    eventType: Literal["OfflineProbePaused"]
    grantId: str
    nowEpoch: int
    reason: str


@dataclass(frozen=True)
class OfflineProbePhaseAttachedPayload(object):
    """OfflineProbePhaseAttachedPayload"""

    actorId: str
    eventType: Literal["OfflineProbePhaseAttached"]
    grantId: str
    manifestRaw: str
    nowEpoch: int
    providerApprovalPublicKey: Optional[str] = None
    providerApprovalSignature: Optional[str] = None


@dataclass(frozen=True)
class OfflineProbeReservedPayload(object):
    """OfflineProbeReservedPayload"""

    attemptId: str
    eventType: Literal["OfflineProbeReserved"]
    grantId: str
    nowEpoch: int


@dataclass(frozen=True)
class OfflineProbeSettledPayload(object):
    """OfflineProbeSettledPayload"""

    attemptId: str
    eventType: Literal["OfflineProbeSettled"]
    evidenceDigest: Optional[str]
    grantExpiredAtSettlement: bool
    grantId: str
    grantStateAtSettlement: str
    grantVersionAtSettlement: int
    nowEpoch: int
    outcome: str
    reason: str
    reportedCostUnits: Optional[int]
    reportedTokens: Optional[int]
    recovered: Optional[bool] = None


@dataclass(frozen=True)
class OfflineProbeStartedPayload(object):
    """OfflineProbeStartedPayload"""

    attemptId: str
    eventType: Literal["OfflineProbeStarted"]
    grantId: str
    nowEpoch: int
    requestDigest: Digest
    streamMode: Optional[str] = None


@dataclass(frozen=True)
class OfflineProbeWireChunkPayload(object):
    """OfflineProbeWireChunkPayload"""

    attemptId: str
    dataBase64: str
    eventType: Literal["OfflineProbeWireChunk"]
    grantId: str
    nowEpoch: int
    sequence: int


@dataclass(frozen=True)
class PolicyEvaluatedPayload(object):
    """PolicyEvaluatedPayload"""

    eventType: Literal["PolicyEvaluated"]
    policyDecision: PolicyDecision


@dataclass(frozen=True)
class PromptProposalCancelledPayload(object):
    """PromptProposalCancelledPayload"""

    cancellation: PromptProposalCancellation
    eventType: Literal["PromptProposalCancelled"]


@dataclass(frozen=True)
class PromptProposalCreatedPayload(object):
    """PromptProposalCreatedPayload"""

    eventType: Literal["PromptProposalCreated"]
    proposal: PromptProposalSnapshot


@dataclass(frozen=True)
class PromptProposalRevisedPayload(object):
    """PromptProposalRevisedPayload"""

    eventType: Literal["PromptProposalRevised"]
    revision: PromptProposalRevision


@dataclass(frozen=True)
class ReplayForkCreatedPayload(object):
    """ReplayForkCreatedPayload"""

    eventType: Literal["ReplayForkCreated"]
    fork: ReplayForkState


@dataclass(frozen=True)
class SandboxLeaseReservedPayload(object):
    """SandboxLeaseReservedPayload"""

    eventType: Literal["SandboxLeaseReserved"]
    lease: SandboxLease


@dataclass(frozen=True)
class SandboxLeaseTransitionedPayload(object):
    """SandboxLeaseTransitionedPayload"""

    eventType: Literal["SandboxLeaseTransitioned"]
    fromState: SandboxLeaseState
    lease: SandboxLease
    sandboxLeaseId: Identifier
    toState: SandboxLeaseState


@dataclass(frozen=True)
class SkillCandidateCreatedPayload(object):
    """SkillCandidateCreatedPayload"""

    candidate: SkillCandidate
    eventType: Literal["SkillCandidateCreated"]


@dataclass(frozen=True)
class SkillCandidateTransitionedPayload(object):
    """SkillCandidateTransitionedPayload"""

    actor: ActorRef
    eventType: Literal["SkillCandidateTransitioned"]
    fromState: SkillLifecycleState
    skillId: Identifier
    toState: SkillLifecycleState
    reason: Optional[str] = None


@dataclass(frozen=True)
class TaskCreatedPayload(object):
    """TaskCreatedPayload"""

    eventType: Literal["TaskCreated"]
    task: TaskNode


@dataclass(frozen=True)
class TaskResultSubmittedPayload(object):
    """TaskResultSubmittedPayload"""

    eventType: Literal["TaskResultSubmitted"]
    resultRef: str
    taskId: Identifier
    toState: TaskState


@dataclass(frozen=True)
class TaskTransitionedPayload(object):
    """TaskTransitionedPayload"""

    eventType: Literal["TaskTransitioned"]
    fromState: TaskState
    reason: str
    taskId: Identifier
    toState: TaskState


@dataclass(frozen=True)
class ToolExecutionAdmittedPayload(object):
    """ToolExecutionAdmittedPayload"""

    eventType: Literal["ToolExecutionAdmitted"]
    execution: ToolExecution


@dataclass(frozen=True)
class ToolExecutionDispatchingPayload(object):
    """ToolExecutionDispatchingPayload"""

    eventType: Literal["ToolExecutionDispatching"]
    execution: ToolExecution


@dataclass(frozen=True)
class ToolExecutionEffectObservedPayload(object):
    """ToolExecutionEffectObservedPayload"""

    eventType: Literal["ToolExecutionEffectObserved"]
    execution: ToolExecution


@dataclass(frozen=True)
class ToolExecutionPreparedPayload(object):
    """ToolExecutionPreparedPayload"""

    eventType: Literal["ToolExecutionPrepared"]
    execution: ToolExecution


@dataclass(frozen=True)
class ToolExecutionSettlingPayload(object):
    """ToolExecutionSettlingPayload"""

    eventType: Literal["ToolExecutionSettling"]
    execution: ToolExecution


@dataclass(frozen=True)
class ToolExecutionTerminatedPayload(object):
    """ToolExecutionTerminatedPayload"""

    eventType: Literal["ToolExecutionTerminated"]
    execution: ToolExecution


# discriminated on 'eventType'
EventPayload = Union[ManifestPhaseArtifactShapeObservedPayload, ManifestPhaseValidationObservedPayload, ManifestPhaseArtifactSettledPayload, ManifestPhasePromptPreparedPayload, ManifestPhaseReservationReleasedPayload, ManifestPhaseRowStoppedPayload, ManifestPhaseOmittedPayload, ManifestPhaseClosedPayload, ManifestPhaseWireChunkPayload, ManifestPhaseWireClosedPayload, ManifestPhaseRecordLookupStartedPayload, ManifestPhaseRecordLookupObservedPayload, ManifestPhaseRecordWaitExpiredPayload, ManifestPhaseLateRecordLookupStartedPayload, ManifestPhaseLateRecordLookupObservedPayload, ManifestPhaseLateRecordLookupAbandonedPayload, ManifestPhaseAttachedPayload, ManifestPhaseReservedPayload, ManifestPhaseHTTPHeadObservedPayload, ManifestPhaseStartedPayload, ManifestPhaseRecoveredPayload, ManifestPhasePausedPayload, OfflineProbeAccountOpenedPayload, OfflineProbeAccountReopenedPayload, OfflineProbePhaseAttachedPayload, OfflineProbeReservedPayload, OfflineProbeStartedPayload, OfflineProbeWireChunkPayload, OfflineProbeHTTPObservationPayload, OfflineProbeSettledPayload, OfflineProbePausedPayload, MissionCreatedPayload, PolicyEvaluatedPayload, MissionStateChangedPayload, CheckpointCreatedPayload, MissionResumedPayload, TaskCreatedPayload, TaskTransitionedPayload, TaskResultSubmittedPayload, CapabilityGrantedPayload, CapabilityLeaseActivatedPayload, CapabilityUseReservedPayload, CapabilityUseFinalizedPayload, CapabilityReservationReconciledPayload, CapabilityGrantRevokedPayload, CapabilityLeaseRevokedPayload, DriverRunCreatedPayload, DriverRunStateChangedPayload, DriverRunDispatchBoundaryRecordedPayload, ClaimCreatedPayload, EvidenceRecordedPayload, ClaimVerifiedPayload, ClaimGuardDecidedPayload, HumanApprovalRequestedPayload, HumanApprovalDecidedPayload, HumanApprovalRevokedPayload, HumanApprovalConsumedPayload, HumanApprovalConsumedForCapabilityPayload, ArtifactPromotionPreparedPayload, ArtifactPromotionAuthorizedPayload, ArtifactPromotionAdoptedPayload, ArtifactPromotionDiscardedPayload, CohortCreatedPayload, CohortSnapshotPersistedPayload, CohortSteeredPayload, CouncilAdmittedPayload, CouncilAnalysisRecordedPayload, ReplayForkCreatedPayload, ToolExecutionPreparedPayload, ToolExecutionAdmittedPayload, ToolExecutionDispatchingPayload, ToolExecutionEffectObservedPayload, ToolExecutionSettlingPayload, ToolExecutionTerminatedPayload, PromptProposalCreatedPayload, PromptProposalRevisedPayload, PromptProposalCancelledPayload, BotRegisteredPayload, CognitiveCandidateProposedPayload, CognitiveCandidateDecidedPayload, SkillCandidateCreatedPayload, SkillCandidateTransitionedPayload, LabBoardItemCreatedPayload, LabBoardItemTransitionedPayload, DelegateAssignedPayload, DelegateAssignmentTransitionedPayload, CloudflareResourceAdoptionApprovalConsumedPayload, CloudflareResourceBindingCreatedPayload, SandboxLeaseReservedPayload, SandboxLeaseTransitionedPayload, MeetingLedgerBoundPayload, MeetingConvenedPayload, MeetingJoinedPayload, MeetingContributionRecordedPayload, MeetingEndedPayload]


class EventType(str, Enum):
    """Closed set of authoritative event types. A driver-supplied name is not a member and is rejected by the store (ADR-0110)."""

    MISSIONCREATED = "MissionCreated"
    POLICYEVALUATED = "PolicyEvaluated"
    MISSIONSTATECHANGED = "MissionStateChanged"
    CHECKPOINTCREATED = "CheckpointCreated"
    MISSIONRESUMED = "MissionResumed"
    TASKCREATED = "TaskCreated"
    TASKTRANSITIONED = "TaskTransitioned"
    TASKRESULTSUBMITTED = "TaskResultSubmitted"
    CAPABILITYGRANTED = "CapabilityGranted"
    CAPABILITYLEASEACTIVATED = "CapabilityLeaseActivated"
    CAPABILITYUSERESERVED = "CapabilityUseReserved"
    CAPABILITYUSEFINALIZED = "CapabilityUseFinalized"
    CAPABILITYRESERVATIONRECONCILED = "CapabilityReservationReconciled"
    CAPABILITYGRANTREVOKED = "CapabilityGrantRevoked"
    CAPABILITYLEASEREVOKED = "CapabilityLeaseRevoked"
    DRIVERRUNCREATED = "DriverRunCreated"
    DRIVERRUNSTATECHANGED = "DriverRunStateChanged"
    DRIVERRUNDISPATCHBOUNDARYRECORDED = "DriverRunDispatchBoundaryRecorded"
    CLAIMCREATED = "ClaimCreated"
    EVIDENCERECORDED = "EvidenceRecorded"
    CLAIMVERIFIED = "ClaimVerified"
    CLAIMGUARDDECIDED = "ClaimGuardDecided"
    HUMANAPPROVALREQUESTED = "HumanApprovalRequested"
    HUMANAPPROVALDECIDED = "HumanApprovalDecided"
    HUMANAPPROVALREVOKED = "HumanApprovalRevoked"
    HUMANAPPROVALCONSUMED = "HumanApprovalConsumed"
    HUMANAPPROVALCONSUMEDFORCAPABILITY = "HumanApprovalConsumedForCapability"
    PROMPTPROPOSALCREATED = "PromptProposalCreated"
    PROMPTPROPOSALREVISED = "PromptProposalRevised"
    PROMPTPROPOSALCANCELLED = "PromptProposalCancelled"
    ARTIFACTPROMOTIONPREPARED = "ArtifactPromotionPrepared"
    ARTIFACTPROMOTIONAUTHORIZED = "ArtifactPromotionAuthorized"
    ARTIFACTPROMOTIONADOPTED = "ArtifactPromotionAdopted"
    ARTIFACTPROMOTIONDISCARDED = "ArtifactPromotionDiscarded"
    COHORTCREATED = "CohortCreated"
    COHORTSNAPSHOTPERSISTED = "CohortSnapshotPersisted"
    COHORTSTEERED = "CohortSteered"
    COUNCILADMITTED = "CouncilAdmitted"
    COUNCILANALYSISRECORDED = "CouncilAnalysisRecorded"
    REPLAYFORKCREATED = "ReplayForkCreated"
    TOOLEXECUTIONPREPARED = "ToolExecutionPrepared"
    TOOLEXECUTIONADMITTED = "ToolExecutionAdmitted"
    TOOLEXECUTIONDISPATCHING = "ToolExecutionDispatching"
    TOOLEXECUTIONEFFECTOBSERVED = "ToolExecutionEffectObserved"
    TOOLEXECUTIONSETTLING = "ToolExecutionSettling"
    TOOLEXECUTIONTERMINATED = "ToolExecutionTerminated"
    BOTREGISTERED = "BotRegistered"
    COGNITIVECANDIDATEPROPOSED = "CognitiveCandidateProposed"
    COGNITIVECANDIDATEDECIDED = "CognitiveCandidateDecided"
    SKILLCANDIDATECREATED = "SkillCandidateCreated"
    SKILLCANDIDATETRANSITIONED = "SkillCandidateTransitioned"
    LABBOARDITEMCREATED = "LabBoardItemCreated"
    LABBOARDITEMTRANSITIONED = "LabBoardItemTransitioned"
    DELEGATEASSIGNED = "DelegateAssigned"
    DELEGATEASSIGNMENTTRANSITIONED = "DelegateAssignmentTransitioned"
    CLOUDFLARERESOURCEADOPTIONAPPROVALCONSUMED = "CloudflareResourceAdoptionApprovalConsumed"
    CLOUDFLARERESOURCEBINDINGCREATED = "CloudflareResourceBindingCreated"
    SANDBOXLEASERESERVED = "SandboxLeaseReserved"
    SANDBOXLEASETRANSITIONED = "SandboxLeaseTransitioned"
    MEETINGLEDGERBOUND = "MeetingLedgerBound"
    MEETINGCONVENED = "MeetingConvened"
    MEETINGJOINED = "MeetingJoined"
    MEETINGCONTRIBUTIONRECORDED = "MeetingContributionRecorded"
    MEETINGENDED = "MeetingEnded"
    OFFLINEPROBEACCOUNTOPENED = "OfflineProbeAccountOpened"
    OFFLINEPROBEACCOUNTREOPENED = "OfflineProbeAccountReopened"
    OFFLINEPROBEPHASEATTACHED = "OfflineProbePhaseAttached"
    OFFLINEPROBERESERVED = "OfflineProbeReserved"
    OFFLINEPROBESTARTED = "OfflineProbeStarted"
    OFFLINEPROBEWIRECHUNK = "OfflineProbeWireChunk"
    OFFLINEPROBEHTTPOBSERVATION = "OfflineProbeHTTPObservation"
    OFFLINEPROBESETTLED = "OfflineProbeSettled"
    OFFLINEPROBEPAUSED = "OfflineProbePaused"
    MANIFESTPHASEATTACHED = "ManifestPhaseAttached"
    MANIFESTPHASERESERVED = "ManifestPhaseReserved"
    MANIFESTPHASESTARTED = "ManifestPhaseStarted"
    MANIFESTPHASERECOVERED = "ManifestPhaseRecovered"
    MANIFESTPHASEPAUSED = "ManifestPhasePaused"
    MANIFESTPHASEWIRECHUNK = "ManifestPhaseWireChunk"
    MANIFESTPHASEWIRECLOSED = "ManifestPhaseWireClosed"
    MANIFESTPHASEHTTPHEADOBSERVED = "ManifestPhaseHTTPHeadObserved"
    MANIFESTPHASERECORDLOOKUPSTARTED = "ManifestPhaseRecordLookupStarted"
    MANIFESTPHASERECORDLOOKUPOBSERVED = "ManifestPhaseRecordLookupObserved"
    MANIFESTPHASERECORDWAITEXPIRED = "ManifestPhaseRecordWaitExpired"
    MANIFESTPHASELATERECORDLOOKUPSTARTED = "ManifestPhaseLateRecordLookupStarted"
    MANIFESTPHASELATERECORDLOOKUPOBSERVED = "ManifestPhaseLateRecordLookupObserved"
    MANIFESTPHASELATERECORDLOOKUPABANDONED = "ManifestPhaseLateRecordLookupAbandoned"
    MANIFESTPHASEARTIFACTSHAPEOBSERVED = "ManifestPhaseArtifactShapeObserved"
    MANIFESTPHASEVALIDATIONOBSERVED = "ManifestPhaseValidationObserved"
    MANIFESTPHASEPROMPTPREPARED = "ManifestPhasePromptPrepared"
    MANIFESTPHASEARTIFACTSETTLED = "ManifestPhaseArtifactSettled"
    MANIFESTPHASEROWSTOPPED = "ManifestPhaseRowStopped"
    MANIFESTPHASEOMITTED = "ManifestPhaseOmitted"
    MANIFESTPHASECLOSED = "ManifestPhaseClosed"
    MANIFESTPHASERESERVATIONRELEASED = "ManifestPhaseReservationReleased"


@dataclass(frozen=True)
class MeetingArenaSubject(object):
    """MeetingArenaSubject"""

    arenaCoreCommit: str
    campaignId: str
    campaignProfileSha256: str
    integrationContractSha256: str
    kind: Any
    revision: int
    roundConfigSha256: str
    roundId: str


@dataclass(frozen=True)
class MeetingCouncilSubject(object):
    """MeetingCouncilSubject"""

    councilDigest: str
    councilId: str
    kind: Any
    revision: int


# discriminated on 'kind'
MeetingSubject = Union[MeetingCouncilSubject, MeetingArenaSubject]


@dataclass(frozen=True)
class ArtifactHashEvidence(object):
    """ArtifactHashEvidence"""

    artifactDigest: Digest
    artifactPath: str
    kind: Literal["artifact_hash"]


@dataclass(frozen=True)
class CommandExitEvidence(object):
    """CommandExitEvidence"""

    command: str
    exitCode: int
    kind: Literal["command_exit"]
    outputDigest: Digest


@dataclass(frozen=True)
class DriverClaimProposal(object):
    """UNTRUSTED Family B type. Can only enter CAPT as an UNVERIFIED ClaimRecord; promotion requires an independent VerificationResult (ADR-0110)."""

    observedBy: Identifier
    proposalId: Identifier
    proposedAt: Timestamp
    schemaVersion: SchemaVersion
    statement: str
    trust: Literal["untrusted"]
    workOrderId: Identifier


@dataclass(frozen=True)
class DriverObservation(object):
    """UNTRUSTED Family B type (ADR-0110). Deliberately has no streamId/streamVersion/eventType, so it cannot be appended to the ledger. Do not merge with EvidenceRecord."""

    observationId: Identifier
    observedAt: Timestamp
    observedBy: Identifier
    schemaVersion: SchemaVersion
    summary: str
    trust: Literal["untrusted"]
    workOrderId: Identifier


@dataclass(frozen=True)
class HumanAttestationEvidence(object):
    """HumanAttestationEvidence"""

    attestedBy: ActorRef
    kind: Literal["human_attestation"]
    statement: str


@dataclass(frozen=True)
class SchemaValidationEvidence(object):
    """SchemaValidationEvidence"""

    kind: Literal["schema_validation"]
    schemaId: str
    valid: bool


@dataclass(frozen=True)
class StateAssertionEvidence(object):
    """StateAssertionEvidence"""

    kind: Literal["state_assertion"]
    stateDigest: Digest
    streamId: StreamId
    streamVersion: AggregateVersion


# discriminated on 'kind'
EvidenceKind = Union[ArtifactHashEvidence, CommandExitEvidence, SchemaValidationEvidence, StateAssertionEvidence, HumanAttestationEvidence]


@dataclass(frozen=True)
class EvidenceRecord(object):
    """Authoritative record. CAPT-constructed only. A driver observation must be converted through validation (ADR-0110); provenance is preserved in sourceObservationId without transferring authority."""

    collectedAt: Timestamp
    collectedBy: ActorRef
    evidence: EvidenceKind
    evidenceId: Identifier
    missionId: Identifier
    schemaVersion: SchemaVersion
    trust: Literal["capt_authoritative"]
    sourceObservationId: Optional[Identifier] = None
    taskId: Optional[Identifier] = None


@dataclass(frozen=True)
class ApprovalRequiredConstraint(object):
    """ApprovalRequiredConstraint"""

    approverRole: str
    constraintId: Identifier
    kind: Literal["approval_required"]
    origin: ConstraintOrigin


@dataclass(frozen=True)
class BudgetConstraint(object):
    """BudgetConstraint"""

    budget: Budget
    constraintId: Identifier
    kind: Literal["budget"]
    origin: ConstraintOrigin


@dataclass(frozen=True)
class ForbiddenOperationConstraint(object):
    """ForbiddenOperationConstraint"""

    constraintId: Identifier
    kind: Literal["forbidden_operation"]
    operations: List[str]
    origin: ConstraintOrigin


@dataclass(frozen=True)
class ResourceBoundaryConstraint(object):
    """ResourceBoundaryConstraint"""

    constraintId: Identifier
    kind: Literal["resource_boundary"]
    origin: ConstraintOrigin
    scope: ResourceScope


# discriminated on 'kind'
Constraint = Union[ForbiddenOperationConstraint, ResourceBoundaryConstraint, BudgetConstraint, ApprovalRequiredConstraint]


class ConstraintOrigin(str, Enum):
    """Provenance of a constraint. 'inferred' constraints carry lower authority and are surfaced separately (spec 7.2)."""

    EXPLICIT_USER = "explicit_user"
    INFERRED = "inferred"
    POLICY_ADDED = "policy_added"


@dataclass(frozen=True)
class MissionSpec(object):
    """Compiled mission. Preserves raw and normalized input plus constraint provenance (spec 7.2)."""

    constraints: List[Constraint]
    createdAt: Timestamp
    missionId: Identifier
    normalizedRequest: str
    objectives: List[Objective]
    rawRequest: str
    schemaVersion: SchemaVersion
    successCriteria: List[SuccessCriterion]
    terminationCriteria: List[TerminationCriterion]
    unresolvedAmbiguities: List[str]
    externalCommitments: List[ExternalCommitment] = field(default_factory=list)
    taskGraphId: Optional[Identifier] = None


class MissionState(str, Enum):
    """MissionState"""

    DRAFT = "draft"
    AUTHORIZED = "authorized"
    EXECUTING = "executing"
    SUSPENDED = "suspended"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class Objective(object):
    """Objective"""

    objectiveId: Identifier
    priority: int
    statement: str


@dataclass(frozen=True)
class SuccessCriterion(object):
    """SuccessCriterion"""

    criterionId: Identifier
    requiresVerification: bool
    statement: str


@dataclass(frozen=True)
class TerminationCriterion(object):
    """TerminationCriterion"""

    criterionId: Identifier
    statement: str
    terminalState: str


@dataclass(frozen=True)
class PolicyDecision(object):
    """Binds authority to the exact policy version that produced it (ledger Finding I). A CapabilityGrant without a PolicyDecision reference is invalid."""

    decidedAt: Timestamp
    decidedBy: ActorRef
    effect: PolicyEffect
    policyBundleDigest: Digest
    policyDecisionId: Identifier
    rationale: str
    requestedOperations: List[str]
    requestedScope: ResourceScope
    schemaVersion: SchemaVersion
    subject: ActorRef
    conditions: List[GrantCondition] = field(default_factory=list)
    externalCommitments: List[ExternalCommitment] = field(default_factory=list)
    missionId: Optional[Identifier] = None
    taskId: Optional[Identifier] = None


class PolicyEffect(str, Enum):
    """PolicyEffect"""

    ALLOW = "allow"
    DENY = "deny"
    ALLOW_WITH_CONDITIONS = "allow_with_conditions"
    ESCALATE = "escalate"


@dataclass(frozen=True)
class PromptCapabilityRequest(object):
    """A proposed capability envelope. RuntimeService and human approval remain the sole admission authorities."""

    capability: str
    rationale: str
    resource: str


class PromptCompilationStatus(str, Enum):
    """PromptCompilationStatus"""

    READY_FOR_APPROVAL = "ready_for_approval"
    CLARIFICATION_REQUIRED = "clarification_required"
    COMPILER_UNAVAILABLE = "compiler_unavailable"


class PromptMode(str, Enum):
    """PromptMode"""

    NORMAL = "normal"
    SOFTWARE_DEVELOPMENT = "software-development"


@dataclass(frozen=True)
class PromptProposalCancellation(object):
    """PromptProposalCancellation"""

    proposalId: Identifier
    reason: str


@dataclass(frozen=True)
class PromptProposalRevision(object):
    """PromptProposalRevision"""

    capabilityRequests: List[PromptCapabilityRequest]
    proposedPrompt: str
    stageChain: List[PromptStageName]
    stageRecords: List[PromptStageRecord]
    verificationContract: PromptVerificationContract
    effectiveContextBudget: Optional[int] = None
    model: Optional[str] = None
    provider: Optional[str] = None
    reasoningEffort: Optional[str] = None
    requestedContextBudget: Optional[int] = None


@dataclass(frozen=True)
class PromptProposalSnapshot(object):
    """Durable prompt proposal state. It is distinct from, and cannot authorize, a HumanApproval stream."""

    capabilityRequests: List[PromptCapabilityRequest]
    effectiveContextBudget: int
    mode: PromptMode
    model: Optional[str]
    originalPrompt: str
    originalPromptDigest: Digest
    proposalId: Identifier
    proposedPrompt: str
    proposedPromptDigest: Digest
    provider: Optional[str]
    requestedContextBudget: int
    revision: int
    stageChain: List[PromptStageName]
    stageRecords: List[PromptStageRecord]
    state: PromptProposalState
    targetRoot: str
    verificationContract: PromptVerificationContract
    cancelReason: Optional[str] = None
    compilationStatus: Optional[PromptCompilationStatus] = None
    rationale: Optional[str] = None
    reasoningEffort: Optional[str] = None
    unresolvedQuestions: List[str] = field(default_factory=list)


class PromptProposalState(str, Enum):
    """PromptProposalState"""

    ACTIVE = "active"
    CANCELLED = "cancelled"


class PromptStageName(str, Enum):
    """PromptStageName"""

    OMNI = "OMNI"
    META = "META"
    FORGE = "FORGE"
    SIGMA = "SIGMA"


@dataclass(frozen=True)
class PromptStageRecord(object):
    """Advisory output from one bounded prompt-compilation stage; it has no execution or approval authority."""

    acceptanceCriteriaAdded: List[str]
    assumptions: List[str]
    confidence: float
    constraintsAdded: List[str]
    limitations: List[str]
    proposedPromptDigest: Digest
    provenanceDigest: Digest
    rationale: str
    stage: PromptStageName
    unresolvedQuestions: List[str]
    version: str
    endpointClass: Optional[str] = None
    executionEnabled: Optional[bool] = None
    inputDigest: Optional[Digest] = None
    model: Optional[str] = None
    provider: Optional[str] = None


@dataclass(frozen=True)
class PromptVerificationContract(object):
    """PromptVerificationContract"""

    acceptanceCriteria: List[str]
    buildCommands: List[str] = field(default_factory=list)
    runCommands: List[str] = field(default_factory=list)
    testCommands: List[str] = field(default_factory=list)


@dataclass(frozen=True)
class ReplayForkIntent(object):
    """High-level human request to create a new draft mission bound to an exact historical replay position. RuntimeService builds the MissionSpec; transport/UI may not fabricate aggregate state."""

    forkId: Identifier
    missionIntent: OperatorMissionIntent
    reason: str
    schemaVersion: SchemaVersion
    sourceSequence: int


@dataclass(frozen=True)
class ReplayForkState(object):
    """Durable provenance binding for a new governed continuation. Historical authority is never reactivated by this record."""

    createdAt: Timestamp
    createdBy: ActorRef
    forkId: Identifier
    historicalAuthorityReactivated: bool
    newMissionId: Identifier
    reason: str
    sourceChainDigest: Digest
    sourceEventId: Optional[str]
    sourceSequence: int
    sourceStateDigest: Digest
    state: Literal["created"]


SandboxDockerObjectId = str


@dataclass(frozen=True)
class SandboxLease(object):
    """Resource lifetime facts only; grants no capability authority. Identity fields are immutable once bound. Optional external identities are absent until observed. TTL default is 1800 seconds; callers materialize the profile-approved value. sideEffectIdentity is the canonical lifecycle identity digest."""

    createdAt: Timestamp
    creationToolExecutionId: Identifier
    daemonIdentityDigest: Digest
    dockerEndpoint: str
    executionContextId: Identifier
    expiresAt: Timestamp
    filesystemScopeDigest: Digest
    imageId: Digest
    networkPolicyDigest: Digest
    operatorId: Identifier
    persistentEntrypointDigest: Digest
    profileDigest: Digest
    profileId: Identifier
    sandboxLeaseId: Identifier
    schemaVersion: SchemaVersion
    securityProfileDigest: Digest
    sessionId: Identifier
    state: SandboxLeaseState
    ttlSeconds: int
    closeReason: Optional[str] = None
    closedAt: Optional[Timestamp] = None
    closureReceiptDigest: Optional[Digest] = None
    containerId: Optional[SandboxDockerObjectId] = None
    creationAttestationDigest: Optional[Digest] = None
    guardianContainerId: Optional[SandboxDockerObjectId] = None
    guardianImageId: Optional[Digest] = None
    lastReconciledAt: Optional[Timestamp] = None
    networkId: Optional[SandboxDockerObjectId] = None
    networkName: Optional[str] = None
    reconciliationEvidenceDigest: Optional[Digest] = None
    reconciliationReason: Optional[str] = None
    sideEffectIdentity: Optional[Digest] = None
    updatedAt: Optional[Timestamp] = None


class SandboxLeaseState(str, Enum):
    """SandboxLeaseState"""

    RESERVED = "reserved"
    CREATED = "created"
    RUNNING = "running"
    CLOSING = "closing"
    CLOSED = "closed"
    INDETERMINATE = "indeterminate"


class DependencyCondition(str, Enum):
    """Spec 8: 'parallel' is NOT an edge type. Parallelism emerges when predecessor conditions are simultaneously satisfied."""

    COMPLETED = "completed"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    VERIFIED = "verified"
    APPROVED = "approved"


@dataclass(frozen=True)
class TaskDependency(object):
    """TaskDependency"""

    condition: DependencyCondition
    dependencyId: Identifier
    predecessorTaskId: Identifier
    successorTaskId: Identifier


@dataclass(frozen=True)
class TaskGraph(object):
    """TaskGraph"""

    dependencies: List[TaskDependency]
    missionId: Identifier
    nodes: List[TaskNode]
    schemaVersion: SchemaVersion
    taskGraphId: Identifier


@dataclass(frozen=True)
class TaskNode(object):
    """TaskNode"""

    attempt: int
    capabilityRequirements: List[CapabilityRequirement]
    consequential: bool
    maxAttempts: int
    missionId: Identifier
    state: TaskState
    taskId: Identifier
    title: str
    assignedDriverId: Optional[Identifier] = None
    recoveryState: Optional[TaskRecoveryState] = None


class TaskRecoveryState(str, Enum):
    """TaskRecoveryState"""

    NONE = "none"
    AWAITING_RECONCILIATION = "awaiting_reconciliation"
    RECONCILED = "reconciled"
    ABANDONED = "abandoned"


class TaskState(str, Enum):
    """Closed task lifecycle. Terminal states are succeeded, failed, cancelled (ADR-0103)."""

    PENDING = "pending"
    READY = "ready"
    ASSIGNED = "assigned"
    RUNNING = "running"
    SUSPENDED = "suspended"
    AWAITING_VERIFICATION = "awaiting_verification"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class BooleanArgument(object):
    """BooleanArgument"""

    kind: Literal["boolean"]
    name: str
    value: bool


@dataclass(frozen=True)
class EffectIntent(object):
    """EffectIntent"""

    approvalRefs: List[Identifier]
    atomicDomain: str
    basisVersion: str
    coordinationMode: str
    effectIntentId: Identifier
    expiresAt: Timestamp
    grantId: Optional[Identifier]
    idempotencyKey: Identifier
    intentDigest: Digest
    leaseId: Optional[Identifier]
    operation: str
    payloadDigest: Digest
    principalId: Identifier
    receiptSpec: EffectReceiptSpec
    reconciliationStrategy: str
    reversalHandle: Optional[str]
    rollbackStrategy: str
    schemaVersion: SchemaVersion
    targetIdentity: str


@dataclass(frozen=True)
class EffectReceiptSpec(object):
    """EffectReceiptSpec"""

    expectedPostStateDigest: Digest
    locator: str
    receiptKind: str
    targetLocal: bool


@dataclass(frozen=True)
class IntegerArgument(object):
    """IntegerArgument"""

    kind: Literal["integer"]
    name: str
    value: int


@dataclass(frozen=True)
class PathArgument(object):
    """PathArgument"""

    kind: Literal["path"]
    name: str
    value: str


@dataclass(frozen=True)
class StringArgument(object):
    """StringArgument"""

    kind: Literal["string"]
    name: str
    value: str


class TerminalBackendId(str, Enum):
    """TerminalBackendId"""

    LOCAL = "local"
    SSH = "ssh"
    DOCKER = "docker"
    CLOUDFLARE = "cloudflare"
    INVERSION_SANDBOX = "inversion_sandbox"


# discriminated on 'kind'
ToolArgument = Union[StringArgument, IntegerArgument, BooleanArgument, PathArgument]


@dataclass(frozen=True)
class ToolDescriptor(object):
    """ToolDescriptor"""

    artifactOutputs: List[str]
    displayName: str
    family: str
    idempotencySupport: str
    operationEffects: List[ToolOperationEffect]
    operations: List[str]
    platforms: List[str]
    requiredCapabilities: List[str]
    schemaVersion: SchemaVersion
    supportsCancellation: bool
    supportsTimeout: bool
    terminalBackends: List[TerminalBackendId]
    toolId: Identifier
    worldReceiptOperations: List[str] = field(default_factory=list)


class ToolDispatchBoundary(str, Enum):
    """ToolDispatchBoundary"""

    NOT_STARTED = "not_started"
    STARTED = "started"
    EFFECT_OBSERVED = "effect_observed"
    RESPONSE_COMPLETED = "response_completed"


class ToolEffectClass(str, Enum):
    """ToolEffectClass"""

    PURE_READ_ONLY = "pure_read_only"
    EPHEMERAL_EXTERNAL = "ephemeral_external"
    DURABLE_LOCAL = "durable_local"
    DURABLE_REMOTE = "durable_remote"
    RESOURCE_CREATION = "resource_creation"


@dataclass(frozen=True)
class ToolExecution(object):
    """Durable broker-owned execution state. Adapter output is evidence, not verification authority."""

    adapterId: Identifier
    backendId: Optional[TerminalBackendId]
    consequential: bool
    descriptorDigest: Digest
    dispatchBoundary: ToolDispatchBoundary
    effectClass: ToolEffectClass
    grantId: Optional[Identifier]
    leaseId: Optional[Identifier]
    operation: str
    operationFingerprint: Digest
    operatorId: Identifier
    preparedAt: Timestamp
    reconciliationReason: Optional[str]
    reservationId: Optional[Identifier]
    result: Optional[ToolResult]
    resultDigest: Optional[Digest]
    schemaVersion: SchemaVersion
    sessionId: Identifier
    settlementStatus: ToolSettlementStatus
    sideEffectIdentity: Optional[str]
    state: ToolExecutionState
    toolExecutionId: Identifier
    toolId: Identifier
    toolRequestId: Identifier
    updatedAt: Timestamp
    effectIntent: Optional[EffectIntent] = None
    worldReceipt: Optional[WorldReceipt] = None


class ToolExecutionState(str, Enum):
    """ToolExecutionState"""

    PREPARED = "prepared"
    ADMITTED = "admitted"
    DISPATCHING = "dispatching"
    EFFECT_OBSERVED = "effect_observed"
    SETTLING = "settling"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INDETERMINATE = "indeterminate"


@dataclass(frozen=True)
class ToolOperationEffect(object):
    """ToolOperationEffect"""

    effectClass: ToolEffectClass
    operation: str


@dataclass(frozen=True)
class ToolReadiness(object):
    """ToolReadiness"""

    checkedAt: Timestamp
    reason: str
    schemaVersion: SchemaVersion
    status: ToolReadinessStatus
    toolId: Identifier


class ToolReadinessStatus(str, Enum):
    """ToolReadinessStatus"""

    AVAILABLE = "available"
    DEGRADED = "degraded"
    UNAVAILABLE = "unavailable"
    UNVERIFIED = "unverified"


@dataclass(frozen=True)
class ToolRequest(object):
    """leaseId is REQUIRED for a consequential request: no side effect without a lease (invariant 7)."""

    arguments: List[ToolArgument]
    consequential: bool
    idempotencyKey: Identifier
    operation: str
    operationFingerprint: Digest
    replayPolicy: ReplayPolicy
    requestedAt: Timestamp
    schemaVersion: SchemaVersion
    toolId: Identifier
    toolRequestId: Identifier
    backendId: Optional[TerminalBackendId] = None
    filesystemScope: Optional[str] = None
    grantId: Optional[Identifier] = None
    leaseId: Optional[Identifier] = None
    reservationId: Optional[Identifier] = None
    targetIdentity: Optional[str] = None


@dataclass(frozen=True)
class ToolResult(object):
    """ToolResult"""

    completedAt: Timestamp
    output: List[ToolArgument]
    schemaVersion: SchemaVersion
    status: ToolResultStatus
    toolRequestId: Identifier
    toolResultId: Identifier
    error: Optional[ErrorEnvelope] = None
    exitCode: Optional[int] = None
    outputDigest: Optional[Digest] = None
    sideEffectIdentity: Optional[str] = None


class ToolResultStatus(str, Enum):
    """ToolResultStatus"""

    SUCCEEDED = "succeeded"
    FAILED = "failed"
    INDETERMINATE = "indeterminate"
    DENIED = "denied"


class ToolSettlementStatus(str, Enum):
    """ToolSettlementStatus"""

    NOT_SETTLED = "not_settled"
    SETTLING = "settling"
    SETTLED = "settled"
    RECONCILIATION_REQUIRED = "reconciliation_required"


@dataclass(frozen=True)
class WorldReceipt(object):
    """WorldReceipt"""

    commitState: str
    effectIntentId: Identifier
    intentDigest: Digest
    observedStateDigest: Digest
    receiptId: Identifier
    receiptKind: str
    receiptLocator: str
    reversalHandle: Optional[str]
    schemaVersion: SchemaVersion
    targetIdentity: str
    verifiedAt: Timestamp


@dataclass(frozen=True)
class ArtifactAdoptionReceipt(object):
    """Mechanical receipt from an already-authorized artifact adoption step; not authorization itself."""

    atomicReplace: bool
    contentDigest: Digest
    destinationPath: UpgradeAbsolutePath
    operation: str


@dataclass(frozen=True)
class ArtifactPromotionState(object):
    """Authoritative source/destination/digest-bound promotion transaction. ClaimGuard does not own this state machine."""

    adoptedAt: Optional[Timestamp]
    adoptionReceipt: Optional[ArtifactAdoptionReceipt]
    authorizedAt: Optional[Timestamp]
    authorizedBy: Optional[Identifier]
    candidateId: Identifier
    claimId: Identifier
    contentDigest: Digest
    destinationPath: UpgradeAbsolutePath
    discardReason: Optional[str]
    discardedAt: Optional[Timestamp]
    evidenceId: Identifier
    preparedAt: Timestamp
    promotionId: Identifier
    sourcePath: UpgradeAbsolutePath
    state: str
    verificationId: Identifier
    workspaceId: Identifier


@dataclass(frozen=True)
class CohortContribution(object):
    """Durable structured contribution identity/outcome; raw model token streams are not authoritative Cohort state."""

    contributionId: Identifier
    cursor: int
    epoch: int
    escalation: Optional[CohortEscalationCategory]
    material: bool
    outcome: CohortContributionOutcome
    participant: Identifier
    round: int
    sourceSequences: List[int]


class CohortContributionOutcome(str, Enum):
    """CohortContributionOutcome"""

    CONTRIBUTE = "CONTRIBUTE"
    PASS = "PASS"
    DISSENT = "DISSENT"
    ESCALATE = "ESCALATE"
    REQUEST_EVIDENCE = "REQUEST_EVIDENCE"
    FAILED = "FAILED"
    UNAVAILABLE = "UNAVAILABLE"
    TIMED_OUT = "TIMED_OUT"
    INDETERMINATE = "INDETERMINATE"


class CohortEscalationCategory(str, Enum):
    """CohortEscalationCategory"""

    AUTHORITY_REQUIRED = "AUTHORITY_REQUIRED"
    VALUE_JUDGMENT = "VALUE_JUDGMENT"
    AMBIGUOUS_INTENT = "AMBIGUOUS_INTENT"
    MISSING_EVIDENCE = "MISSING_EVIDENCE"
    IRREVERSIBLE_ACTION = "IRREVERSIBLE_ACTION"
    COST_APPROVAL = "COST_APPROVAL"
    CONFLICT_RESOLUTION = "CONFLICT_RESOLUTION"
    SAFETY_BOUNDARY = "SAFETY_BOUNDARY"


@dataclass(frozen=True)
class CohortSnapshot(object):
    """Authoritative bounded Cohort reconstruction state. Aggregate invariants additionally enforce cursor monotonicity, immutable bindings, and contribution retention."""

    cohortId: Identifier
    contributions: List[CohortContribution]
    epoch: int
    evidenceIds: List[Identifier]
    latestSteer: Optional[CohortSteer]
    missionId: Identifier
    participantCap: int
    participantCursors: Dict[str, Any]
    required: List[Identifier]
    roster: List[Identifier]
    roundCap: int
    rounds: int
    stoppingReason: Optional[CohortStoppingReason]
    taskId: Identifier


@dataclass(frozen=True)
class CohortSteer(object):
    """Durable human steering directive. It changes deliberation epoch but grants no capability."""

    directive: str
    epoch: int
    reason: str
    steeredAt: Timestamp
    steeredBy: Identifier


class CohortStoppingReason(str, Enum):
    """CohortStoppingReason"""

    SILENCE_QUORUM = "SILENCE_QUORUM"
    BOUNDED_INCOMPLETE = "BOUNDED_INCOMPLETE"


UpgradeAbsolutePath = str


@dataclass(frozen=True)
class ContradictedStatus(object):
    """ContradictedStatus"""

    contradictingEvidenceIds: List[Identifier]
    kind: Literal["contradicted"]


@dataclass(frozen=True)
class InconclusiveStatus(object):
    """InconclusiveStatus"""

    kind: Literal["inconclusive"]
    reason: str


@dataclass(frozen=True)
class InferenceStatus(object):
    """InferenceStatus"""

    basis: str
    kind: Literal["inference"]


@dataclass(frozen=True)
class NotTestedStatus(object):
    """NotTestedStatus"""

    kind: Literal["not_tested"]


@dataclass(frozen=True)
class ObservedUnverifiedStatus(object):
    """ObservedUnverifiedStatus"""

    kind: Literal["observed_unverified"]
    reason: str


@dataclass(frozen=True)
class VerificationResult(object):
    """Produced by the verification plane. Verification must not mutate the artifact it verifies (invariant: authority separation)."""

    claimId: Identifier
    schemaVersion: SchemaVersion
    status: VerificationStatus
    strategy: VerificationStrategy
    verificationId: Identifier
    verifiedAt: Timestamp
    verifiedBy: ActorRef


@dataclass(frozen=True)
class VerifiedStatus(object):
    """VerifiedStatus"""

    kind: Literal["verified"]
    supportingEvidenceIds: List[Identifier]


# discriminated on 'kind'
VerificationStatus = Union[VerifiedStatus, ObservedUnverifiedStatus, InferenceStatus, ContradictedStatus, InconclusiveStatus, NotTestedStatus]


class VerificationStrategy(str, Enum):
    """VerificationStrategy"""

    DIRECT_OBSERVATION = "direct_observation"
    DETERMINISTIC_SCHEMA_VALIDATION = "deterministic_schema_validation"
    ARTIFACT_HASHING = "artifact_hashing"
    TEST_EXIT_STATUS = "test_exit_status"
    INVARIANT_CHECK = "invariant_check"
    INDEPENDENT_REPRODUCTION = "independent_reproduction"
    SOURCE_TRIANGULATION = "source_triangulation"
    COUNTERARGUMENT = "counterargument"
    HUMAN_REVIEW = "human_review"
