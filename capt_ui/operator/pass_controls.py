"""Operator-side view of a capt.passes/1 PromptProposal session.

Presentation and request shaping only. RuntimeService is authoritative for
every transition: answers, resume and the software-development toggle are
sent as the supported runtime commands and the runtime's verdict (including
rejections) is what the operator sees. Nothing here decides readiness,
eligibility or approval; ``toggle_availability`` mirrors the runtime gate so
the control can be shown disabled with the reason, but the runtime re-checks.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

PASSES_PER_PHASE = 3
_ANSWER_LINE = re.compile(r"^\s*(UQ-[0-9]+-[0-9]+)\s*[:=]\s*(.+?)\s*$")
# Statuses a proposal can be restored into after a reconnect or restart
# because the operator still has something to do.
RESUMABLE_STATUSES = ("clarification_required", "awaiting_software_toggle", "draft_generated")


@dataclass(frozen=True)
class PassQuestion:
    id: str
    pass_no: int
    question: str
    question_digest: str
    status: str


@dataclass(frozen=True)
class PassView:
    proposal_id: str
    revision: int
    status: str
    phase: str
    intent_passes: int
    forge_passes: int
    sigma_passes: int
    software_requested: bool
    software_enabled: bool
    open_questions: Tuple[PassQuestion, ...]
    answered: Tuple[Dict[str, Any], ...]
    blockers: Tuple[str, ...]
    defects: Tuple[str, ...]
    toggle_enabled: bool
    toggle_reason: str
    governed: bool = True
    artifact_status: Optional[str] = None
    extra: Dict[str, Any] = field(default_factory=dict)

    @property
    def ready(self) -> bool:
        """Only the runtime's own ready_for_approval status is ever shown as ready."""
        return self.status == "ready_for_approval"


def proposal_status(proposal: Mapping[str, Any]) -> str:
    """The authoritative compilation status.

    A command receipt carries ``status`` (which may be the receipt-level
    ``idempotent``); a stored snapshot carries ``compilationStatus``. Never
    default to ready.
    """
    stored = proposal.get("compilationStatus")
    if isinstance(stored, str) and stored:
        return stored
    status = proposal.get("status")
    if isinstance(status, str) and status and status not in ("idempotent", "applied", "accepted"):
        return status
    return "unknown"


NORMAL_MODE_REASON = ("Not available: this proposal was started in normal mode. Engineering needs a new software-development proposal.")


def toggle_availability(session: Optional[Mapping[str, Any]]) -> Tuple[bool, str]:
    if not isinstance(session, Mapping):
        return False, "No governed compiler session on this proposal."
    software = session.get("software") or {}
    if software.get("enabled"):
        return False, "Software development is already enabled."
    if not software.get("requested"):
        # Captain decision 2026-12-11: a normal proposal never pivots to
        # engineering. The runtime refuses it too (NOT_SOFTWARE_MODE).
        return False, NORMAL_MODE_REASON
    intent = session.get("intent") or {}
    done = int(intent.get("passesCompleted") or 0)
    if any(q.get("status") == "open" for q in session.get("questions") or []):
        return False, "Answer the open questions first (intent pass %d of %d)." % (done, PASSES_PER_PHASE)
    if session.get("phase") != "intent_complete" or done != PASSES_PER_PHASE:
        return False, "Available after intent pass %d of %d (now %d of %d)." % (
            PASSES_PER_PHASE, PASSES_PER_PHASE, done, PASSES_PER_PHASE)
    return True, "Intent passes complete. Enabling runs FORGE and SIGMA (3 passes each)."


def pass_view(proposal: Mapping[str, Any]) -> PassView:
    session = proposal.get("compilerSession")
    artifact = proposal.get("artifact") if isinstance(proposal.get("artifact"), Mapping) else None
    if not isinstance(session, Mapping):
        return PassView(
            proposal_id=str(proposal.get("proposalId") or ""), revision=int(proposal.get("revision") or 0),
            status=proposal_status(proposal), phase="", intent_passes=0, forge_passes=0, sigma_passes=0,
            software_requested=False, software_enabled=False, open_questions=(), answered=(),
            blockers=tuple(str(x) for x in proposal.get("blockingQuestions") or ()), defects=(),
            toggle_enabled=False, toggle_reason="No governed compiler session on this proposal.",
            governed=False, artifact_status=(artifact or {}).get("status"))
    questions = tuple(
        PassQuestion(id=str(q["id"]), pass_no=int(q.get("pass", 0)), question=str(q.get("question", "")),
                     question_digest=str(q.get("questionDigest", "")), status=str(q.get("status", "")))
        for q in session.get("questions") or [] if q.get("status") == "open")
    enabled, reason = toggle_availability(session)
    software = session.get("software") or {}
    return PassView(
        proposal_id=str(proposal.get("proposalId") or ""), revision=int(proposal.get("revision") or 0),
        status=proposal_status(proposal), phase=str(session.get("phase") or ""),
        intent_passes=int((session.get("intent") or {}).get("passesCompleted") or 0),
        forge_passes=int((session.get("forge") or {}).get("passesCompleted") or 0),
        sigma_passes=int((session.get("sigma") or {}).get("passesCompleted") or 0),
        software_requested=bool(software.get("requested")), software_enabled=bool(software.get("enabled")),
        open_questions=questions,
        answered=tuple(dict(a) for a in session.get("answers") or []),
        blockers=tuple(str(b) for b in session.get("blockers") or []),
        defects=tuple(str(d) for d in session.get("defects") or []),
        toggle_enabled=enabled, toggle_reason=reason, governed=True,
        artifact_status=(artifact or {}).get("status"))


