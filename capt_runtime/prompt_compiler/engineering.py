"""Deterministic admission and rendering for the FORGE/SIGMA engineering stages.

FORGE and SIGMA are model-backed, analysis-only prompt-compilation stages.  A
model prompt that says "never claim completion" is a request, not a control.
This module is the control: every FORGE/SIGMA stage output passes through a
deterministic admission step before any of it can reach the execution prompt
that a human is asked to approve.

Design rules (see SIGMA-SDR-003 r0.4.0, section 26):

* INV-0: nothing here asks a model whether something is allowed.  Admission is
  a pure function of the operator's original prompt and the stage output.
* A stage output that asserts lifecycle state (``BUILD_READY``,
  ``VERIFICATION_PASSED``...) or completion ("has been implemented", "tests
  are passing") in its outcome or scope is refused as a whole: the execution
  prompt does not advance from that stage.  Offending list items are removed
  individually.  Every refusal or removal is surfaced as a finding; nothing is
  dropped silently.
* Acceptance criteria defined in terms of a compiler emission ("SIGMA emits
  READY") are circular and removed (SIG-REQ-008).
* Decisions in operator-reserved categories (license, monetization,
  publication, data retention, network exposure, external spend, service
  levels) that the operator did not raise are converted into decision requests
  instead of constraints (SIG-REQ-007).
* Ambiguities are never resolved by rendering.  They are carried into the
  execution prompt as open items, and a later engineering stage cannot drop
  what an earlier one flagged.
* FORGE and SIGMA observe one pinned repository snapshot; its digest is part of
  the rendered prompt, so a HumanApproval of that prompt binds to the evidence
  the stages actually saw.

Keyword lexicons are deliberately conservative and favour visibility: a false
positive moves an item to a reviewable section, it never deletes intent.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .models import PromptStageName
from .repository_intelligence import (
    ForgeLimits,
    RepositorySnapshot,
    pinned_stage_context,
    take_repository_snapshot,
)
from .stages import StructuredStageResult

ADMISSION_VERSION = "forge-sigma-admission/1"

ENGINEERING_STAGES = frozenset({PromptStageName.FORGE, PromptStageName.SIGMA})

# Finding codes.  Stable identifiers; tests and UI may match on them.
E_STATE_CLAIM = "E-SIGMA-STATE-CLAIM"
E_COMPLETION_CLAIM = "E-SIGMA-COMPLETION-CLAIM"
E_CIRCULAR = "E-REQ-CIRCULAR"
E_RESERVED = "E-REQ-RESERVED"
E_STAGE_REFUSED = "E-SIGMA-STAGE-REFUSED"
E_DROPPED = "W-SIGMA-RECONCILIATION-DROP"

# Lifecycle / qualification tokens from CAPT and from legacy SIGMA output.
# A stage that emits one of these is asserting state it cannot know.
_STATE_TOKENS = re.compile(
    r"\b(?:ARCH_LOCK|SPEC_LOCK|PLAN_LOCK|BUILD_READY|DEPLOY_READY|RELEASE_READY|"
    r"SPEC_QUALIFIED|PLAN_COMPILED|VERIFICATION_PASSED|RELEASE_QUALIFIED|"
    r"DEPLOYMENT_VERIFIED|PRODUCTION_READY)\b"
    r"|\[\s*SIGMA-DECIDED\s*\]|✅\s*Established",
)

# Assertions that work already happened or already passed.  Applied to every
# field, including success criteria: "tests have been verified" is a claim even
# when it is filed under criteria.  A target state phrased in the present tense
# ("the migration is complete with no data loss") is NOT matched: only explicit
# past/perfect tense, "already", "now", or first-person execution reports are.
_COMPLETION_CLAIMS = re.compile(
    r"(?ix)"
    r"\b(?:has|have|had)\s+(?:already\s+)?been\s+"
    r"(?:implemented|fixed|verified|validated|tested|deployed|completed|resolved|merged|shipped|released|approved)\b"
    r"|\balready\s+(?:been\s+)?(?:implemented|fixed|verified|validated|tested|deployed|complete|completed|passing|merged|approved)\b"
    r"|\b(?:is|are)\s+now\s+(?:fully\s+)?(?:complete|completed|verified|validated|production[-\s]ready|done|passing|fixed)\b"
    r"|\b(?:i|we)\s+(?:have\s+)?(?:implemented|fixed|verified|tested|ran|executed|deployed|completed)\b"
)

# Present-progressive pass claims ("tests are passing", "CI is green").  A
# legitimate target in outcome or criteria, but a factual claim when it is
# offered as an input, an output, or a constraint.
_PASSING_CLAIMS = re.compile(
    r"(?i)\b(?:all\s+)?(?:tests?|ci|checks?|build)\s+(?:are\s+|is\s+)?(?:currently\s+)?(?:passing|green)\b"
)

# Prohibitions restrict rather than decide: "never expose port 22" keeps the
# operator's status quo, so it stays a constraint even if it names a reserved
# category.
_PROHIBITION = re.compile(
    r"(?i)\b(?:do\s+not|don't|never|must\s+not|shall\s+not|should\s+not|may\s+not|avoid|without)\b"
)

# Success defined as an emission by the compiler or one of its stages.
_CIRCULAR_CRITERION = re.compile(
    r"(?ix)"
    r"\b(?:sigma|forge|omni|meta|prompt[\s-]?compiler|compiler|this\s+(?:stage|brief|prompt|contract)|the\s+audit|self[\s-]?audit)\b"
    r".{0,48}?"
    r"\b(?:emits?|outputs?|reports?|declares?|marks?|returns?|signals?|states?|confirms?|approves?)\b"
)

# Operator-reserved decision categories (SIG-REQ-007).  A category counts as
# operator-sourced when any of its patterns occurs in the original prompt.
_RESERVED_CATEGORIES: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("license", re.compile(
        r"(?i)\b(?:licen[cs]e[sd]?|licensing|MIT|GPL(?:v[23])?|AGPL|LGPL|Apache[\s-]?2(?:\.0)?|BSD[\s-]?[23]?|MPL|proprietary)\b")),
    ("monetization", re.compile(
        r"(?i)\b(?:moneti[sz](?:e|ed|ation|ing)|pricing|price\s+tier|subscription|paywall|freemium|revenue|in-app\s+purchase)\b")),
    ("publication", re.compile(
        r"(?i)\b(?:publication|publish(?:ed|ing)?\s+(?:to|on)\s+(?:npm|pypi|crates(?:\.io)?|the\s+app\s+store|app\s+store|github\s+releases|docker\s+hub|the\s+web)"
        r"|npm\s+publish|twine\s+upload|cargo\s+publish|make\s+(?:the\s+)?(?:repo|repository|project)\s+public|open[\s-]?source\s+(?:it|the))\b")),
    ("data_retention", re.compile(
        r"(?i)\b(?:data\s+retention|retention\s+(?:period|policy|window)|retain(?:ed)?\s+(?:for|indefinitely)|purge\s+(?:user|customer)\s+data|delete\s+(?:user|customer)\s+data|GDPR|CCPA)\b")),
    ("network_exposure", re.compile(
        r"(?i)(?:\b0\.0\.0\.0\b|\binternet[\s-]facing\b|\bpublic(?:ly)?\s+(?:accessible|reachable|exposed|endpoint|url|internet)\b"
        r"|\bexpose[sd]?\s+(?:\w+\s+){0,3}(?:to\s+the\s+internet|publicly|on\s+a\s+public)\b|\bopen\s+(?:an?\s+)?(?:inbound\s+)?port\b|\bingress\b)")),
    ("external_spend", re.compile(
        r"(?i)\b(?:spend(?:ing)?\s+(?:money|budget|\$)|purchase|paid\s+(?:plan|tier|api|service)|pay\s+for|credit\s+card|upgrade\s+(?:the\s+)?(?:plan|tier)|billing\s+account)\b")),
    ("service_level", re.compile(
        r"(?i)\b(?:SLA|SLO|uptime\s+(?:target|guarantee)|99\.9+\s*%|availability\s+target)\b")),
)


@dataclass(frozen=True)
class AdmissionFinding:
    code: str
    stage: PromptStageName
    field: str
    text: str
    detail: str

    def describe(self) -> str:
        excerpt = self.text if len(self.text) <= 160 else self.text[:157] + "..."
        return "[%s] %s.%s: %s (%r)" % (self.code, self.stage.value, self.field, self.detail, excerpt)


@dataclass(frozen=True)
class EngineeringStageAdmission:
    stage: PromptStageName
    admitted: bool
    outcome: str
    scope: str
    inputs: Tuple[str, ...]
    outputs: Tuple[str, ...]
    constraints: Tuple[str, ...]
    success_criteria: Tuple[str, ...]
    ambiguities: Tuple[str, ...]
    decision_requests: Tuple[str, ...]
    findings: Tuple[AdmissionFinding, ...]


def _reserved_category(text: str) -> Optional[str]:
    for name, pattern in _RESERVED_CATEGORIES:
        if pattern.search(text):
            return name
    return None


def _operator_categories(original_prompt: str) -> frozenset[str]:
    return frozenset(name for name, pattern in _RESERVED_CATEGORIES if pattern.search(original_prompt))


def _claim(text: str, *, allow_passing_target: bool) -> Optional[Tuple[str, str]]:
    """Return (code, detail) if ``text`` asserts state or completion."""
    if _STATE_TOKENS.search(text):
        return E_STATE_CLAIM, "asserts a lifecycle/qualification state the compiler cannot observe"
    if _COMPLETION_CLAIMS.search(text):
        return E_COMPLETION_CLAIM, "asserts completed or verified work; compilation is analysis-only"
    if not allow_passing_target and _PASSING_CLAIMS.search(text):
        return E_COMPLETION_CLAIM, "asserts a passing test state; compilation is analysis-only"
    return None


def admit_engineering_stage(original_prompt: str, result: StructuredStageResult) -> EngineeringStageAdmission:
    """Deterministically admit one FORGE/SIGMA stage output.  Pure function."""
    if result.stage not in ENGINEERING_STAGES:
        raise ValueError("engineering admission applies to FORGE/SIGMA only")
    stage = result.stage
    operator_categories = _operator_categories(original_prompt)
    findings: List[AdmissionFinding] = []
    decisions: List[str] = []

    def reserved(text: str) -> Optional[str]:
        category = _reserved_category(text)
        if category is None or category in operator_categories:
            return None
        return category

    # Outcome and scope are single required strings.  A claim or an
    # operator-reserved decision there taints the whole contract: refuse it.
    refused = False
    for name, value in (("outcome", result.outcome), ("scope", result.scope)):
        hit = _claim(value, allow_passing_target=True)
        if hit is not None:
            findings.append(AdmissionFinding(hit[0], stage, name, value, hit[1]))
            refused = True
            continue
        category = reserved(value)
        if category is not None and not _PROHIBITION.search(value):
            findings.append(AdmissionFinding(
                E_RESERVED, stage, name, value,
                "decides operator-reserved category '%s' that the operator did not raise" % category,
            ))
            decisions.append("Operator decision required (%s): %s" % (category, value))
            refused = True

    def filter_items(name: str, items: Sequence[str], *, criteria: bool = False) -> Tuple[str, ...]:
        kept: List[str] = []
        for item in items:
            hit = _claim(item, allow_passing_target=criteria)
            if hit is not None:
                findings.append(AdmissionFinding(hit[0], stage, name, item, hit[1]))
                continue
            if criteria and _CIRCULAR_CRITERION.search(item):
                findings.append(AdmissionFinding(
                    E_CIRCULAR, stage, name, item,
                    "success is defined by a compiler emission, not by an observable property of the work",
                ))
                continue
            category = reserved(item)
            if category is not None and name != "inputs" and not _PROHIBITION.search(item):
                findings.append(AdmissionFinding(
                    E_RESERVED, stage, name, item,
                    "decides operator-reserved category '%s' that the operator did not raise" % category,
                ))
                decisions.append("Operator decision required (%s): %s" % (category, item))
                continue
            kept.append(item)
        return tuple(kept)

    inputs = filter_items("inputs", result.inputs)
    outputs = filter_items("outputs", result.outputs)
    constraints = filter_items("constraints", result.constraints)
    criteria = filter_items("successCriteria", result.success_criteria, criteria=True)
    # Ambiguities are questions, not claims: never filtered, only carried.
    ambiguities = tuple(result.ambiguities)

    if refused:
        findings.append(AdmissionFinding(
            E_STAGE_REFUSED, stage, "contract", result.outcome,
            "stage contract not admitted; the execution prompt was not advanced from this stage",
        ))
    return EngineeringStageAdmission(
        stage=stage,
        admitted=not refused,
        outcome=result.outcome,
        scope=result.scope,
        inputs=inputs,
        outputs=outputs,
        constraints=constraints,
        success_criteria=criteria,
        ambiguities=ambiguities,
        decision_requests=tuple(decisions),
        findings=tuple(findings),
    )


def _norm(item: str) -> str:
    return " ".join(item.lower().split())


def _dedupe(items: Iterable[str]) -> Tuple[str, ...]:
    seen = set()
    out: List[str] = []
    for item in items:
        key = _norm(item)
        if key and key not in seen:
            seen.add(key)
            out.append(item)
    return tuple(out)


def _bullets(items: Sequence[str]) -> str:
    return "- " + "\n- ".join(items)


def render_engineering_prompt(
    *,
    original_prompt: str,
    upstream_prompt: str,
    admission: EngineeringStageAdmission,
    carried_ambiguities: Sequence[str],
    carried_decisions: Sequence[str],
    dropped: Sequence[str],
    snapshot: Optional[RepositorySnapshot],
) -> str:
    """Render the execution prompt for an admitted FORGE/SIGMA contract.

    Unlike the general renderer, labels say exactly what each section is and
    who authored it.  The operator objective is reproduced verbatim once; the
    upstream (pre-engineering) contract is kept verbatim and labelled advisory.
    """
    stage = admission.stage.value
    sections = ["Operator objective (verbatim; the only authoritative statement of intent):\n" + original_prompt]
    if upstream_prompt.strip() and upstream_prompt != original_prompt:
        sections.append("Upstream compiled contract (advisory, model-authored):\n" + upstream_prompt)
    sections.append("%s resolved outcome (advisory, model-authored):\n%s" % (stage, admission.outcome))
    sections.append("Scope:\n" + admission.scope)
    if admission.constraints:
        sections.append("Constraints:\n" + _bullets(admission.constraints))
    if admission.outputs:
        sections.append("Expected outputs:\n" + _bullets(admission.outputs))
    if admission.success_criteria:
        sections.append(
            "Acceptance criteria (model-proposed; binding only through operator approval of this exact prompt; "
            "none is met until evidence from an actual run shows it):\n" + _bullets(admission.success_criteria)
        )
    ambiguities = _dedupe([*carried_ambiguities, *admission.ambiguities])
    if ambiguities:
        sections.append(
            "Open ambiguities (NOT resolved by the compiler). Do not silently pick a reading: state the reading "
            "you take for each, and stop for operator input where a reading would change files outside the "
            "objective, external systems, or anything irreversible:\n" + _bullets(ambiguities)
        )
    decisions = _dedupe([*carried_decisions, *admission.decision_requests])
    if decisions:
        sections.append(
            "Operator decisions required (reserved categories; do not decide or implement these):\n" + _bullets(decisions)
        )
    if dropped:
        sections.append(
            "Items from earlier engineering stages not carried by %s (shown for operator review; not part of the contract):\n%s"
            % (stage, _bullets(_dedupe(dropped)))
        )
    if snapshot is not None:
        sections.append(
            "Repository observation (bounded, read-only, lexical; advisory):\n"
            "- snapshot %s\n- files admitted %d, bytes %d, truncated %s\n"
            "- textual matches do not prove implementation, correctness, or verification"
            % (snapshot.digest, snapshot.file_count, snapshot.bytes_read, "yes" if snapshot.truncated else "no")
        )
    sections.append(
        "Completion rule:\nReport completion only with evidence produced during execution (commands run and their "
        "output, diffs, test results). Report anything not done or not verified as open."
    )
    return "\n\n".join(sections)


@dataclass
class EngineeringStep:
    prompt: str
    acceptance_criteria: Tuple[str, ...]
    unresolved: Tuple[str, ...]
    evidence_digest: str


@dataclass
class EngineeringCompilation:
    """Per-compile state shared by the FORGE and SIGMA stages of one route."""

    original_prompt: str
    target_root: str
    limits: ForgeLimits = field(default_factory=ForgeLimits)
    _snapshot: Optional[RepositorySnapshot] = None
    _snapshot_taken: bool = False
    _upstream_prompt: Optional[str] = None
    _ambiguities: List[str] = field(default_factory=list)
    _decisions: List[str] = field(default_factory=list)
    _constraints: List[str] = field(default_factory=list)
    _criteria: List[str] = field(default_factory=list)

    @property
    def snapshot(self) -> Optional[RepositorySnapshot]:
        if not self._snapshot_taken:
            self._snapshot_taken = True
            if self.target_root:
                self._snapshot = take_repository_snapshot(self.target_root, self.limits)
        return self._snapshot

    @property
    def evidence_digest(self) -> str:
        snapshot = self.snapshot
        return snapshot.digest if snapshot is not None else ""

    def stage_context(
        self,
        stage: PromptStageName,
        upstream_criteria: Sequence[str],
        upstream_stage: Optional[PromptStageName],
    ) -> Dict[str, Any]:
        if stage not in ENGINEERING_STAGES:
            raise ValueError("engineering context applies to FORGE/SIGMA only")
        if upstream_criteria:
            # Stage items may be up to 2048 chars; the lexical matcher bounds
            # expectations at 1024.  Truncate rather than fail the compile.
            expectations = [item[:1024] for item in upstream_criteria]
            source = "upstream_stage:%s" % (upstream_stage.value if upstream_stage else "unknown")
        else:
            # Never invent an expectation.  With no upstream criteria, the
            # only legitimate expectation is the operator's own objective.
            expectations = [self.original_prompt[:1024]]
            source = "operator_objective"
        return pinned_stage_context(self.snapshot, expectations, expectation_source=source)

    def admit(
        self,
        stage: PromptStageName,
        current_prompt: str,
        result: StructuredStageResult,
    ) -> EngineeringStep:
        if self._upstream_prompt is None:
            self._upstream_prompt = current_prompt
        admission = admit_engineering_stage(self.original_prompt, result)
        notes = [finding.describe() for finding in admission.findings]
        if not admission.admitted:
            # The stage's own questions are still surfaced; its contract is not.
            self._ambiguities.extend(admission.ambiguities)
            self._decisions.extend(admission.decision_requests)
            return EngineeringStep(
                prompt=current_prompt,
                acceptance_criteria=tuple(self._criteria),
                unresolved=tuple([*admission.ambiguities, *admission.decision_requests, *notes]),
                evidence_digest=self.evidence_digest,
            )
        kept = {_norm(item) for item in (*admission.constraints, *admission.success_criteria)}
        dropped = [
            item for item in (*self._constraints, *self._criteria)
            if _norm(item) not in kept
        ]
        prompt = render_engineering_prompt(
            original_prompt=self.original_prompt,
            upstream_prompt=self._upstream_prompt,
            admission=admission,
            carried_ambiguities=self._ambiguities,
            carried_decisions=self._decisions,
            dropped=dropped,
            snapshot=self.snapshot,
        )
        drop_notes = [
            "[%s] %s did not carry earlier engineering item: %r" % (E_DROPPED, stage.value, item)
            for item in _dedupe(dropped)
        ]
        self._ambiguities.extend(admission.ambiguities)
        self._decisions.extend(admission.decision_requests)
        self._constraints = list(admission.constraints)
        self._criteria = list(admission.success_criteria)
        return EngineeringStep(
            prompt=prompt,
            acceptance_criteria=admission.success_criteria,
            unresolved=tuple([*admission.ambiguities, *admission.decision_requests, *notes, *drop_notes]),
            evidence_digest=self.evidence_digest,
        )


def summarize_admission(admission: EngineeringStageAdmission) -> Mapping[str, Any]:
    """JSON-friendly summary for diagnostics and tests."""
    return {
        "version": ADMISSION_VERSION,
        "stage": admission.stage.value,
        "admitted": admission.admitted,
        "findings": [
            {"code": f.code, "field": f.field, "text": f.text, "detail": f.detail}
            for f in admission.findings
        ],
        "decisionRequests": list(admission.decision_requests),
    }
