"""Immutable models for governed prompt compilation."""
from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from typing import Any, Mapping, Optional, Tuple

from ..contracts import digest
from ..reasoning import normalize_reasoning_effort


# Compilation statuses (lifecycle, not confidence). Only READY is eligible for
# enhanced ("upgrade") approval; every other status is fail-closed.
STATUS_READY = "ready_for_approval"
STATUS_CLARIFICATION = "clarification_required"
STATUS_UNAVAILABLE = "compiler_unavailable"
STATUS_BLOCKED = "blocked"
STATUS_REFUSED = "refused"
STATUS_DRAFT = "draft_generated"
# capt.passes/1: intent passes are complete and software design was
# requested, but the operator has not yet explicitly enabled FORGE/SIGMA.
STATUS_AWAITING_TOGGLE = "awaiting_software_toggle"
COMPILATION_STATUSES = (
    STATUS_READY, STATUS_CLARIFICATION, STATUS_UNAVAILABLE,
    STATUS_BLOCKED, STATUS_REFUSED, STATUS_DRAFT, STATUS_AWAITING_TOGGLE,
)


class PromptStageName(str, Enum):
    OMNI = "OMNI"
    META = "META"
    FORGE = "FORGE"
    SIGMA = "SIGMA"


_VALID_ENGINES = frozenset({"OFF", "AUTO", *(stage.value for stage in PromptStageName)})
_VALID_MODES = frozenset({"normal", "software-development"})
_MAX_PROMPT_CHARS = 65_536
_MAX_LIST_ITEMS = 32
_MAX_ITEM_CHARS = 2_048

# Characters that must never reach a rendered execution prompt from model
# output: C0/C1 controls (except TAB/LF), DEL, and the explicit bidi
# embedding/override/isolate controls used in "Trojan Source" style attacks
# (Unicode TR #9; CVE-2021-42574). Implicit RTL text and LRM/RLM marks are
# deliberately allowed so right-to-left prompts still compile.
_FORBIDDEN_MODEL_CHARS = re.compile(
    "[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]"
)
_WHITESPACE_RUN = re.compile(r"\s+")


_LINE_BREAKS = re.compile(r"[\n\t]+")


def _model_text(value: Any, name: str, *, max_chars: Optional[int] = _MAX_ITEM_CHARS) -> str:
    """Validate one model-authored field for safe single-line rendering.

    Model output is untrusted. A newline inside a list item can forge a
    renderer section header (for example a second "Success criteria:" block),
    so line breaks and tabs become single spaces. Nothing else is rewritten:
    no case folding, no Unicode normalization and no collapsing of interior
    spaces, because exact identifiers (``Config.yaml`` vs ``config.yaml``,
    hashes, quoted values) must survive every stage byte-for-byte (IC-12).
    Hidden control characters are rejected rather than stripped: silently
    repairing them would hide a provider defect or an injection attempt.
    """
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    if _FORBIDDEN_MODEL_CHARS.search(value.replace("\r\n", "\n")):
        raise ValueError(f"{name} contains forbidden control or bidi characters")
    single_line = _LINE_BREAKS.sub(" ", value.replace("\r\n", "\n"))
    return _bounded_text(single_line, name, max_chars=max_chars)


def _model_strings(value: Any, name: str) -> Tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{name} must be a list")
    if len(value) > _MAX_LIST_ITEMS:
        raise ValueError(f"{name} exceeds bound")
    return _dedupe(_model_text(item, name) for item in value)


def _identity_key(item: str) -> str:
    """Identity for de-duplication: exact text modulo surrounding/repeated spaces.

    Case-sensitive on purpose (IC-12): ``Config.yaml`` and ``config.yaml``
    are different files on case-sensitive filesystems and different
    requirements in a contract.
    """
    return " ".join(item.split())


def _dedupe(items: Any) -> Tuple[str, ...]:
    """Order-preserving, case-sensitive de-duplication."""
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        key = _identity_key(item)
        if key and key not in seen:
            seen.add(key)
            out.append(item)
    return tuple(out)


def _bounded_text(value: Any, name: str, *, max_chars: Optional[int] = _MAX_ITEM_CHARS) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    text = value.strip()
    if not text:
        raise ValueError(f"{name} must not be empty")
    if max_chars is not None and len(text) > max_chars:
        raise ValueError(f"{name} exceeds bound")
    return text


def _bounded_strings(value: Any, name: str) -> Tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{name} must be a list")
    if len(value) > _MAX_LIST_ITEMS:
        raise ValueError(f"{name} exceeds bound")
    return tuple(_bounded_text(item, name) for item in value)


