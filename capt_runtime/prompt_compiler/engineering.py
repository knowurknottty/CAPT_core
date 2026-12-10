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
  what an earlier one flagged.  The same holds for criteria, constraints and
  admitted inputs (conservation, IC-06/IC-08): they only accumulate.
* Reserved-category decisions are judged per clause with explicit polarity
  and literal scope (IC-07); lexical detection raises a decision request, it
  never grants authority.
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
E_RESERVED_CONFLICT = "E-REQ-RESERVED-CONFLICT"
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


# Clause boundaries for reserved-decision polarity (IC-07). A prohibition
# governs only its own clause: "Never expose port 22, and purchase a paid
# service" holds one prohibition and one affirmative spend decision.
_DECISION_CLAUSE_SPLIT = re.compile(r"(?i)\s*(?:[;.!?]+|,\s*(?:and|but|then)?\b|\b(?:and|but|then|plus|also|while)\b)\s*")


def _decision_clauses(text: str) -> List[str]:
    return [part for part in _DECISION_CLAUSE_SPLIT.split(text) if part and part.strip()]


def _category_literals(text: str) -> Dict[str, frozenset[str]]:
    """Reserved categories in ``text`` and the exact literals that matched."""
    found: Dict[str, set[str]] = {}
    for name, pattern in _RESERVED_CATEGORIES:
        for match in pattern.finditer(text):
            found.setdefault(name, set()).add(" ".join(match.group(0).lower().split()))
    return {name: frozenset(values) for name, values in found.items()}


@dataclass(frozen=True)
class OperatorDecisions:
    """Affirmative reserved-category statements in the operator's own prompt.

    Only affirmative clauses count. "Do not purchase a paid API" is a
    prohibition, not a spend decision (B1), so a later stage proposing a
    purchase still needs an operator decision. Literal values bind the scope
    of an affirmation: "use the MIT license" affirms MIT, not GPL (B2).
    Repository text and model output never contribute (B4): this is computed
    from the original prompt only.
    """

    affirmed: Mapping[str, frozenset[str]]
    prohibited: frozenset[str]

    @classmethod
    def from_prompt(cls, original_prompt: str) -> "OperatorDecisions":
        affirmed: Dict[str, set[str]] = {}
        prohibited: set[str] = set()
        for clause in _decision_clauses(original_prompt):
            literals = _category_literals(clause)
            if not literals:
                continue
            if _PROHIBITION.search(clause):
                prohibited.update(literals)
                continue
            for name, values in literals.items():
                affirmed.setdefault(name, set()).update(values)
        return cls({k: frozenset(v) for k, v in affirmed.items()}, frozenset(prohibited))

    def conflicts(self, categories: Sequence[str]) -> List[str]:
        """Categories among ``categories`` that the operator explicitly prohibited."""
        return [name for name in categories if name in self.prohibited]

    def undecided(self, text: str) -> List[str]:
        """Reserved categories that ``text`` decides without operator affirmation."""
        out: List[str] = []
        for clause in _decision_clauses(text):
            if _PROHIBITION.search(clause):
                continue  # restricting keeps the status quo; not a decision
            for name, values in sorted(_category_literals(clause).items()):
                allowed = self.affirmed.get(name)
                if allowed is None or not values <= allowed:
                    if name not in out:
                        out.append(name)
        return out


