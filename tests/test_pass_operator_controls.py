"""Operator controls for capt.passes/1 against a REAL runtime daemon process.

The Operator client, the TUI and the daemon are real (Unix socket + token,
RuntimeCommandService, EventStore, restart on the same ledger). Only the
compiler provider is a scripted loopback stand-in (no model, no network).
"""
from __future__ import annotations

import asyncio
import copy
import uuid
from types import SimpleNamespace

import pytest

from capt_ui.operator.pass_controls import (
    NORMAL_MODE_REASON, answer_payload, find_resumable_proposal, idempotency_key, parse_answers, pass_view, proposal_status,
    toggle_availability,
)
from capt_ui.operator.runtime import Operator
from tests.capt_runtime.pass_daemon import MODEL, PROVIDER, PassDaemon
from tests.capt_runtime.pass_scripts import PassScript, finding, stage_output
from tests.capt_runtime.sdr_fixture import sdr_for_payload

# In-process EventStores must never reach the operator's macOS Keychain.
pytestmark = pytest.mark.usefixtures("ephemeral_state_key")

DEV = "software-development"
QUESTION = "Should saved notes stay only on this computer, or also sync to your other devices?"


def _sigma(payload):
    return stage_output("SIGMA", sdr=sdr_for_payload(payload, feature="notes that survive a restart"))


def _template_sigma(payload):
    doc = sdr_for_payload({"originalPrompt": payload["originalPrompt"], "stageContext": {}})
    doc["requirements"][0]["statement"] = "TBD"
    return stage_output("SIGMA", sdr=doc)


class _Router:
    """Picks a PassScript by a marker in the operator prompt."""

    def __init__(self):
        self.scripts = {
            "remember": PassScript(
                {"OMNI": stage_output("OMNI", criteria=("A note typed before closing is shown after reopening.",)),
                 "FORGE": stage_output("FORGE"), "SIGMA": _sigma},
                critiques={("META", 1): [finding(kind="unknown", severity="material", target="scope",
                                                 detail="storage location", needs_operator=True,
                                                 question=QUESTION)]}),
            # Normal-mode request with no questions: intent completes, no engineering.
            "guide": PassScript(
                {"OMNI": stage_output("OMNI", criteria=("Every staff member can find the opening checklist.",)),
                 "FORGE": stage_output("FORGE"), "SIGMA": _sigma}),
            "template": PassScript(
                {"OMNI": stage_output("OMNI", criteria=("deployment report lists every environment",)),
                 "FORGE": stage_output("FORGE"), "SIGMA": _template_sigma}),
        }

    def __call__(self, payload):
        for marker, script in self.scripts.items():
            if marker in payload["originalPrompt"]:
                return script(payload)
        raise AssertionError("no script for " + payload["originalPrompt"])


@pytest.fixture()
def daemon(tmp_path):
    d = PassDaemon(tmp_path, _Router())
    d.start()
    yield d
    d.close()


def _operator(d):
    op = Operator(str(d.sock), str(d.token))
    op.connect()
    return op


def _compile(op, d, prompt, mode=DEV):
    r = op.compile_prompt_proposal({
        "originalPrompt": prompt, "targetRoot": str(d.target), "promptIntelligence": "AUTO", "mode": mode,
        "provider": PROVIDER, "model": MODEL, "requestedContextBudget": 32000, "requestedCapabilities": []},
        "test-compile-" + uuid.uuid4().hex)
    assert r["status"] == "accepted", r
    return op.client.get_state("prompt_proposal-" + r["result"]["proposalId"])


def _ref(view):
    return {"proposalId": view.proposal_id, "proposalRevision": view.revision}


# -- the shared operator client against the real daemon ------------------------

