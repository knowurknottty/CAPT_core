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
* Reserved decisions (license, monetization, publication, data retention,
  network exposure, external spend, service levels; SIG-REQ-007) are checked
  per clause and per category.  An affirmative clause is admitted only when
  the operator's own prompt affirms the same category with the same matched
  terms.  An operator prohibition never counts as permission; a model clause
  that contradicts one is a conflict.  Model prohibitions stay constraints.
  This is a lexical diagnostic that fails toward review, not an authority:
  CAPT's runtime effect gates still decide what may actually happen.
* Ambiguities are never resolved by rendering.  They are carried into the
  execution prompt as open items, and a later engineering stage cannot drop
  what an earlier one flagged.
* Conservation: constraints, criteria, and inputs from earlier stages
  (including the OMNI/META acceptance criteria) stay in the contract unless a
  human removes them.  An empty or shorter later list never erases them.
* Exact identity: items are compared byte-for-byte after trimming.  No case
  folding or Unicode normalization (``Config.yaml`` != ``config.yaml``).
* A refused stage or an open reserved decision makes the compile ``blocked``:
  the enhanced prompt is not eligible for approval.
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

ADMISSION_VERSION = "forge-sigma-admission/2"

ENGINEERING_STAGES = frozenset({PromptStageName.FORGE, PromptStageName.SIGMA})

# Finding codes.  Stable identifiers; tests and UI may match on them.
E_STATE_CLAIM = "E-SIGMA-STATE-CLAIM"
E_COMPLETION_CLAIM = "E-SIGMA-COMPLETION-CLAIM"
E_CIRCULAR = "E-REQ-CIRCULAR"
E_RESERVED = "E-REQ-RESERVED"
E_RESERVED_CONFLICT = "E-REQ-RESERVED-CONFLICT"
E_STAGE_REFUSED = "E-SIGMA-STAGE-REFUSED"
W_CARRIED = "W-SIGMA-CARRIED-FORWARD"
# Back-compat alias: rev 1 called carried items "dropped" and excluded them.
E_DROPPED = W_CARRIED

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