def _claim(text: str, *, allow_passing_target: bool, operator_literals: str = "") -> Optional[Tuple[str, str]]:
    """Return (code, detail) if ``text`` asserts state or completion.

    B17: a lifecycle token the operator wrote verbatim ("make the health
    check print BUILD_READY") is a literal the work must produce, not a
    model claim of state. Only tokens absent from the operator's own text
    count. Completion assertions are checked regardless.
    """
    for match in _STATE_TOKENS.finditer(text):
        if not operator_literals or match.group(0) not in operator_literals:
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
    operator = OperatorDecisions.from_prompt(original_prompt)
    findings: List[AdmissionFinding] = []
    decisions: List[str] = []

    def reserved(text: str) -> List[str]:
        return operator.undecided(text)

    def reserved_finding(name: str, value: str, categories: List[str]) -> AdmissionFinding:
        conflicting = operator.conflicts(categories)
        if conflicting:
            return AdmissionFinding(
                E_RESERVED_CONFLICT, stage, name, value,
                "contradicts the operator's prohibition in reserved categories %s" % conflicting,
            )
        return AdmissionFinding(
            E_RESERVED, stage, name, value,
            "decides operator-reserved categories %s that the operator did not affirm" % categories,
        )

    # Outcome and scope are single required strings.  A claim or an
    # operator-reserved decision there taints the whole contract: refuse it.
    refused = False
    for name, value in (("outcome", result.outcome), ("scope", result.scope)):
        hit = _claim(value, allow_passing_target=True, operator_literals=original_prompt)
        if hit is not None:
            findings.append(AdmissionFinding(hit[0], stage, name, value, hit[1]))
            refused = True
            continue
        categories = reserved(value)
        if categories:
            findings.append(reserved_finding(name, value, categories))
            decisions.append("Operator decision required (%s): %s" % (", ".join(categories), value))
            refused = True

    def filter_items(name: str, items: Sequence[str], *, criteria: bool = False) -> Tuple[str, ...]:
        kept: List[str] = []
        for item in items:
            hit = _claim(item, allow_passing_target=criteria, operator_literals=original_prompt)
            if hit is not None:
                findings.append(AdmissionFinding(hit[0], stage, name, item, hit[1]))
                continue
            if criteria and _CIRCULAR_CRITERION.search(item):
                findings.append(AdmissionFinding(
                    E_CIRCULAR, stage, name, item,
                    "success is defined by a compiler emission, not by an observable property of the work",
                ))
                continue
            categories = reserved(item) if name != "inputs" else []
            if categories:
                findings.append(reserved_finding(name, item, categories))
                decisions.append("Operator decision required (%s): %s" % (", ".join(categories), item))
                # B3: the item's own prohibition clauses restrict rather than
                # decide; keep them so routing the item to the operator does
                # not weaken the contract ("Never expose port 22").
                kept.extend(
                    clause.strip() for clause in _decision_clauses(item)
                    if _PROHIBITION.search(clause) and clause.strip() not in kept
                )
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
    # Case-sensitive identity (IC-12): Config.yaml and config.yaml differ.
    return " ".join(item.split())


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
    carried_criteria: Sequence[str] = (),
    carried_constraints: Sequence[str] = (),
    carried_inputs: Sequence[str] = (),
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
    inputs = _dedupe([*carried_inputs, *admission.inputs])
    if inputs:
        # Admitted inputs are part of the contract (IC-08), never omitted.
        sections.append("Inputs:\n" + _bullets(inputs))
    constraints = _dedupe([*carried_constraints, *admission.constraints])
    if constraints:
        sections.append("Constraints:\n" + _bullets(constraints))
    if admission.outputs:
        sections.append("Expected outputs:\n" + _bullets(admission.outputs))
    criteria = _dedupe([*carried_criteria, *admission.success_criteria])
    if criteria:
        sections.append(
            "Acceptance criteria (conserved across stages; model-proposed; binding only through operator approval "
            "of this exact prompt; none is met until evidence from an actual run shows it):\n" + _bullets(criteria)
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
    admitted: bool = True
    decision_requests: Tuple[str, ...] = ()
    constraints: Tuple[str, ...] = ()
    inputs: Tuple[str, ...] = ()


@dataclass
class EngineeringCompilation:
    """Per-compile state shared by the FORGE and SIGMA stages of one route.

    Conservation (IC-06): criteria, constraints and admitted inputs only
    accumulate. A later stage that omits an earlier item (including by
    returning an empty array) does not retire it; retiring operator intent
    requires an operator revision, never a model's shorter list.
    """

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
    _inputs: List[str] = field(default_factory=list)

    def seed(self, *, criteria: Sequence[str], constraints: Sequence[str], inputs: Sequence[str]) -> None:
        """Carry the OMNI/META contract into engineering conservation."""
        self._criteria = list(_dedupe([*self._criteria, *criteria]))
        self._constraints = list(_dedupe([*self._constraints, *constraints]))
        self._inputs = list(_dedupe([*self._inputs, *inputs]))

    @property
    def conserved(self) -> Mapping[str, Tuple[str, ...]]:
        return {"criteria": tuple(self._criteria), "constraints": tuple(self._constraints),
                "inputs": tuple(self._inputs)}

    @property
    def decisions(self) -> Tuple[str, ...]:
        return _dedupe(self._decisions)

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
        context = pinned_stage_context(self.snapshot, expectations, expectation_source=source)
        context["conservedContract"] = {
            "successCriteria": list(self._criteria),
            "constraints": list(self._constraints),
            "inputs": list(self._inputs),
            "rule": "Every item here must be carried forward; omitting one does not retire it.",
        }
        return context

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
        self._ambiguities.extend(admission.ambiguities)
        self._decisions.extend(admission.decision_requests)
        if not admission.admitted:
            # The stage's own questions are still surfaced; its contract is not.
            return EngineeringStep(
                prompt=current_prompt,
                acceptance_criteria=tuple(self._criteria),
                unresolved=tuple([*admission.ambiguities, *admission.decision_requests, *notes]),
                evidence_digest=self.evidence_digest,
                admitted=False,
                decision_requests=admission.decision_requests,
                constraints=tuple(self._constraints),
                inputs=tuple(self._inputs),
            )
        self._criteria = list(_dedupe([*self._criteria, *admission.success_criteria]))
        self._constraints = list(_dedupe([*self._constraints, *admission.constraints]))
        self._inputs = list(_dedupe([*self._inputs, *admission.inputs]))
        prompt = render_engineering_prompt(
            original_prompt=self.original_prompt,
            upstream_prompt=self._upstream_prompt,
            admission=admission,
            carried_ambiguities=self._ambiguities,
            carried_decisions=self._decisions,
            carried_criteria=self._criteria,
            carried_constraints=self._constraints,
            carried_inputs=self._inputs,
            snapshot=self.snapshot,
        )
        return EngineeringStep(
            prompt=prompt,
            acceptance_criteria=tuple(self._criteria),
            unresolved=tuple([*admission.ambiguities, *admission.decision_requests, *notes]),
            evidence_digest=self.evidence_digest,
            admitted=True,
            decision_requests=admission.decision_requests,
            constraints=tuple(self._constraints),
            inputs=tuple(self._inputs),
        )


def admit_sdr_text(
    original_prompt: str, pairs: Sequence[Tuple[str, str]]
) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
    """Lexical admission over SDR fields: (defects, decision requests).

    Completion/state claims make the SDR inadmissible. Reserved-category
    decisions the operator did not affirm become decision requests, which
    block approval but keep the partial document. Planned verification
    ("tests pass on CI") is a target, not a claim, so passing-state phrasing
    is allowed the same way it is for success criteria.
    """
    operator = OperatorDecisions.from_prompt(original_prompt)
    defects: List[str] = []
    decisions: List[str] = []
    for where, text in pairs:
        if text and text in original_prompt:
            # B17: an exact quote of the operator is the operator's words,
            # not a model assertion of state; it is preserved, not refused.
            continue
        hit = _claim(text, allow_passing_target=True, operator_literals=original_prompt)
        if hit is not None:
            defects.append("[%s] %s: %s (%r)" % (hit[0], where, hit[1], text[:160]))
            continue
        categories = operator.undecided(text)
        if categories:
            decisions.append("Operator decision required (%s): %s" % (", ".join(categories), text))
    return tuple(defects), _dedupe(decisions)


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