@dataclass(frozen=True)
class PromptCompileRequest:
    original_prompt: str
    target_root: str = ""
    requested_engine: str = "AUTO"
    mode: str = "normal"
    requested_capabilities: Tuple[str, ...] = ()
    execution_provider: str = ""
    execution_model: str = ""
    requested_context_budget: int = 0
    reasoning_effort: str = ""
    remote_compilation_authorized: bool = False
    # Governed pass protocol (capt.passes/1). Empty pass_action keeps the
    # legacy single-pass compile used by stage-level callers; the runtime's
    # PromptProposal commands always set it. ``session`` is the persisted
    # session state to resume from (never mutated by the compiler).
    pass_action: str = ""
    session: Optional[Mapping[str, Any]] = None

    def __post_init__(self) -> None:
        prompt = _bounded_text(
            self.original_prompt,
            "original_prompt",
            max_chars=_MAX_PROMPT_CHARS,
        )
        engine = str(self.requested_engine).upper()
        mode = str(self.mode).lower()
        if engine not in _VALID_ENGINES:
            raise ValueError("unknown prompt enhancement engine")
        if mode not in _VALID_MODES:
            raise ValueError("unknown prompt compilation mode")
        capabilities = _bounded_strings(
            self.requested_capabilities,
            "requested_capabilities",
        )
        object.__setattr__(self, "original_prompt", prompt)
        object.__setattr__(self, "requested_engine", engine)
        object.__setattr__(self, "mode", mode)
        object.__setattr__(self, "requested_capabilities", capabilities)
        object.__setattr__(self, "reasoning_effort", normalize_reasoning_effort(self.reasoning_effort))
        if self.pass_action not in ("", "start", "resume", "engineer"):
            raise ValueError("unknown pass action")


@dataclass(frozen=True)
class CompilerProvider:
    provider_id: str
    model: str
    endpoint_class: str

@dataclass(frozen=True)
class PromptStageRecord:
    stage: PromptStageName
    version: str
    execution_enabled: bool
    input_digest: str
    output_digest: str
    provider_id: str = ""
    model: str = ""
    endpoint_class: str = ""
    resource_usage: Optional[Mapping[str, Any]] = None
    # Per-stage structured output. Empty for stages that did not execute; a
    # disabled stage must never be credited with proposal-level content.
    summary: str = ""
    assumptions: Tuple[str, ...] = ()
    ambiguities: Tuple[str, ...] = ()
    constraints_added: Tuple[str, ...] = ()
    acceptance_criteria_added: Tuple[str, ...] = ()
    # FORGE/SIGMA only: digest of the pinned repository snapshot the stage
    # observed (repository_intelligence.RepositorySnapshot). Empty otherwise.
    evidence_digest: str = ""
    # Lifecycle of this stage, independent of epistemic confidence (IC-03):
    # "not_run" (route planned it, nothing dispatched), "admitted" (output
    # passed deterministic admission), "refused" (output returned but was not
    # admitted; it cannot contribute to an enhanced artifact).
    status: str = "not_run"
    # Digest of the exact structured stage result (IC-10), independent of the
    # rendered prompt: two results with the same rendering but different
    # criteria or critique have different digests.
    result_digest: str = ""
    blocking_questions: Tuple[str, ...] = ()


@dataclass(frozen=True)
class PromptVerificationContract:
    acceptance_criteria: Tuple[str, ...] = ()


@dataclass(frozen=True)
class PromptCompileProposal:
    status: str
    original_prompt: str
    proposed_prompt: str
    stage_chain: Tuple[PromptStageName, ...]
    stage_records: Tuple[PromptStageRecord, ...]
    requested_capabilities: Tuple[str, ...]
    verification_contract: PromptVerificationContract
    unresolved_questions: Tuple[str, ...] = ()
    rationale: str = ""
    # Questions that block enhanced approval (IC-14). A subset of what the
    # operator must answer; advisory questions stay in unresolved_questions.
    blocking_questions: Tuple[str, ...] = ()
    # Typed deliverable for software design (IC-01): the populated SDR as a
    # JSON-ready mapping, or None when the route does not produce one.
    artifact: Optional[Mapping[str, Any]] = None
    deliverables: Tuple[str, ...] = ()
    # capt.passes/1 session after this compile step (None for legacy compiles
    # and for compilers that could not run).
    session: Optional[Mapping[str, Any]] = None
    # Sanitized evidence when a governed step could not complete (G03):
    # allowlisted codes, stage/pass, transport and accounting only.
    failure: Optional[Mapping[str, Any]] = None

    @property
    def original_prompt_digest(self) -> str:
        return digest(self.original_prompt)

    @property
    def proposed_prompt_digest(self) -> str:
        return digest(self.proposed_prompt)
