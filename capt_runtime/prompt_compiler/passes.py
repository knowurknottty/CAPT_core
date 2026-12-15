"""Governed three-pass compilation sessions (protocol ``capt.passes/1``).

The runtime compiles an operator request in phases, each a chain of artifacts:

* INTENT: OMNI drafts an execution contract (pass 0), then exactly three
  passes of META critique -> OMNI repair -> deterministic validation, each
  consuming the previous artifact.
* ENGINEERING (only after intent pass 3 AND an explicit operator toggle):
  FORGE drafts and runs three critique -> repair -> validation passes on its
  own chained output; SIGMA then drafts the SDR from FORGE's final artifact
  and runs three passes of its own.

Rules enforced here, by code, never by a model:

* Only the operator answers questions about intent or consequential
  unknowns. A pass that needs one halts *before* its repair step; the
  critique is persisted, so resuming re-uses it (no re-dispatch, no double
  counting). Answers are persisted with provenance and reach every later step
  and the execution prompt. A question that repeats an asked one (same text
  after whitespace normalization) is suppressed and recorded, not re-asked.
* Engineering passes never ask the operator. A finding that would need the
  operator, or a material finding left unrepaired on the last pass, is kept
  as a blocker and as dissent; readiness is refused, never fabricated.
* A pass counts only after validation. Validation conserves every criterion,
  constraint and input (dropped items are restored and the drop recorded),
  rejects a repair that claims a change it did not make ("fake repair"), and
  for SIGMA rejects a repair that drops or renames (case-sensitively) any
  requirement or acceptance-criterion id.
* A pass with no defect needs no change: identical output is a valid repair.

The session is a plain JSON object persisted on the PromptProposal, so a
runtime restart resumes from the ledger alone.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field, replace
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ..contracts import digest
from ..errors import AuthorityViolation
from .engineering import EngineeringCompilation, admit_sdr_text
from .models import (
    STATUS_BLOCKED,
    STATUS_CLARIFICATION,
    STATUS_READY,
    STATUS_REFUSED,
    STATUS_AWAITING_TOGGLE,
    CompilerProvider,
    PromptCompileRequest,
    PromptStageName,
    _dedupe,
    _identity_key,
    _model_text,
)
from .operator_scope import (delegated_by, deletion_clauses, operator_delegations, retention_binding,
                             retention_wider)
from .sdr import build_artifact, normalize_sdr, sdr_strings
from .stages import StructuredStageResult, stage_response_schema

PROTOCOL = "capt.passes/1"
PASSES_PER_PHASE = 3

FINDING_KINDS = ("weak_spot", "omission", "conflict", "unknown")
SEVERITIES = ("material", "minor")
REPAIR_ACTIONS = ("repaired", "declined", "not_applicable")
_MAX_FINDINGS = 24


class PassProtocolError(ValueError):
    """A model response that does not satisfy the pass protocol."""


# -- wire schemas -------------------------------------------------------------

def critique_schema() -> Dict[str, Any]:
    text = {"type": "string"}
    return {
        "type": "object", "additionalProperties": False,
        "required": ["stage", "step", "verdict", "findings"],
        "properties": {
            "stage": {"type": "string", "enum": [s.value for s in PromptStageName]},
            "step": {"type": "string", "enum": ["critique"]},
            "verdict": {"type": "string", "enum": ["defects_found", "no_defects"]},
            "findings": {"type": "array", "items": {
                "type": "object", "additionalProperties": False,
                "required": ["kind", "severity", "target", "detail", "needsOperator", "question"],
                "properties": {
                    "kind": {"type": "string", "enum": list(FINDING_KINDS)},
                    "severity": {"type": "string", "enum": list(SEVERITIES)},
                    "target": text, "detail": text,
                    "needsOperator": {"type": "boolean"},
                    "question": text,
                },
            }},
        },
    }


def repair_schema(stage: PromptStageName) -> Dict[str, Any]:
    schema = stage_response_schema(stage)
    schema = json.loads(json.dumps(schema))
    schema["required"].append("repairs")
    schema["properties"]["repairs"] = {"type": "array", "items": {
        "type": "object", "additionalProperties": False,
        "required": ["findingId", "action", "note"],
        "properties": {
            "findingId": {"type": "string"},
            "action": {"type": "string", "enum": list(REPAIR_ACTIONS)},
            "note": {"type": "string"},
        },
    }}
    return schema


_CRITIQUE_INSTRUCTIONS = {
    PromptStageName.META: (
        "Critique stageContext.artifact, OMNI's current execution contract for the operator request. Do not "
        "rewrite it. Report each weak spot (vague or uncheckable item), omission (something the operator "
        "stated or clearly needs that is missing), conflict (two items that cannot both hold) and unknown "
        "(a fact only the operator can supply). severity is material when the executor could build the wrong "
        "thing or the operator could be harmed by a silent choice; otherwise minor. needsOperator is true "
        "only when the answer depends on the operator's intent, preferences, money, data, people or other "
        "consequential choices; then question is one plain-language question a non-expert can answer, "
        "without project vocabulary. Never ask what stageContext.operatorAnswers already answers. If there "
        "is no defect, return verdict no_defects and an empty findings list; do not invent findings."
    ),
    PromptStageName.FORGE: (
        "Critique stageContext.artifact, your own previous FORGE engineering contract, against the operator "
        "objective, the conserved upstream contract and the bounded repository evidence. Report weak spots, "
        "omissions, conflicts and unknowns as findings. You cannot ask the operator: set needsOperator true "
        "only for a consequential unknown that must stop the design, with the question stated. If there is no "
        "defect, return verdict no_defects and an empty findings list; do not invent findings."
    ),
    PromptStageName.SIGMA: (
        "Critique stageContext.sdr, your own previous Software Design Requirements document, and "
        "stageContext.validation, CAPT's deterministic findings about it. Report weak spots (vague or "
        "uncheckable requirements or criteria), omissions (upstream items, failure modes, operations, "
        "verification), conflicts and unknowns. You cannot ask the operator: set needsOperator true only for "
        "a consequential unknown that must stop the design. If there is no defect, return verdict no_defects "
        "and an empty findings list; do not invent findings."
    ),
}

_REPAIR_PREFIX = (
    "REPAIR STEP of pass {n} of 3. stageContext.artifact is the previous artifact and stageContext.critique "
    "the findings against it (ids F-n). Return the complete repaired artifact (not a diff) and one repairs "
    "entry per finding: repaired (you changed the artifact to fix it), declined (you keep it unchanged; say "
    "why in note) or not_applicable. Claiming repaired without changing the artifact is refused. Keep every "
    "existing success criterion, constraint and input unless the operator's answers retire it; they are "
    "restored if dropped. Use stageContext.operatorAnswers and stageContext.operatorEdits as the operator's own "
    "words. Where stageContext.delegatedDefaults lists a finding, the operator expressly delegated that "
    "reversible choice: pick a sensible default, state it plainly in the artifact, and mark the finding repaired. "
)
_SIGMA_REPAIR_SUFFIX = (
    " Keep every requirement and acceptance-criterion id exactly (case-sensitive); add new ids for new items."
)


# -- session data -------------------------------------------------------------

def new_session(*, software_requested: bool) -> Dict[str, Any]:
    return {
        "protocol": PROTOCOL,
        "passesPerPhase": PASSES_PER_PHASE,
        "phase": "intent",
        "intent": {"passesCompleted": 0, "drafted": False, "artifact": None, "artifactDigest": ""},
        "forge": {"passesCompleted": 0, "drafted": False, "artifactDigest": ""},
        "sigma": {"passesCompleted": 0, "drafted": False, "artifactDigest": "", "sdrDigest": ""},
        "pending": None,
        "questions": [],
        "answers": [],
        "suppressedQuestions": [],
        "software": {"requested": bool(software_requested), "enabled": False, "toggle": None},
        "lineage": [],
        "dissent": [],
        "blockers": [],
        "defects": [],
        "conservation": {"criteria": [], "constraints": [], "inputs": []},
        "metering": {"providerCalls": 0, "estimatedInputTokens": 0, "estimatedOutputTokens": 0,
                     "reportedInputTokens": 0, "reportedOutputTokens": 0, "reportedCalls": 0,
                     "elapsedMs": 0, "costUsd": None},
    }


def session_digest(session: Mapping[str, Any]) -> str:
    return digest(json.loads(json.dumps(session, sort_keys=True)))


def open_questions(session: Mapping[str, Any]) -> List[Dict[str, Any]]:
    return [q for q in session.get("questions", []) if q.get("status") == "open"]


def operator_corpus(original_prompt: str, session: Mapping[str, Any]) -> str:
    """Everything the operator actually said: the request, answers and edits, verbatim."""
    answers = session.get("answers") or []
    edits = session.get("operatorEdits") or []
    if not answers and not edits:
        return original_prompt
    lines = [original_prompt]
    if answers:
        lines += ["", "Operator answers:"]
        for ans in answers:
            lines.append("%s: %s" % (ans["questionId"], ans["answer"]))
    if edits:
        lines += ["", "Operator edits:"]
        for edit in edits:
            lines.append("%s: %s" % (edit["editId"], edit["text"]))
    return "\n".join(lines)


def record_operator_edit(session: Mapping[str, Any], text: str, *, actor_id: str, command_id: str,
                         edited_at: str, revision: int) -> Dict[str, Any]:
    """Persist an operator's edit of the proposed prompt, with provenance. Pure: returns a new session."""
    text = str(text or "").strip()
    if not text:
        raise AuthorityViolation("PROMPT_PROPOSAL_EDIT_EMPTY")
    new = json.loads(json.dumps(session))
    edits = new.setdefault("operatorEdits", [])
    edits.append({
        "editId": "OE-%d" % (len(edits) + 1), "text": text, "textDigest": digest(text),
        "actorId": actor_id, "actorKind": "human", "commandId": command_id, "editedAt": edited_at,
        "proposalRevision": int(revision), "phase": new.get("phase"),
        # Answers recorded before this edit are already reflected in it;
        # later answers are appended verbatim when the prompt is rendered.
        "answersBefore": len(new.get("answers") or []),
    })
    return new