def test_client_wrong_id_stale_revision_early_toggle_and_reconnect_restore(daemon):
    op = _operator(daemon)
    state = _compile(op, daemon, "make my app remember stuff after i close it")
    view = pass_view(state)
    assert view.status == "clarification_required" and not view.ready
    assert [(q.id, q.question) for q in view.open_questions] == [("UQ-1-1", QUESTION)]
    assert toggle_availability(state["compilerSession"]) == (
        False, "Answer the open questions first (intent pass 0 of 3).")

    # Early toggle: the runtime refuses, nothing is dispatched.
    calls = list(daemon.compiler_calls())
    r = op.enable_prompt_proposal_software_development(_ref(view), idempotency_key("t", "sw", view))
    assert r["status"] == "rejected" and "SOFTWARE_TOGGLE_BEFORE_INTENT_PASS_3" in r["detail"]
    assert daemon.compiler_calls() == calls

    # Wrong (case-changed) ID: parsed as typed, rejected by the runtime.
    answers, unparsed = parse_answers("uq-1-1: only this computer")
    assert unparsed == [] and answers[0]["questionId"] == "uq-1-1"
    r = op.answer_prompt_proposal_questions(answer_payload(view, answers), idempotency_key("t", "a-bad", view))
    assert r["status"] == "rejected" and "ANSWER_UNKNOWN_QUESTION" in r["detail"]

    # Reconnect + restart: the pending question is restored from the runtime.
    op.disconnect()
    daemon.stop()
    daemon.start()
    op = _operator(daemon)
    restored = find_resumable_proposal(op.client)
    assert restored is not None and restored["proposalId"] == view.proposal_id
    rview = pass_view(restored)
    assert [q.id for q in rview.open_questions] == ["UQ-1-1"] and rview.revision == view.revision

    answers, _ = parse_answers("UQ-1-1: Only this computer.")
    key = idempotency_key("t", "answers", rview)
    r = op.answer_prompt_proposal_questions(answer_payload(rview, answers), key)
    assert r["status"] == "accepted", r
    after = pass_view(op.client.get_state("prompt_proposal-" + view.proposal_id))
    assert after.status == "awaiting_software_toggle" and after.intent_passes == 3
    assert after.toggle_enabled and not after.ready
    # A resend with the same key after a lost reply is idempotent (no second dispatch).
    calls = list(daemon.compiler_calls())
    again = op.answer_prompt_proposal_questions(answer_payload(rview, answers), key)
    assert again["status"] in ("idempotent", "accepted") and daemon.compiler_calls() == calls
    # Stale revision: answering against the pre-answer revision is refused.
    r = op.answer_prompt_proposal_questions(answer_payload(rview, answers), idempotency_key("t", "stale", rview))
    assert r["status"] == "rejected" and "REVISION_MISMATCH" in r["detail"]
    r = op.enable_prompt_proposal_software_development(_ref(rview), idempotency_key("t", "sw-stale", rview))
    assert r["status"] == "rejected" and "REVISION_MISMATCH" in r["detail"]

    r = op.enable_prompt_proposal_software_development(_ref(after), idempotency_key("t", "sw", after))
    assert r["status"] == "accepted", r
    final = pass_view(op.client.get_state("prompt_proposal-" + view.proposal_id))
    assert final.status == "ready_for_approval" and final.ready
    assert (final.forge_passes, final.sigma_passes) == (3, 3) and final.artifact_status == "valid"
    assert find_resumable_proposal(op.client) is None  # nothing left for the operator
    op.disconnect()


def test_client_refusal_is_never_shown_ready(daemon):
    op = _operator(daemon)
    state = _compile(op, daemon, "Implement the app and write a deployment template report")
    view = pass_view(state)
    assert view.status == "awaiting_software_toggle" and view.toggle_enabled
    r = op.enable_prompt_proposal_software_development(_ref(view), idempotency_key("t", "sw", view))
    assert r["status"] == "accepted"
    stored = op.client.get_state("prompt_proposal-" + view.proposal_id)
    final = pass_view(stored)
    assert final.status == "refused" and not final.ready and final.artifact_status == "invalid"
    # The stored snapshot has no receipt-level "status"; it must not default to ready.
    assert "status" not in stored and proposal_status(stored) == "refused"
    assert proposal_status({k: v for k, v in stored.items() if k != "compilationStatus"}) == "unknown"
    r = op.request_prompt_proposal_approval({**_ref(final), "selection": "upgrade"}, "t-approve")
    assert r["status"] == "rejected" and "NOT_ELIGIBLE_FOR_UPGRADE" in r["detail"]
    op.disconnect()


# -- the TUI against the real daemon -------------------------------------------

class _Providers:
    def list(self):
        return [SimpleNamespace(id=PROVIDER, name="Scripted", health=SimpleNamespace(value="green"))]

    def test(self, provider_id):
        return SimpleNamespace(models=[MODEL])

    @staticmethod
    def label(provider):
        return "LOCAL"


def _tui(monkeypatch, tmp_path, op):
    import capt_ui.surfaces.tui.app as tui
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir(exist_ok=True)
    monkeypatch.setattr(tui, "ProviderManager", _Providers)
    app = tui.CaptTUI(operator=op)
    return app