def render_pass_view(view: PassView) -> str:
    if not view.governed:
        return "Compiler passes: not a governed (capt.passes/1) proposal."
    lines = [
        "Proposal %s r%d  status: %s%s" % (view.proposal_id, view.revision, view.status,
                                            "" if view.ready else "  (not ready for approval)"),
        "Intent passes %d/%d   FORGE %d/%d   SIGMA %d/%d   phase: %s" % (
            view.intent_passes, PASSES_PER_PHASE, view.forge_passes, PASSES_PER_PHASE,
            view.sigma_passes, PASSES_PER_PHASE, view.phase),
    ]
    if view.open_questions:
        lines.append("Questions for you (answer each by its exact ID, e.g. 'UQ-1-1: your answer'):")
        lines += ["  %s  %s" % (q.id, q.question) for q in view.open_questions]
    if view.answered:
        lines.append("Answered: " + ", ".join(str(a.get("questionId")) for a in view.answered))
    lines.append("Software development: %s - %s" % (
        "enabled" if view.software_enabled else ("available" if view.toggle_enabled else "disabled"),
        view.toggle_reason))
    if view.blockers:
        lines.append("Blockers (refuse readiness):")
        lines += ["  - " + b for b in view.blockers[:8]]
    if view.defects:
        lines.append("Defects (refused):")
        lines += ["  - " + d for d in view.defects[:8]]
    if view.artifact_status:
        lines.append("SDR artifact: %s" % view.artifact_status)
    return "\n".join(lines)


def parse_answers(text: str) -> Tuple[List[Dict[str, str]], List[str]]:
    """Parse 'UQ-<pass>-<n>: answer' lines. IDs are kept exactly as typed.

    Lines that do not match are reported back, never guessed at. The runtime
    validates IDs (case-sensitive), completeness and the question digest.
    """
    answers: List[Dict[str, str]] = []
    unparsed: List[str] = []
    for raw in (text or "").splitlines():
        if not raw.strip():
            continue
        match = _ANSWER_LINE.match(raw)
        if match is None:
            # Keep a lower-case or malformed id visible to the runtime so it is
            # rejected authoritatively rather than silently fixed here.
            loose = re.match(r"^\s*([A-Za-z]{2}-[0-9]+-[0-9]+)\s*[:=]\s*(.+?)\s*$", raw)
            if loose:
                answers.append({"questionId": loose.group(1), "answer": loose.group(2)})
            else:
                unparsed.append(raw.strip())
            continue
        answers.append({"questionId": match.group(1), "answer": match.group(2)})
    return answers, unparsed


def answer_payload(view: PassView, answers: Sequence[Mapping[str, str]]) -> Dict[str, Any]:
    by_id = {q.id: q for q in view.open_questions}
    out = []
    for item in answers:
        entry = {"questionId": str(item["questionId"]), "answer": str(item["answer"])}
        q = by_id.get(entry["questionId"])
        if q is not None:
            # Bind the answer to the exact question text the operator saw.
            entry["questionDigest"] = q.question_digest
        out.append(entry)
    return {"proposalId": view.proposal_id, "proposalRevision": view.revision, "answers": out}


def idempotency_key(surface: str, action: str, view: PassView) -> str:
    """Stable per proposal revision: a resend after a disconnect is idempotent."""
    return "%s-%s-%s-r%d" % (surface, action, view.proposal_id, view.revision)


def find_resumable_proposal(client: Any) -> Optional[Dict[str, Any]]:
    """Most recently advanced active proposal that still needs the operator.

    Reads authoritative runtime state only (list_aggregates/get_state/events).
    """
    best: Tuple[int, Optional[Dict[str, Any]]] = (-1, None)
    for item in client.list_aggregates() or []:
        stream = item.get("streamId") if isinstance(item, Mapping) else item[0]
        kind = item.get("kind") if isinstance(item, Mapping) else item[1]
        if kind != "prompt_proposal" or not str(stream).startswith("prompt_proposal-"):
            continue
        state = client.get_state(str(stream))
        if not isinstance(state, Mapping) or state.get("state") != "active":
            continue
        if not isinstance(state.get("compilerSession"), Mapping):
            continue
        if proposal_status(state) not in RESUMABLE_STATUSES:
            continue
        events = client.get_stream_events(str(stream)) or []
        seq = max((int(e.get("globalSequence") or 0) for e in events if isinstance(e, Mapping)), default=0)
        if seq > best[0]:
            best = (seq, dict(state))
    return best[1]