# -- retention fence (QUAD 0016) ---------------------------------------------------

RETENTION_QUESTION = (
    "CAPT retention check: this would permanently delete existing data (\"%s\"). Which data exactly may be "
    "deleted, and what must happen before each deletion? Name the set and the trigger, for example "
    "'only the local copy of each synced note, after its cloud copy is confirmed'. Answer 'do not delete' "
    "to keep everything.")
RETENTION_FOLLOWUP = (
    "CAPT retention check, again: the answer did not name both the data to delete and the event that must "
    "happen first (\"%s\"). Which data exactly, and after what? Or answer 'do not delete'.")
_EDIT_MARK = "(operator edit "


def retention_state(session: Mapping[str, Any]) -> Tuple[str, str]:
    """('none'|'bound'|'declined'|'insufficient', answer text) from the latest retention answer."""
    ids = {q["id"] for q in session.get("questions", []) if q.get("kind") == "retention"}
    answers = [a for a in session.get("answers") or [] if a["questionId"] in ids]
    if not answers:
        return "none", ""
    return retention_binding(answers[-1]["answer"]), answers[-1]["answer"]


def retention_blockers(session: Mapping[str, Any], texts: Sequence[str], where: str) -> List[str]:
    """Readiness blockers for affirmative deletions in ``texts`` the operator has not bound."""
    verdict, binding = retention_state(session)
    out: List[str] = []
    for text in texts:
        for clause in deletion_clauses(text):
            if verdict == "declined":
                line = "[B-RETENTION-DECLINED] %s deletes user data the operator declined to delete: %r" % (where, clause)
            elif verdict != "bound":
                line = ("[B-RETENTION-UNBOUND] %s permanently deletes user data with no operator answer naming the "
                        "deletion set and trigger: %r" % (where, clause))
            elif retention_wider(clause, binding):
                line = ("[B-RETENTION-WIDER] %s deletes more than the operator bound (%r): %r"
                        % (where, binding, clause))
            else:
                continue
            if line not in out:
                out.append(line)
    return out


def _artifact_texts(artifact: Optional[Mapping[str, Any]]) -> List[str]:
    if not artifact:
        return []
    out = [str(artifact.get("outcome") or ""), str(artifact.get("scope") or "")]
    for key in ("constraints", "successCriteria", "outputs"):
        out += [str(x) for x in artifact.get(key) or []]
    return out


def _sdr_behaviour_texts(artifact: Optional[Mapping[str, Any]]) -> List[str]:
    doc = (artifact or {}).get("document") or {}
    return ([str(r.get("statement") or "") for r in doc.get("requirements", [])]
            + [str(a.get("predicate") or "") for a in doc.get("acceptanceCriteria", [])])


def edit_retention(session: Mapping[str, Any], status: str) -> Tuple[Dict[str, Any], str]:
    """Fence an operator edit that deletes user data without a binding. Pure: returns (session, status)."""
    new = json.loads(json.dumps(session))
    new["blockers"] = [b for b in new.get("blockers", []) if _EDIT_MARK not in b]
    latest = (new.get("operatorEdits") or [])[-1]
    found = retention_blockers(new, [latest["text"]], "%s%s)" % (_EDIT_MARK, latest["editId"]))
    fence = new.setdefault("retentionFence", {})
    if found:
        new["blockers"].extend(found)
        fence.setdefault("heldStatus", status)
        return new, "blocked"
    return new, fence.pop("heldStatus", status)