# Clause splitting for reserved-decision checks.  Compound statements are
# split so that a prohibition in one clause cannot exempt an affirmative
# decision in another ("Never expose port 22, and purchase a paid service").
_CLAUSE_SPLIT = re.compile(
    r"\s*(?:;|\.\s+|,\s*(?:and|but|then|plus|also)\s+|,\s+(?=[a-z])|\s+(?:and|but|then|plus|also)\s+(?=\w))\s*",
    re.IGNORECASE,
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


@dataclass(frozen=True)
class _OperatorStance:
    affirmed_terms: frozenset[str]
    prohibited: bool


def _clauses(text: str) -> List[str]:
    parts = [part.strip(" .") for part in _CLAUSE_SPLIT.split(text)]
    return [part for part in parts if part]


def _category_terms(text: str) -> Dict[str, frozenset[str]]:
    """Every reserved category a clause touches, with the matched terms."""
    hits: Dict[str, frozenset[str]] = {}
    for name, pattern in _RESERVED_CATEGORIES:
        terms = frozenset(" ".join(m.group(0).split()).casefold() for m in pattern.finditer(text))
        if terms:
            hits[name] = terms
    return hits


def _operator_stances(original_prompt: str) -> Dict[str, _OperatorStance]:
    affirmed: Dict[str, set[str]] = {}
    prohibited: Dict[str, bool] = {}
    for clause in _clauses(original_prompt):
        negative = bool(_PROHIBITION.search(clause))
        for name, terms in _category_terms(clause).items():
            if negative:
                prohibited[name] = True
            else:
                affirmed.setdefault(name, set()).update(terms)
    names = set(affirmed) | set(prohibited)
    return {
        name: _OperatorStance(frozenset(affirmed.get(name, ())), prohibited.get(name, False))
        for name in names
    }


def _reserved_violations(text: str, stances: Mapping[str, _OperatorStance]) -> List[Tuple[str, str, str, str]]:
    """Return (code, category, clause, detail) for each unauthorised clause."""
    out: List[Tuple[str, str, str, str]] = []
    for clause in _clauses(text):
        if _PROHIBITION.search(clause):
            continue  # restricting preserves the status quo; never a decision
        for category, terms in sorted(_category_terms(clause).items()):
            stance = stances.get(category)
            if stance is not None and terms <= stance.affirmed_terms:
                continue
            if stance is not None and stance.prohibited:
                out.append((E_RESERVED_CONFLICT, category, clause,
                            "contradicts the operator's prohibition in reserved category '%s'" % category))
            else:
                out.append((E_RESERVED, category, clause,
                            "decides operator-reserved category '%s' beyond what the operator affirmed" % category))
    return out


def _claim(text: str, *, allow_passing_target: bool, operator_literals: str) -> Optional[Tuple[str, str]]:
    """Return (code, detail) if ``text`` asserts state or completion.

    A lifecycle token the operator wrote verbatim (for example "make the CLI
    print BUILD_READY") is a quoted literal, not a claim.  Completion
    assertions are still checked.
    """
    for match in _STATE_TOKENS.finditer(text):
        if match.group(0) not in operator_literals:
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
    stances = _operator_stances(original_prompt)
    findings: List[AdmissionFinding] = []
    decisions: List[str] = []

    def record_reserved(name: str, value: str) -> bool:
        violations = _reserved_violations(value, stances)
        for code, category, clause, detail in violations:
            findings.append(AdmissionFinding(code, stage, name, clause, detail))
            decisions.append("Operator decision required (%s): %s" % (category, clause))
        return bool(violations)

    # Outcome and scope are single required strings.  A claim or an
    # unauthorised reserved decision there taints the whole contract.
    refused = False
    for name, value in (("outcome", result.outcome), ("scope", result.scope)):
        hit = _claim(value, allow_passing_target=True, operator_literals=original_prompt)
        if hit is not None:
            findings.append(AdmissionFinding(hit[0], stage, name, value, hit[1]))
            refused = True
            continue
        if record_reserved(name, value):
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
            if name != "inputs" and record_reserved(name, item):
                # Keep the item's own prohibition clauses: they restrict, and
                # dropping them would weaken the contract.
                kept.extend(clause for clause in _clauses(item) if _PROHIBITION.search(clause))
                continue
            kept.append(item)
        return _dedupe(kept)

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
        decision_requests=_dedupe(decisions),
        findings=tuple(findings),
    )