def _text(app, wid):
    # Textual 8: Static.content holds what update() last set.
    widget = app.query_one(wid)
    return str(getattr(widget, "content", None) or widget.render())


def test_tui_questions_answers_toggle_and_restore_after_restart(daemon, monkeypatch, tmp_path):
    op = _operator(daemon)
    app = _tui(monkeypatch, tmp_path, op)

    async def first_session():
        async with app.run_test(size=(160, 80)) as pilot:
            app._selected_provider, app._selected_model = PROVIDER, MODEL
            app.query_one("#target-root").value = str(daemon.target)
            app.query_one("#software-mode").value = True
            app.query_one("#prompt").text = "make my app remember stuff after i close it"
            await pilot.pause()  # let input-change events (which invalidate proposals) drain first
            app.action_enhance()
            await pilot.pause()
            assert app._prompt_proposal.get("compilationStatus") == "clarification_required", (_text(app, "#output"), sorted(app._prompt_proposal))
            panel = _text(app, "#pass-status")
            assert "UQ-1-1  " + QUESTION in panel and "not ready for approval" in panel
            assert "Intent passes 0/3" in panel
            # Visibly disabled before pass 3; answering is the only open action.
            assert app.query_one("#software-toggle").disabled is True
            assert app.query_one("#answer").disabled is False
            assert str(app.query_one("#proposal-selection").value) == "original"
            # Wrong ID through the real button path: rejected by the runtime and shown.
            app.query_one("#answers").text = "uq-1-1: Only this computer."
            await pilot.click("#answer")
            await pilot.pause()
            assert "answer REJECTED by runtime: PROMPT_PROPOSAL_ANSWER_UNKNOWN_QUESTION" in _text(app, "#output")
            assert app.query_one("#software-toggle").disabled is True
            # Early toggle cannot even be pressed; the runtime would refuse it anyway.
            app.action_enable_software()
            await pilot.pause()
            assert "SOFTWARE_TOGGLE_BEFORE_INTENT_PASS_3" in _text(app, "#output")

    asyncio.run(first_session())
    pid = app._prompt_proposal["proposalId"]
    op.disconnect()

    # Restart the daemon; a brand-new TUI restores the pending question from the runtime.
    daemon.stop()
    daemon.start()
    op2 = _operator(daemon)
    app2 = _tui(monkeypatch, tmp_path, op2)

    async def second_session():
        async with app2.run_test(size=(160, 80)) as pilot:
            await pilot.pause()
            assert find_resumable_proposal(op2.client)["proposalId"] == pid
            assert app2._prompt_proposal.get("proposalId") == pid, _text(app2, "#output")
            assert "Restored pending PromptProposal" in _text(app2, "#output")
            assert "UQ-1-1  " + QUESTION in _text(app2, "#pass-status")
            app2.query_one("#answers").text = "UQ-1-1: Only this computer. Nothing should sync."
            await pilot.click("#answer")
            await pilot.pause()
            assert app2._prompt_proposal["compilationStatus"] == "awaiting_software_toggle"
            assert "Intent passes 3/3" in _text(app2, "#pass-status")
            assert app2.query_one("#software-toggle").disabled is False
            assert app2.query_one("#answer").disabled is True
            assert app2.query_one("#answers").text == ""
            await pilot.click("#software-toggle")
            await pilot.pause()
            assert app2._prompt_proposal["compilationStatus"] == "ready_for_approval"
            panel = _text(app2, "#pass-status")
            assert "FORGE 3/3   SIGMA 3/3" in panel and "SDR artifact: valid" in panel
            assert app2.query_one("#software-toggle").disabled is True
            assert str(app2.query_one("#proposal-selection").value) == "upgrade"

    asyncio.run(second_session())
    op2.disconnect()