def record_answers(session: Dict[str, Any], answers: Sequence[Mapping[str, Any]], *,
                   actor_id: str, command_id: str, answered_at: str) -> Dict[str, Any]:
    """Validate and persist operator answers. Pure: returns a new session."""
    if not isinstance(answers, (list, tuple)) or not answers:
        raise AuthorityViolation("PROMPT_PROPOSAL_ANSWERS_REQUIRED")
    pending = open_questions(session)
    if not pending:
        raise AuthorityViolation("PROMPT_PROPOSAL_NO_OPEN_QUESTIONS")
    by_id = {q["id"]: q for q in session["questions"]}
    seen: set[str] = set()
    new = json.loads(json.dumps(session))
    questions = {q["id"]: q for q in new["questions"]}
    for item in answers:
        if not isinstance(item, Mapping):
            raise AuthorityViolation("PROMPT_PROPOSAL_ANSWER_INVALID")
        qid = str(item.get("questionId", ""))
        # Ids are exact and case-sensitive: "uq-1-1" is not "UQ-1-1".
        if qid not in by_id:
            raise AuthorityViolation("PROMPT_PROPOSAL_ANSWER_UNKNOWN_QUESTION: %s" % qid[:64])
        if qid in seen:
            raise AuthorityViolation("PROMPT_PROPOSAL_ANSWER_DUPLICATE: %s" % qid)
        if by_id[qid]["status"] != "open":
            raise AuthorityViolation("PROMPT_PROPOSAL_ANSWER_ALREADY_RECORDED: %s" % qid)
        expected = str(item.get("questionDigest") or by_id[qid]["questionDigest"])
        if expected != by_id[qid]["questionDigest"]:
            raise AuthorityViolation("PROMPT_PROPOSAL_ANSWER_QUESTION_MISMATCH: %s" % qid)
        try:
            text = _model_text(str(item.get("answer", "")), "answer")
        except ValueError as exc:
            raise AuthorityViolation("PROMPT_PROPOSAL_ANSWER_INVALID: %s" % exc) from None
        seen.add(qid)
        questions[qid]["status"] = "answered"
        new["answers"].append({
            "questionId": qid, "questionDigest": by_id[qid]["questionDigest"],
            "question": by_id[qid]["question"], "answer": text, "answerDigest": digest(text),
            "actorId": actor_id, "actorKind": "human", "commandId": command_id, "answeredAt": answered_at,
        })
    missing = [q["id"] for q in pending if q["id"] not in seen]
    if missing:
        # All open questions of the halted step are answered together, so the
        # step never resumes on a partial picture (no guessing).
        raise AuthorityViolation("PROMPT_PROPOSAL_ANSWERS_INCOMPLETE: %s" % ", ".join(missing))
    return new


def enable_software(session: Dict[str, Any], *, actor_id: str, command_id: str, at: str) -> Dict[str, Any]:
    # Captain decision 2026-12-11: only a proposal started in software-development
    # mode may enter the engineering phase. A normal proposal never pivots.
    if not session["software"]["requested"]:
        raise AuthorityViolation("PROMPT_PROPOSAL_SOFTWARE_TOGGLE_NOT_SOFTWARE_MODE")
    if session["software"]["enabled"]:
        raise AuthorityViolation("PROMPT_PROPOSAL_SOFTWARE_ALREADY_ENABLED")
    if session.get("phase") != "intent_complete" or session["intent"]["passesCompleted"] != PASSES_PER_PHASE:
        raise AuthorityViolation(
            "PROMPT_PROPOSAL_SOFTWARE_TOGGLE_BEFORE_INTENT_PASS_3: intent passes completed %d of %d"
            % (session["intent"]["passesCompleted"], PASSES_PER_PHASE))
    if open_questions(session):
        raise AuthorityViolation("PROMPT_PROPOSAL_SOFTWARE_TOGGLE_WITH_OPEN_QUESTIONS")
    new = json.loads(json.dumps(session))
    new["software"]["enabled"] = True
    new["software"]["toggle"] = {"actorId": actor_id, "actorKind": "human", "commandId": command_id, "at": at}
    new["phase"] = "engineering"
    return new


# -- engine -------------------------------------------------------------------

@dataclass
class SessionOutcome:
    session: Dict[str, Any]
    status: str
    proposed_prompt: str
    criteria: Tuple[str, ...]
    blocking: Tuple[str, ...]
    unresolved: Tuple[str, ...]
    artifact: Optional[Dict[str, Any]] = None
    stage_results: Dict[PromptStageName, Tuple[StructuredStageResult, str, str, str]] = field(default_factory=dict)


def _norm_q(text: str) -> str:
    return _identity_key(text).casefold()