def _dedupe(items: Iterable[str]) -> Tuple[str, ...]:
    """Order-preserving exact de-duplication (trim only; no case folding)."""
    seen = set()
    out: List[str] = []
    for item in items:
        key = item.strip()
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
    inputs: Sequence[str],
    constraints: Sequence[str],
    criteria: Sequence[str],
    carried: Sequence[str],
    ambiguities: Sequence[str],
    decisions: Sequence[str],
    snapshot: Optional[RepositorySnapshot],
) -> str:
    """Render the execution prompt for an admitted FORGE/SIGMA contract.

    Labels say exactly what each section is and who authored it.  The
    operator objective is reproduced verbatim once; the upstream
    (pre-engineering) contract is kept verbatim and labelled advisory.
    ``inputs``/``constraints``/``criteria`` are the conserved sets: this
    stage's items followed by earlier items it did not restate.
    """
    stage = admission.stage.value
    sections = ["Operator objective (verbatim; the only authoritative statement of intent):\n" + original_prompt]
    if upstream_prompt.strip() and upstream_prompt != original_prompt:
        sections.append("Upstream compiled contract (advisory, model-authored):\n" + upstream_prompt)
    sections.append("%s resolved outcome (advisory, model-authored):\n%s" % (stage, admission.outcome))
    sections.append("Scope:\n" + admission.scope)
    if inputs:
        sections.append(
            "Inputs and dependencies (must be available; if one is missing, report it as blocked rather than "
            "substituting):\n" + _bullets(inputs)
        )
    if constraints:
        sections.append("Constraints:\n" + _bullets(constraints))
    if admission.outputs:
        sections.append("Expected outputs:\n" + _bullets(admission.outputs))
    if criteria:
        sections.append(
            "Acceptance criteria (model-proposed; binding only through operator approval of this exact prompt; "
            "none is met until evidence from an actual run shows it):\n" + _bullets(criteria)
        )
    if carried:
        sections.append(
            "Carried forward from earlier stages (not restated by %s; still part of the contract above unless "
            "the operator removes them):\n%s" % (stage, _bullets(carried))
        )
    if ambiguities:
        sections.append(
            "Open ambiguities (NOT resolved by the compiler). Do not silently pick a reading: state the reading "
            "you take for each, and stop for operator input where a reading would change files outside the "
            "objective, external systems, or anything irreversible:\n" + _bullets(ambiguities)
        )
    if decisions:
        sections.append(
            "Operator decisions required (reserved categories; do not decide or implement these):\n" + _bullets(decisions)
        )
    if snapshot is not None:
        reasons = ", ".join(snapshot.truncation_reasons) or "none"
        sections.append(
            "Repository observation (bounded, read-only, lexical; advisory; not a complete census):\n"
            "- snapshot %s\n- files admitted %d, bytes %d, truncated %s (limits hit: %s)\n"
            "- textual matches do not prove implementation, correctness, or verification\n"
            "- the tree may change after this snapshot; re-check before relying on it"
            % (snapshot.digest, snapshot.file_count, snapshot.bytes_read,
               "yes" if snapshot.truncated else "no", reasons)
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
    admitted: bool


def _conserve(current: Sequence[str], prior: Sequence[str]) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
    """Return (conserved, carried): this stage's items, then prior items it omitted."""
    present = {item.strip() for item in current}
    carried = tuple(item for item in _dedupe(prior) if item.strip() not in present)
    return _dedupe([*current, *carried]), carried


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
    _inputs: List[str] = field(default_factory=list)
    _constraints: List[str] = field(default_factory=list)
    _criteria: List[str] = field(default_factory=list)
    _blockers: List[str] = field(default_factory=list)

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

    @property
    def blockers(self) -> Tuple[str, ...]:
        """Deterministic reasons the enhanced prompt is not approval-eligible."""
        reasons = list(self._blockers)
        reasons.extend("open reserved decision: " + item for item in _dedupe(self._decisions))
        return _dedupe(reasons)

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
        *,
        upstream_criteria: Sequence[str] = (),
    ) -> EngineeringStep:
        if self._upstream_prompt is None:
            # First engineering stage: the OMNI/META contract is upstream, and
            # its acceptance criteria enter the conserved set (they must not
            # be erased by an empty FORGE/SIGMA list).
            self._upstream_prompt = current_prompt
            self._criteria = list(_dedupe(upstream_criteria))
        admission = admit_engineering_stage(self.original_prompt, result)
        notes = [finding.describe() for finding in admission.findings]
        self._ambiguities = list(_dedupe([*self._ambiguities, *admission.ambiguities]))
        self._decisions = list(_dedupe([*self._decisions, *admission.decision_requests]))
        if not admission.admitted:
            self._blockers.append("%s stage contract refused by deterministic admission" % stage.value)
            return EngineeringStep(
                prompt=current_prompt,
                acceptance_criteria=tuple(self._criteria),
                unresolved=tuple([*admission.ambiguities, *admission.decision_requests, *notes]),
                evidence_digest=self.evidence_digest,
                admitted=False,
            )
        inputs, carried_inputs = _conserve(admission.inputs, self._inputs)
        constraints, carried_constraints = _conserve(admission.constraints, self._constraints)
        criteria, carried_criteria = _conserve(admission.success_criteria, self._criteria)
        carried = _dedupe([*carried_inputs, *carried_constraints, *carried_criteria])
        prompt = render_engineering_prompt(
            original_prompt=self.original_prompt,
            upstream_prompt=self._upstream_prompt,
            admission=admission,
            inputs=inputs,
            constraints=constraints,
            criteria=criteria,
            carried=carried,
            ambiguities=self._ambiguities,
            decisions=self._decisions,
            snapshot=self.snapshot,
        )
        carry_notes = [
            "[%s] %s did not restate earlier item; kept in the contract: %r" % (W_CARRIED, stage.value, item)
            for item in carried
        ]
        self._inputs = list(inputs)
        self._constraints = list(constraints)
        self._criteria = list(criteria)
        return EngineeringStep(
            prompt=prompt,
            acceptance_criteria=criteria,
            unresolved=tuple([*admission.ambiguities, *admission.decision_requests, *notes, *carry_notes]),
            evidence_digest=self.evidence_digest,
            admitted=True,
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