def test_tui_stale_revision_is_refused_and_reloaded(daemon, monkeypatch, tmp_path):
    op = _operator(daemon)
    app = _tui(monkeypatch, tmp_path, op)
    other = _operator(daemon)

    async def run():
        async with app.run_test(size=(160, 80)) as pilot:
            app._selected_provider, app._selected_model = PROVIDER, MODEL
            app.query_one("#target-root").value = str(daemon.target)
            app.query_one("#software-mode").value = True
            app.query_one("#prompt").text = "make my app remember stuff after i close it"
            await pilot.pause()  # let input-change events (which invalidate proposals) drain first
            app.action_enhance()
            await pilot.pause()
            stale = copy.deepcopy(app._prompt_proposal)
            # Another operator surface answers first and advances the revision.
            view = pass_view(stale)
            r = other.answer_prompt_proposal_questions(
                answer_payload(view, [{"questionId": "UQ-1-1", "answer": "Only this computer."}]), "other-answer")
            assert r["status"] == "accepted"
            # This TUI still shows the old revision; its answer is refused, then it reloads.
            app.query_one("#answers").text = "UQ-1-1: Sync everywhere."
            await pilot.click("#answer")
            await pilot.pause()
            out = _text(app, "#output")
            assert "answer REJECTED by runtime" in out and "REVISION_MISMATCH" in out
            assert app._prompt_proposal["revision"] > stale["revision"]
            assert app._prompt_proposal["compilationStatus"] == "awaiting_software_toggle"
            answers = app._prompt_proposal["compilerSession"]["answers"]
            assert [a["answer"] for a in answers] == ["Only this computer."]

    asyncio.run(run())
    op.disconnect()
    other.disconnect()


# -- Captain decision 2026-12-11: normal proposals never pivot to engineering ---

NORMAL_PROMPT = "write a short guide for my staff on opening the shop"


def _engineering_calls(daemon):
    return [c for c in daemon.compiler_calls() if c[0] in ("FORGE", "SIGMA")]


def test_client_normal_proposal_toggle_refused_with_zero_engineering_calls(daemon):
    op = _operator(daemon)
    state = _compile(op, daemon, NORMAL_PROMPT, mode="normal")
    view = pass_view(state)
    # Intent passes ran to completion; a normal request is ready without engineering.
    assert view.intent_passes == 3 and view.phase == "intent_complete" and not view.software_requested
    assert view.status == "ready_for_approval"
    assert toggle_availability(state["compilerSession"]) == (False, NORMAL_MODE_REASON)
    calls = list(daemon.compiler_calls())
    assert _engineering_calls(daemon) == []
    r = op.enable_prompt_proposal_software_development(_ref(view), idempotency_key("t", "sw", view))
    assert r["status"] == "rejected" and "SOFTWARE_TOGGLE_NOT_SOFTWARE_MODE" in r["detail"], r
    after = op.client.get_state("prompt_proposal-" + view.proposal_id)
    assert daemon.compiler_calls() == calls and _engineering_calls(daemon) == []
    assert after["revision"] == state["revision"] and after == state  # nothing recorded, frozen state kept
    # A normal proposal still halted on a question is refused for the mode, not the pass count.
    q = _compile(op, daemon, "make my app remember stuff after i close it", mode="normal")
    qv = pass_view(q)
    assert qv.status == "clarification_required"
    r = op.enable_prompt_proposal_software_development(_ref(qv), idempotency_key("t", "sw", qv))
    assert r["status"] == "rejected" and "SOFTWARE_TOGGLE_NOT_SOFTWARE_MODE" in r["detail"]
    assert _engineering_calls(daemon) == []
    op.disconnect()


def test_tui_normal_proposal_offers_no_engineering_transition(daemon, monkeypatch, tmp_path):
    op = _operator(daemon)
    app = _tui(monkeypatch, tmp_path, op)

    async def run():
        async with app.run_test(size=(160, 80)) as pilot:
            app._selected_provider, app._selected_model = PROVIDER, MODEL
            app.query_one("#target-root").value = str(daemon.target)
            app.query_one("#software-mode").value = False
            app.query_one("#prompt").text = NORMAL_PROMPT
            await pilot.pause()
            app.action_enhance()
            await pilot.pause()
            assert app._prompt_proposal["mode"] == "normal"
            assert app._prompt_proposal["compilationStatus"] == "ready_for_approval"
            toggle = app.query_one("#software-toggle")
            assert toggle.display is False and toggle.disabled is True
            assert NORMAL_MODE_REASON in _text(app, "#pass-status")
            revision = app._prompt_proposal["revision"]
            calls = list(daemon.compiler_calls())
            app.action_enable_software()  # e.g. a key binding: suppressed, nothing is sent
            await pilot.pause()
            assert NORMAL_MODE_REASON in _text(app, "#output")
            assert daemon.compiler_calls() == calls and _engineering_calls(daemon) == []
            state = op.client.get_state("prompt_proposal-" + app._prompt_proposal["proposalId"])
            assert state["revision"] == revision and not state["compilerSession"]["software"]["enabled"]

    asyncio.run(run())
    op.disconnect()