def _diff(prev: Optional[Mapping[str, Any]], new: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    prev = prev or {}
    new = new or {}
    out: Dict[str, Any] = {}
    for key in sorted(set(prev) | set(new)):
        a, b = prev.get(key), new.get(key)
        if a == b:
            continue
        if isinstance(a, list) or isinstance(b, list):
            la = [json.dumps(x, sort_keys=True) if not isinstance(x, str) else x for x in (a or [])]
            lb = [json.dumps(x, sort_keys=True) if not isinstance(x, str) else x for x in (b or [])]
            out[key] = {"added": [x for x in lb if x not in la], "removed": [x for x in la if x not in lb]}
        else:
            out[key] = {"from": a, "to": b}
    return out


def _parse_critique(stage: PromptStageName, output: Mapping[str, Any], pass_no: int) -> Dict[str, Any]:
    if not isinstance(output, Mapping):
        raise PassProtocolError("critique output must be an object")
    allowed = {"stage", "step", "verdict", "findings"}
    if set(output) - allowed or allowed - set(output):
        raise PassProtocolError("critique keys must be exactly %s" % sorted(allowed))
    if output["stage"] != stage.value or output["step"] != "critique":
        raise PassProtocolError("critique stage/step identity mismatch")
    if output["verdict"] not in ("defects_found", "no_defects"):
        raise PassProtocolError("critique verdict invalid")
    raw = output["findings"]
    if not isinstance(raw, list) or len(raw) > _MAX_FINDINGS:
        raise PassProtocolError("critique findings must be a bounded list")
    findings = []
    for n, item in enumerate(raw, 1):
        if not isinstance(item, Mapping) or set(item) != {"kind", "severity", "target", "detail",
                                                          "needsOperator", "question"}:
            raise PassProtocolError("critique finding %d has the wrong keys" % n)
        if item["kind"] not in FINDING_KINDS or item["severity"] not in SEVERITIES:
            raise PassProtocolError("critique finding %d kind/severity invalid" % n)
        if not isinstance(item["needsOperator"], bool):
            raise PassProtocolError("critique finding %d needsOperator must be boolean" % n)
        question = str(item["question"] or "").strip()
        if item["needsOperator"] and not question:
            raise PassProtocolError("critique finding %d needs the operator but asks nothing" % n)
        findings.append({
            # Ids are assigned by CAPT, never by the model.
            "id": "F-%d" % n,
            "kind": item["kind"], "severity": item["severity"],
            "target": _model_text(str(item["target"] or "-"), "target"),
            "detail": _model_text(str(item["detail"] or "-"), "detail"),
            "needsOperator": item["needsOperator"],
            "question": _model_text(question, "question") if question else "",
        })
    if output["verdict"] == "no_defects" and findings:
        raise PassProtocolError("critique says no_defects but lists findings")
    if output["verdict"] == "defects_found" and not findings:
        raise PassProtocolError("critique says defects_found but lists none")
    return {"pass": pass_no, "verdict": output["verdict"], "findings": findings}


def _split_repair(stage: PromptStageName, output: Mapping[str, Any]) -> Tuple[StructuredStageResult, List[Dict[str, str]]]:
    if not isinstance(output, Mapping) or "repairs" not in output:
        raise PassProtocolError("repair output must include repairs")
    raw = output["repairs"]
    body = {k: v for k, v in output.items() if k != "repairs"}
    result = StructuredStageResult.from_model_output(body)
    if result.stage is not stage:
        raise PassProtocolError("repair stage identity mismatch")
    if not isinstance(raw, list) or len(raw) > _MAX_FINDINGS:
        raise PassProtocolError("repairs must be a bounded list")
    repairs = []
    for item in raw:
        if not isinstance(item, Mapping) or set(item) != {"findingId", "action", "note"}:
            raise PassProtocolError("repair entry has the wrong keys")
        if item["action"] not in REPAIR_ACTIONS:
            raise PassProtocolError("repair action invalid")
        repairs.append({"findingId": str(item["findingId"]), "action": item["action"],
                        "note": str(item["note"] or "")[:2048]})
    return result, repairs


class PassEngine:
    """Advances one session as far as it can go without the operator."""

    def __init__(self, runner: Any, provider: CompilerProvider) -> None:
        self._runner = runner
        self._provider = provider
        # The step being dispatched, for sanitized failure evidence (G03).
        self.current_step: Optional[Dict[str, Any]] = None

    # -- dispatch ------------------------------------------------------------

    def _call(self, session: Dict[str, Any], stage: PromptStageName, request: PromptCompileRequest, *,
              step: str, pass_no: int, instructions: str, schema: Mapping[str, Any],
              current_prompt: str, context: Mapping[str, Any]) -> Tuple[Mapping[str, Any], Dict[str, Any]]:
        started = time.monotonic()
        self.current_step = {"stage": stage.value, "step": step, "passNo": pass_no}
        output, meter = self._runner.dispatch(
            stage, request, self._provider, step=step, pass_no=pass_no, instructions=instructions,
            schema=schema, current_prompt=current_prompt, stage_context=context,
        )
        meter["elapsedMs"] = int((time.monotonic() - started) * 1000)
        m = session["metering"]
        m["providerCalls"] += 1
        m["estimatedInputTokens"] += meter.get("estimatedInputTokens", 0)
        m["estimatedOutputTokens"] += meter.get("estimatedOutputTokens", 0)
        if meter.get("reportedInputTokens") is not None:
            m["reportedCalls"] += 1
            m["reportedInputTokens"] += int(meter.get("reportedInputTokens") or 0)
            m["reportedOutputTokens"] += int(meter.get("reportedOutputTokens") or 0)
        if meter.get("costUsd") is not None:
            m["costUsd"] = round(float(m["costUsd"] or 0.0) + float(meter["costUsd"]), 8)
        m["elapsedMs"] += meter["elapsedMs"]
        return output, meter

    def _lineage(self, session: Dict[str, Any], **entry: Any) -> None:
        entry["seq"] = len(session["lineage"]) + 1
        entry.setdefault("provider", self._provider.provider_id)
        entry.setdefault("model", self._provider.model)
        session["lineage"].append(entry)

    def _no_repair(self, session: Dict[str, Any], phase: str, stage: str, k: int, artifact_digest: str) -> None:
        self._lineage(session, phase=phase, stage=stage, passNo=k, step="validate",
                      inputDigest=artifact_digest, outputDigest=artifact_digest, repairs=[],
                      diff={}, meter=None,
                      validation={"ok": True, "defects": [], "notes": [
                          "critique found no defect; no repair dispatched; artifact carried forward unchanged"],
                          "unaddressedMaterial": []})

    # -- intent phase --------------------------------------------------------

    def _ask(self, session: Dict[str, Any], pass_no: int, findings: Sequence[Mapping[str, Any]],
             corpus: str = "") -> List[str]:
        asked = {_norm_q(q["question"]): q["id"] for q in session["questions"]}
        new_ids = []
        n = sum(1 for q in session["questions"] if q["pass"] == pass_no)
        delegations = operator_delegations(corpus) if corpus else []
        for finding in findings:
            if not finding.get("needsOperator"):
                continue
            delegation = delegated_by(finding, delegations)
            if delegation is not None:
                # QUAD Dogfood R2: the operator expressly delegated this reversible
                # choice. Record it (with the operator's exact words) for the
                # repair to choose and state a default; do not block on it.
                session.setdefault("delegatedDefaults", []).append({
                    "pass": pass_no, "findingId": finding.get("id", ""), "question": finding["question"],
                    "delegationSpan": delegation.span,
                    "scope": "generic" if delegation.topic is None else "topic",
                    "disposition": "delegated_reversible_default"})
                continue
            key = _norm_q(finding["question"])
            if key in asked:
                session["suppressedQuestions"].append({
                    "pass": pass_no, "findingId": finding["id"], "question": finding["question"],
                    "duplicateOf": asked[key]})
                continue
            n += 1
            qid = "UQ-%d-%d" % (pass_no, n)
            session["questions"].append({
                "id": qid, "pass": pass_no, "findingId": finding.get("id", ""),
                "kind": finding.get("kind", "unknown"), "question": finding["question"],
                "questionDigest": digest(finding["question"]), "status": "open"})
            asked[key] = qid
            new_ids.append(qid)
        return new_ids

    @staticmethod
    def _edits_context(session: Mapping[str, Any]) -> List[Dict[str, str]]:
        return [{"editId": e["editId"], "text": e["text"]} for e in session.get("operatorEdits") or []]

    def _answers_context(self, session: Mapping[str, Any]) -> List[Dict[str, str]]:
        return [{"questionId": a["questionId"], "question": a["question"], "answer": a["answer"]}
                for a in session["answers"]]

    def run_intent(self, session: Dict[str, Any], request: PromptCompileRequest) -> None:
        """Run OMNI draft and META/OMNI passes until done or the operator is needed."""
        intent = session["intent"]
        while True:
            if open_questions(session):
                return
            if not intent["drafted"]:
                self._omni_draft(session, request)
                if open_questions(session):
                    return
                continue
            k = intent["passesCompleted"] + 1
            if k > PASSES_PER_PHASE:
                if self._retention_fence(session, request):
                    return
                session["phase"] = "intent_complete"
                session["pending"] = None
                return
            pending = session.get("pending")
            if pending and pending.get("phase") == "intent" and pending.get("pass") == k:
                critique = pending["critique"]
            else:
                critique = self._critique(session, request, PromptStageName.META, k, intent["artifact"])
                if critique is None:
                    return
                session["pending"] = {"phase": "intent", "pass": k, "step": "repair", "critique": critique}
                if self._ask(session, k, critique["findings"],
                             operator_corpus(request.original_prompt, session)):
                    return
            if not critique["findings"]:
                # No defect found: nothing to repair, and no repair is faked.
                self._no_repair(session, "intent", "OMNI", k, intent["artifactDigest"])
                intent["passesCompleted"] = k
            elif not self._omni_repair(session, request, k, critique):
                return
            session["pending"] = None

    def _retention_fence(self, session: Dict[str, Any], request: PromptCompileRequest) -> bool:
        """QUAD 0016: ask CAPT's own retention question before intent can complete. True if asked."""
        texts = [operator_corpus(request.original_prompt, session), *_artifact_texts(session["intent"]["artifact"])]
        clauses = [c for t in texts for c in deletion_clauses(t)]
        if not clauses:
            return False
        verdict, _binding = retention_state(session)
        if verdict in ("none", "insufficient"):
            # Never delegated and never model-authored: the question text is CAPT's.
            text = (RETENTION_QUESTION if verdict == "none" else RETENTION_FOLLOWUP) % clauses[0][:160]
            n = sum(1 for q in session["questions"] if q["pass"] == PASSES_PER_PHASE) + 1
            session["questions"].append({
                "id": "UQ-%d-%d" % (PASSES_PER_PHASE, n), "pass": PASSES_PER_PHASE, "findingId": "capt-retention",
                "kind": "retention", "question": text, "questionDigest": digest(text), "status": "open"})
            return True
        for line in retention_blockers(session, _artifact_texts(session["intent"]["artifact"]), "intent artifact"):
            if line not in session["blockers"]:
                session["blockers"].append(line)
        if verdict == "declined":
            for line in retention_blockers(session, [operator_corpus(request.original_prompt, session)],
                                           "operator request"):
                if line not in session["blockers"]:
                    session["blockers"].append(line)
        return False

    def _omni_draft(self, session: Dict[str, Any], request: PromptCompileRequest) -> None:
        context = {"operatorAnswers": self._answers_context(session),
                   "operatorEdits": self._edits_context(session)}
        output, meter = self._call(
            session, PromptStageName.OMNI, request, step="draft", pass_no=0,
            instructions=self._runner.instructions(PromptStageName.OMNI), schema=stage_response_schema(PromptStageName.OMNI),
            current_prompt=request.original_prompt, context=context)
        result = StructuredStageResult.from_model_output(output)
        if result.stage is not PromptStageName.OMNI:
            raise PassProtocolError("OMNI draft stage identity mismatch")
        artifact = result.as_context()
        intent = session["intent"]
        intent.update(drafted=True, artifact=artifact, artifactDigest=digest(artifact))
        self._conserve(session, artifact)
        self._lineage(session, phase="intent", stage="OMNI", passNo=0, step="draft",
                      inputDigest=digest(request.original_prompt), outputDigest=intent["artifactDigest"],
                      diff=_diff(None, artifact), meter=meter, validation={"ok": True, "notes": []})
        # OMNI's own blocking questions are operator questions, asked before pass 1.
        self._ask(session, 0, [{"id": "draft", "kind": "unknown", "needsOperator": True, "question": q}
                               for q in result.blocking_questions],
                  operator_corpus(request.original_prompt, session))

    def _critique(self, session: Dict[str, Any], request: PromptCompileRequest, stage: PromptStageName,
                  k: int, artifact: Any, extra: Optional[Mapping[str, Any]] = None) -> Optional[Dict[str, Any]]:
        context: Dict[str, Any] = {"artifact": artifact, "pass": k, "passesPerPhase": PASSES_PER_PHASE,
                                   "operatorAnswers": self._answers_context(session),
                                   "operatorEdits": self._edits_context(session),
                                   "delegatedDefaults": list(session.get("delegatedDefaults") or []),
                                   "openDissent": [d for d in session["dissent"] if d.get("stage") == stage.value]}
        if extra:
            context.update(extra)
        output, meter = self._call(
            session, stage, request, step="critique", pass_no=k,
            instructions=_CRITIQUE_INSTRUCTIONS[stage], schema=critique_schema(),
            current_prompt=request.original_prompt, context=context)
        critique = _parse_critique(stage, output, k)
        critique["critiqueDigest"] = digest(critique["findings"])
        phase = "intent" if stage is PromptStageName.META else stage.value.lower()
        self._lineage(session, phase=phase, stage=stage.value, passNo=k, step="critique",
                      inputDigest=digest(artifact), outputDigest=critique["critiqueDigest"],
                      verdict=critique["verdict"], findings=critique["findings"], meter=meter)
        return critique

    def _conserve(self, session: Dict[str, Any], artifact: Dict[str, Any]) -> Dict[str, List[str]]:
        """Restore any conserved item the artifact dropped; record what was restored."""
        cons = session["conservation"]
        restored: Dict[str, List[str]] = {}
        for key, wire in (("criteria", "successCriteria"), ("constraints", "constraints"), ("inputs", "inputs")):
            present = list(artifact.get(wire) or [])
            keys = {_identity_key(x) for x in present}
            dropped = [x for x in cons[key] if _identity_key(x) not in keys]
            if dropped:
                restored[key] = dropped
                artifact[wire] = present + dropped
            cons[key] = list(_dedupe([*cons[key], *artifact.get(wire, [])]))
        return restored

    def _validate_repair(self, prev_digest: str, new_digest: str, critique: Mapping[str, Any],
                         repairs: Sequence[Mapping[str, str]], k: int, stage: str,
                         session: Dict[str, Any], prev_artifact: Optional[Mapping[str, Any]] = None,
                         new_artifact: Optional[Mapping[str, Any]] = None
                         ) -> Tuple[List[str], List[str], List[str]]:
        """(defects, notes, unaddressed material finding ids)."""
        defects: List[str] = []
        notes: List[str] = []
        ids = {f["id"]: f for f in critique["findings"]}
        # Council P1-4: a claimed repair whose finding names a checkable target
        # (an artifact field or a requirement/criterion id) that did not change
        # is not counted as a repair. This is a structural check only; it does
        # not judge whether a change that DID touch the target is adequate.
        untouched = set()
        operator_answered = _operator_resolved(session, k) if stage == "OMNI" else {}
        for r in repairs:
            f = ids.get(r["findingId"])
            # An operator-answered finding is resolved by the operator's own
            # words, whichever field the repair used to carry them.
            if f is None or r["action"] != "repaired" or r["findingId"] in operator_answered:
                continue
            target_changed = _target_changed(prev_artifact, new_artifact, str(f.get("target") or ""))
            if target_changed is False:
                untouched.add(r["findingId"])
                notes.append("[W-PASS-REPAIR-TARGET-UNTOUCHED] %s pass %d claims %s repaired but its target %r "
                             "is unchanged; not counted as a repair" % (stage, k, r["findingId"], f["target"]))
                if f["severity"] == "material":
                    # A later critique finding nothing does not resolve it: the
                    # claimed repair never touched the material defect.
                    session["blockers"].append(
                        "Material finding %s (%s pass %d) was claimed repaired but its target %r is unchanged"
                        % (r["findingId"], stage, k, f["target"]))
        claimed = [r for r in repairs if r["action"] == "repaired"]
        for r in repairs:
            if r["findingId"] not in ids:
                defects.append("[E-PASS-REPAIR-UNKNOWN-FINDING] %s pass %d repairs unknown finding %r"
                               % (stage, k, r["findingId"]))
        if claimed and new_digest == prev_digest:
            defects.append("[E-PASS-FAKE-REPAIR] %s pass %d claims %d repair(s) but the artifact is unchanged"
                           % (stage, k, len(claimed)))
        if not critique["findings"] and new_digest != prev_digest:
            notes.append("%s pass %d changed the artifact although the critique found no defect" % (stage, k))
        answered = _operator_resolved(session, k) if stage == "OMNI" else {}
        resolved_by_operator = []
        unaddressed = []
        for fid, f in ids.items():
            action = next((r for r in repairs if r["findingId"] == fid), None)
            if fid in untouched:
                action = {"findingId": fid, "action": "claimed_repair_target_unchanged",
                          "note": (action or {}).get("note", "")}
            if (action is None or action["action"] != "repaired") and fid in answered:
                # The operator answered this unknown (directly, or it repeats an
                # answered question); the answer is carried verbatim. Not dissent.
                resolved_by_operator.append({"findingId": fid, "questionId": answered[fid]})
                continue
            if action is None or action["action"] != "repaired":
                session["dissent"].append({
                    "stage": stage, "pass": k, "findingId": fid, "kind": f["kind"], "severity": f["severity"],
                    "target": f["target"], "detail": f["detail"],
                    "disposition": action["action"] if action else "unaddressed",
                    "note": action["note"] if action else ""})
                if f["severity"] == "material":
                    unaddressed.append(fid)
        if resolved_by_operator:
            notes.append("resolved by operator answers: %s" % json.dumps(resolved_by_operator, sort_keys=True))
        return defects, notes, unaddressed

    def _omni_repair(self, session: Dict[str, Any], request: PromptCompileRequest, k: int,
                     critique: Mapping[str, Any]) -> bool:
        intent = session["intent"]
        prev = intent["artifact"]
        context = {"artifact": prev, "critique": critique["findings"], "pass": k,
                   "operatorAnswers": self._answers_context(session),
                   "operatorEdits": self._edits_context(session),
                   "delegatedDefaults": [d for d in session.get("delegatedDefaults") or [] if d["pass"] == k]}
        output, meter = self._call(
            session, PromptStageName.OMNI, request, step="repair", pass_no=k,
            instructions=_REPAIR_PREFIX.format(n=k) + self._runner.instructions(PromptStageName.OMNI),
            schema=repair_schema(PromptStageName.OMNI), current_prompt=request.original_prompt, context=context)
        result, repairs = _split_repair(PromptStageName.OMNI, output)
        artifact = result.as_context()
        raw_digest = digest(artifact)
        raw_artifact = json.loads(json.dumps(artifact))
        restored = self._conserve(session, artifact)
        new_digest = digest(artifact)
        defects, notes, unaddressed = self._validate_repair(
            intent["artifactDigest"], raw_digest, critique, repairs, k, "OMNI", session,
            prev_artifact=prev, new_artifact=raw_artifact)
        if restored:
            notes.append("dropped items restored by conservation: %s" % json.dumps(restored, sort_keys=True))
        self._lineage(session, phase="intent", stage="OMNI", passNo=k, step="repair",
                      inputDigest=intent["artifactDigest"], outputDigest=new_digest, repairs=repairs,
                      diff=_diff(prev, artifact), meter=meter,
                      validation={"ok": not defects, "defects": defects, "notes": notes,
                                  "restored": restored, "unaddressedMaterial": unaddressed})
        if defects:
            session["defects"].extend(defects)
            session["phase"] = "refused"
            return False
        intent.update(artifact=artifact, artifactDigest=new_digest, passesCompleted=k)
        if k == PASSES_PER_PHASE:
            session["blockers"].extend(
                "Unrepaired material finding %s from intent pass %d remains open" % (fid, k) for fid in unaddressed)
        # New blocking questions from the repair halt before the next pass.
        self._ask(session, k, [{"id": "repair", "kind": "unknown", "needsOperator": True, "question": q}
                               for q in result.blocking_questions],
                  operator_corpus(request.original_prompt, session))
        return True

    # -- engineering phase ---------------------------------------------------

    def run_engineering(self, session: Dict[str, Any], request: PromptCompileRequest,
                        corpus: str) -> Tuple[Optional[Dict[str, Any]], EngineeringCompilation, str]:
        """FORGE draft + 3 passes, SIGMA draft + 3 passes. Returns (artifact, engineering, prompt)."""
        if session.get("phase") != "engineering" or not session["software"]["enabled"]:
            raise AuthorityViolation("PROMPT_PROPOSAL_ENGINEERING_NOT_ENABLED")
        cons = session["conservation"]
        engineering = EngineeringCompilation(corpus, request.target_root)
        engineering.seed(criteria=cons["criteria"], constraints=cons["constraints"], inputs=cons["inputs"])
        intent_prompt = render_intent_prompt(request.original_prompt, session)
        prompt = intent_prompt
        forge_result, prompt = self._engineering_stage(session, request, engineering, PromptStageName.FORGE,
                                                       prompt, PromptStageName.OMNI)
        if session["phase"] == "refused" or forge_result is None:
            return None, engineering, prompt
        sigma_result, prompt, artifact = self._sigma_stage(session, request, engineering, prompt, corpus)
        for line in retention_blockers(session, _sdr_behaviour_texts(artifact), "SDR"):
            if line not in session["blockers"]:
                session["blockers"].append(line)
        session["phase"] = "refused" if session["phase"] == "refused" else "complete"
        return artifact, engineering, prompt

    def _engineering_stage(self, session, request, engineering, stage, prompt, upstream):
        key = stage.value.lower()
        state = session[key]
        context = dict(engineering.stage_context(stage, tuple(session["conservation"]["criteria"]), upstream))
        context["operatorAnswers"] = self._answers_context(session)
        context["operatorEdits"] = self._edits_context(session)
        output, meter = self._call(session, stage, request, step="draft", pass_no=0,
                                   instructions=self._runner.instructions(stage),
                                   schema=stage_response_schema(stage), current_prompt=prompt, context=context)
        result = StructuredStageResult.from_model_output(output)
        step = engineering.admit(stage, prompt, result)
        artifact = result.as_context()
        self._lineage(session, phase=key, stage=stage.value, passNo=0, step="draft",
                      inputDigest=digest(prompt), outputDigest=digest(artifact), diff=_diff(None, artifact),
                      evidenceDigest=step.evidence_digest, meter=meter,
                      validation={"ok": step.admitted, "notes": list(step.unresolved)})
        self._engineering_blockers(session, stage, step)
        if not step.admitted:
            session["defects"].append("%s draft output was not admitted" % stage.value)
            session["phase"] = "refused"
            return None, prompt
        state.update(drafted=True, artifactDigest=digest(artifact))
        prompt = step.prompt
        for k in range(1, PASSES_PER_PHASE + 1):
            critique = self._critique(session, request, stage, k, artifact,
                                      extra={"conservedContract": context.get("conservedContract")})
            self._engineering_questions(session, stage, k, critique)
            if not critique["findings"]:
                self._no_repair(session, key, stage.value, k, digest(artifact))
                state.update(passesCompleted=k, artifactDigest=digest(artifact))
                continue
            repair_ctx = dict(context)
            repair_ctx.update(artifact=artifact, critique=critique["findings"], **{"pass": k})
            output, meter = self._call(
                session, stage, request, step="repair", pass_no=k,
                instructions=_REPAIR_PREFIX.format(n=k) + self._runner.instructions(stage),
                schema=repair_schema(stage), current_prompt=prompt, context=repair_ctx)
            result, repairs = _split_repair(stage, output)
            new_artifact = result.as_context()
            step = engineering.admit(stage, prompt, result)
            defects, notes, unaddressed = self._validate_repair(
                digest(artifact), digest(new_artifact), critique, repairs, k, stage.value, session,
                prev_artifact=artifact, new_artifact=new_artifact)
            if not step.admitted:
                defects.append("[E-PASS-NOT-ADMITTED] %s pass %d repair failed deterministic admission" % (stage.value, k))
            self._lineage(session, phase=key, stage=stage.value, passNo=k, step="repair",
                          inputDigest=digest(artifact), outputDigest=digest(new_artifact), repairs=repairs,
                          diff=_diff(artifact, new_artifact), evidenceDigest=step.evidence_digest, meter=meter,
                          validation={"ok": not defects, "defects": defects, "notes": [*notes, *step.unresolved],
                                      "unaddressedMaterial": unaddressed})
            self._engineering_blockers(session, stage, step)
            if defects:
                session["defects"].extend(defects)
                session["phase"] = "refused"
                return None, prompt
            artifact = new_artifact
            prompt = step.prompt
            state.update(passesCompleted=k, artifactDigest=digest(artifact))
            if k == PASSES_PER_PHASE:
                session["blockers"].extend(
                    "Unrepaired material %s finding %s from pass %d" % (stage.value, fid, k) for fid in unaddressed)
        return result, prompt

    @staticmethod
    def _engineering_blockers(session, stage, step) -> None:
        for item in step.decision_requests:
            if item not in session["blockers"]:
                session["blockers"].append(item)

    def _engineering_questions(self, session, stage, k, critique) -> None:
        for f in critique["findings"]:
            if f["needsOperator"]:
                text = "%s pass %d needs an operator decision it may not take itself: %s" % (stage.value, k, f["question"])
                # Engineering never asks the operator mid-flight; the unknown
                # is preserved and readiness is refused.
                if text not in session["blockers"]:
                    session["blockers"].append(text)

    def _sigma_stage(self, session, request, engineering, prompt, corpus):
        stage = PromptStageName.SIGMA
        state = session["sigma"]
        context = dict(engineering.stage_context(stage, tuple(engineering.conserved["criteria"]), PromptStageName.FORGE))
        context["operatorAnswers"] = self._answers_context(session)
        context["operatorEdits"] = self._edits_context(session)
        output, meter = self._call(session, stage, request, step="draft", pass_no=0,
                                   instructions=self._runner.instructions(stage),
                                   schema=stage_response_schema(stage), current_prompt=prompt, context=context)
        result = StructuredStageResult.from_model_output(output)
        step = engineering.admit(stage, prompt, result)
        artifact, validation = self._sdr(result, engineering, corpus, refused=not step.admitted)
        self._lineage(session, phase="sigma", stage="SIGMA", passNo=0, step="draft",
                      inputDigest=digest(prompt), outputDigest=artifact.get("documentDigest") or digest(None),
                      diff=_diff(None, artifact.get("document")), evidenceDigest=step.evidence_digest, meter=meter,
                      validation={"ok": step.admitted, "sdrStatus": artifact["status"],
                                  "defects": artifact["defects"], "blockers": artifact["blockers"]})
        self._engineering_blockers(session, stage, step)
        if not step.admitted:
            session["defects"].append("SIGMA draft output was not admitted")
            session["phase"] = "refused"
            return None, prompt, artifact
        state.update(drafted=True, artifactDigest=artifact["documentDigest"])
        prompt = step.prompt
        for k in range(1, PASSES_PER_PHASE + 1):
            critique = self._critique(session, request, stage, k, artifact.get("document"),
                                      extra={"sdr": artifact.get("document"),
                                             "validation": {"status": artifact["status"],
                                                            "defects": artifact["defects"],
                                                            "blockers": artifact["blockers"]},
                                             "conservedContract": context.get("conservedContract")})
            self._engineering_questions(session, stage, k, critique)
            if not critique["findings"]:
                self._no_repair(session, "sigma", "SIGMA", k, artifact.get("documentDigest", ""))
                state.update(passesCompleted=k, artifactDigest=artifact["documentDigest"],
                             sdrDigest=artifact["documentDigest"])
                continue
            repair_ctx = dict(context)
            repair_ctx.update(artifact=artifact.get("document"), critique=critique["findings"],
                              validation={"defects": artifact["defects"], "blockers": artifact["blockers"]},
                              **{"pass": k})
            output, meter = self._call(
                session, stage, request, step="repair", pass_no=k,
                instructions=_REPAIR_PREFIX.format(n=k) + self._runner.instructions(stage) + _SIGMA_REPAIR_SUFFIX,
                schema=repair_schema(stage), current_prompt=prompt, context=repair_ctx)
            new_result, repairs = _split_repair(stage, output)
            step = engineering.admit(stage, prompt, new_result)
            new_artifact, new_validation = self._sdr(new_result, engineering, corpus, refused=not step.admitted)
            defects, notes, unaddressed = self._validate_repair(
                artifact.get("documentDigest", ""), new_artifact.get("documentDigest", ""), critique, repairs, k,
                "SIGMA", session, prev_artifact=artifact.get("document"), new_artifact=new_artifact.get("document"))
            defects.extend(_id_conservation(artifact.get("document"), new_artifact.get("document"), k))
            if not step.admitted:
                defects.append("[E-PASS-NOT-ADMITTED] SIGMA pass %d repair failed deterministic admission" % k)
            if new_artifact["status"] == "invalid":
                defects.append("[E-PASS-SDR-INVALID] SIGMA pass %d SDR is invalid: %s"
                               % (k, "; ".join(new_artifact["defects"][:4])))
            self._lineage(session, phase="sigma", stage="SIGMA", passNo=k, step="repair",
                          inputDigest=artifact.get("documentDigest", ""),
                          outputDigest=new_artifact.get("documentDigest", ""), repairs=repairs,
                          diff=_diff(artifact.get("document"), new_artifact.get("document")),
                          evidenceDigest=step.evidence_digest, meter=meter,
                          validation={"ok": not defects, "defects": defects, "notes": notes,
                                      "sdrStatus": new_artifact["status"], "blockers": new_artifact["blockers"],
                                      "unaddressedMaterial": unaddressed})
            self._engineering_blockers(session, stage, step)
            if defects:
                session["defects"].extend(defects)
                session["phase"] = "refused"
                return None, prompt, new_artifact
            artifact, validation, result = new_artifact, new_validation, new_result
            prompt = step.prompt
            state.update(passesCompleted=k, artifactDigest=artifact["documentDigest"],
                         sdrDigest=artifact["documentDigest"])
            if k == PASSES_PER_PHASE:
                session["blockers"].extend(
                    "Unrepaired material SIGMA finding %s from pass %d" % (fid, k) for fid in unaddressed)
        return result, prompt, artifact

    @staticmethod
    def _sdr(result, engineering, corpus, *, refused):
        extra_defects: List[str] = []
        decisions: Tuple[str, ...] = ()
        if refused:
            extra_defects.append("[E-SDR-STAGE-REFUSED] SIGMA output was refused by admission")
        raw = result.sdr
        if raw is not None:
            doc, _ = normalize_sdr(raw)
            lexical, decisions = admit_sdr_text(corpus, sdr_strings(doc))
            extra_defects.extend(lexical)
        conserved = engineering.conserved
        return build_artifact(
            None if refused else raw, original_prompt=corpus,
            conserved_criteria=conserved["criteria"], conserved_constraints=conserved["constraints"],
            conserved_inputs=conserved["inputs"], extra_defects=extra_defects, extra_blockers=decisions)


def _operator_resolved(session: Mapping[str, Any], k: int) -> Dict[str, str]:
    """findingId -> answered question id, for critique pass ``k``'s operator questions."""
    answered = {q["id"] for q in session["questions"] if q.get("status") == "answered"}
    out = {q["findingId"]: q["id"] for q in session["questions"]
           if q["pass"] == k and q["id"] in answered and q.get("findingId")}
    for sup in session.get("suppressedQuestions", []):
        if sup["pass"] == k and sup.get("duplicateOf") in answered:
            out[sup["findingId"]] = sup["duplicateOf"]
    return out


def _target_changed(prev: Optional[Mapping[str, Any]], new: Optional[Mapping[str, Any]],
                    target: str) -> Optional[bool]:
    """True/False when ``target`` names a field or record id we can compare; None otherwise."""
    if prev is None or new is None or not target:
        return None
    if target in prev or target in new:
        return prev.get(target) != new.get(target)
    for name in ("requirements", "acceptanceCriteria", "assumptions", "openQuestions", "decisions"):
        before = {r.get("id"): r for r in (prev.get(name) or []) if isinstance(r, Mapping)}
        after = {r.get("id"): r for r in (new.get(name) or []) if isinstance(r, Mapping)}
        if target in before or target in after:
            return before.get(target) != after.get(target)
    return None


def _id_conservation(prev: Optional[Mapping[str, Any]], new: Optional[Mapping[str, Any]], k: int) -> List[str]:
    if not prev:
        return []
    out = []
    new = new or {}
    for name in ("requirements", "acceptanceCriteria"):
        before = [r["id"] for r in prev.get(name, [])]
        after = {r["id"] for r in new.get(name, [])}
        for rid in before:
            if rid not in after:
                folded = [a for a in after if a.casefold() == rid.casefold()]
                hint = " (renamed to %r; ids are case-sensitive)" % folded[0] if folded else ""
                out.append("[E-PASS-ID-DROPPED] SIGMA pass %d dropped %s id %s%s" % (k, name, rid, hint))
    return out


# -- rendering ----------------------------------------------------------------

def render_intent_prompt(original_prompt: str, session: Mapping[str, Any]) -> str:
    """Execution prompt from the final intent artifact, with operator answers verbatim."""
    from .stages import render_execution_prompt
    artifact = session["intent"]["artifact"]
    if not artifact and not session.get("operatorEdits"):
        return original_prompt
    if artifact:
        result = StructuredStageResult.from_model_output({**artifact, "requestedCapabilities": []})
        prompt = render_execution_prompt(original_prompt, result, original_prompt=original_prompt)
    else:
        prompt = original_prompt
    answers = list(session.get("answers") or [])
    edits = session.get("operatorEdits") or []
    if edits:
        # QUAD Dogfood R2: the operator's latest edit IS the prompt. The compiler
        # never rewrites it; answers given after the edit are appended verbatim.
        latest = edits[-1]
        prompt = latest["text"]
        answers = answers[int(latest.get("answersBefore", 0)):]
    if answers:
        lines = ["Operator answers (verbatim; these are the operator's decisions):"]
        lines += ["- %s %s -> %s" % (a["questionId"], a["question"], a["answer"]) for a in answers]
        prompt = prompt + "\n\n" + "\n".join(lines)
    delegated = session.get("delegatedDefaults") or []
    if delegated:
        lines = ["Choices the operator delegated (reversible defaults; the operator may change any of them):"]
        lines += ["- %s (delegated by the operator: \"%s\")" % (d["question"], d["delegationSpan"])
                  for d in delegated]
        prompt = prompt + "\n\n" + "\n".join(lines)
    return prompt


def sdr_handoff_block(artifact: Mapping[str, Any]) -> str:
    """Deterministic execution handoff for an SDR. The executor must receive this verbatim.

    It carries the canonical document digest and every requirement and
    acceptance criterion with its exact id, plus assumptions, exclusions,
    open questions, decisions and tradeoffs. Execution refuses an approved
    prompt that does not contain this block byte-for-byte.
    """
    doc = artifact.get("document") or {}
    lines = ["=== CAPT SDR HANDOFF (do not edit) ===",
             "SDR digest: %s" % artifact.get("documentDigest", ""),
             "SDR schema: %s" % artifact.get("schemaVersion", ""),
             "Build exactly these requirements. Each acceptance criterion is the test of done.",
             "Requirements:"]
    for req in doc.get("requirements", []):
        lines.append("- %s [%s, %s] %s (criteria: %s)" % (
            req["id"], req["kind"], req["priority"], req["statement"], ", ".join(req["criteria"])))
    lines.append("Acceptance criteria:")
    for ac in doc.get("acceptanceCriteria", []):
        lines.append("- %s %s | method: %s | threshold: %s" % (
            ac["id"], ac["predicate"], ac["method"], ac["threshold"] or "unspecified"))
    for title, rows, fmt in (
        ("Assumptions (unconfirmed; stop if one is wrong)", doc.get("assumptions", []),
         lambda a: "%s %s" % (a["id"], a["statement"])),
        ("Exclusions (do not build)", doc.get("exclusions", []),
         lambda e: "%s: %s" % (e["capability"], e["reason"])),
        ("Open questions", doc.get("openQuestions", []),
         lambda q: "%s%s %s" % (q["id"], " (BLOCKING)" if q["blocking"] else "", q["question"])),
        ("Decisions", doc.get("decisions", []),
         lambda d: "%s [%s] %s options: %s" % (d["id"], d["status"], d["question"], "; ".join(d["options"]))),
        ("Tradeoffs", doc.get("tradeoffs", []),
         lambda t: "%s chosen: %s; rejected: %s; why: %s" % (
             t["subject"], t["chosen"], "; ".join(t["alternatives"]), t["rationale"])),
    ):
        if rows:
            lines.append(title + ":")
            lines += ["- " + fmt(r) for r in rows]
    if artifact.get("dissent"):
        lines.append("Recorded dissent (unresolved critique; do not treat as settled):")
        lines += ["- " + d for d in artifact["dissent"]]
    lines.append("=== END CAPT SDR HANDOFF ===")
    return "\n".join(lines)


def verification_criteria_from_sdr(artifact: Mapping[str, Any]) -> Tuple[str, ...]:
    doc = artifact.get("document") or {}
    return tuple("%s: %s (method: %s; threshold: %s)" % (
        ac["id"], ac["predicate"], ac["method"], ac["threshold"] or "unspecified")
        for ac in doc.get("acceptanceCriteria", []))


def dissent_lines(session: Mapping[str, Any]) -> List[str]:
    critic = {"OMNI": "META critique of OMNI"}
    return ["%s pass %d %s (%s, %s) on %s: %s [%s]%s" % (
        critic.get(d["stage"], d["stage"]), d["pass"], d["findingId"], d["kind"], d["severity"], d["target"], d["detail"],
        d["disposition"], (" - " + d["note"]) if d.get("note") else "") for d in session.get("dissent", [])]
