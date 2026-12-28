"""CAPT runtime aggregates with exclusive state ownership (ADR-0103)."""

from .artifact_promotion import ArtifactPromotionAggregate
from .bot import BotAggregate
from .capability import CapabilityAggregate, scope_contains
from .claim_driver import ClaimAggregate, DriverRunAggregate
from .cloudflare_resource_binding import CloudflareResourceBindingAggregate
from .cognitive_candidate import CognitiveCandidateAggregate
from .cohort_state import CohortAggregate
from .council_state import CouncilAggregate
from .replay_fork import ReplayForkAggregate
from .delegate_assignment import DelegateAssignmentAggregate
from .human_approval import HumanApprovalAggregate
from .lab_board import LabBoardAggregate
from .mission_task import MissionAggregate, TaskAggregate
from .prompt_proposal import PromptProposalAggregate
from .replay_fork import ReplayForkAggregate
from .sandbox_lease import SandboxLeaseAggregate
from .skill_candidate import SkillCandidateAggregate
from .tool_execution import ToolExecutionAggregate
from .offline_probe import OfflineProbeAggregate

ALL_AGGREGATES = (
    MissionAggregate,
    TaskAggregate,
    CapabilityAggregate,
    DriverRunAggregate,
    ClaimAggregate,
    BotAggregate,
    CognitiveCandidateAggregate,
    CloudflareResourceBindingAggregate,
    DelegateAssignmentAggregate,
    SkillCandidateAggregate,
    LabBoardAggregate,
    CohortAggregate,
    CouncilAggregate,
    ReplayForkAggregate,
    HumanApprovalAggregate,
    PromptProposalAggregate,
    ArtifactPromotionAggregate,
    ToolExecutionAggregate,
    SandboxLeaseAggregate,
    OfflineProbeAggregate,
)

__all__ = [
    "ALL_AGGREGATES",
    "ArtifactPromotionAggregate",
    "BotAggregate",
    "CapabilityAggregate",
    "ClaimAggregate",
    "CognitiveCandidateAggregate",
    "CloudflareResourceBindingAggregate",
    "DelegateAssignmentAggregate",
    "CohortAggregate",
    "CouncilAggregate",
    "LabBoardAggregate",
    "ReplayForkAggregate",
    "SkillCandidateAggregate",
    "DriverRunAggregate",
    "HumanApprovalAggregate",
    "MissionAggregate",
    "PromptProposalAggregate",
    "TaskAggregate",
    "ToolExecutionAggregate",
    "SandboxLeaseAggregate",
    "OfflineProbeAggregate",
    "scope_contains",
]