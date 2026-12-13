"""Pure presentation helpers for capt.passes/1 operator controls (no runtime)."""
from capt_ui.operator.pass_controls import parse_answers, pass_view, proposal_status, render_pass_view


def _proposal(**session_over):
    session = {"phase": "intent", "intent": {"passesCompleted": 1}, "forge": {"passesCompleted": 0},
               "sigma": {"passesCompleted": 0}, "software": {"requested": True, "enabled": False},
               "questions": [{"id": "UQ-2-1", "pass": 2, "question": "Which page?", "questionDigest": "sha256:x",
                              "status": "open"}],
               "answers": [], "blockers": [], "defects": []}
    session.update(session_over)
    return {"proposalId": "pp-1", "revision": 4, "compilationStatus": "clarification_required",
            "compilerSession": session}


def test_status_never_defaults_to_ready():
    assert proposal_status({"status": "idempotent"}) == "unknown"
    assert proposal_status({}) == "unknown"
    assert proposal_status({"status": "ready_for_approval", "compilationStatus": "refused"}) == "refused"


def test_toggle_reason_before_pass_three_and_with_questions():
    view = pass_view(_proposal())
    assert not view.toggle_enabled and "Answer the open questions first" in view.toggle_reason
    view = pass_view(_proposal(questions=[]))
    assert not view.toggle_enabled and view.toggle_reason == "Available after intent pass 3 of 3 (now 1 of 3)."
    view = pass_view(_proposal(questions=[], phase="intent_complete", intent={"passesCompleted": 3}))
    assert view.toggle_enabled
    view = pass_view(_proposal(questions=[], phase="complete", intent={"passesCompleted": 3},
                               software={"requested": True, "enabled": True}))
    assert not view.toggle_enabled and "already enabled" in view.toggle_reason


def test_render_shows_exact_question_ids_and_not_ready():
    text = render_pass_view(pass_view(_proposal()))
    assert "UQ-2-1  Which page?" in text and "(not ready for approval)" in text
    assert "Software development: disabled" in text


def test_parse_answers_keeps_ids_exactly_and_reports_garbage():
    answers, bad = parse_answers("UQ-1-1: yes\nuq-1-2 = no\n\nfree text line")
    assert answers == [{"questionId": "UQ-1-1", "answer": "yes"}, {"questionId": "uq-1-2", "answer": "no"}]
    assert bad == ["free text line"]
