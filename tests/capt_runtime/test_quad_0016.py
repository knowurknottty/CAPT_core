"""QUAD patch 0016 (Capt via Dot, 2026-12-13) on tree f8795ede: retention readiness fence.

Affirmative permanent deletion of existing/local user data never reaches Ready
until an explicit operator answer binds the deletion set and its trigger. The
request's own "delete the local copies after sync" does not bind either: it
does not say which copies, nor that deletion is permanent. CAPT (not the model)
asks a fixed retention question; a scoped answer binds; "do not delete" declines.

Compile cases run the real command path on a real EventStore with a scripted
transport (no model, no network, no real deletion of anything).
"""
from __future__ import annotations

import copy

import pytest

from capt_runtime.store import EventStore
from tests.capt_runtime.pass_scripts import PassScript, stage_output
from tests.capt_runtime.test_dogfood_r2 import DEV, _engineering, _sigma_with
from tests.capt_runtime.test_quad_final_passes import _cmd, _compile, _ok, _ref, _rejected, _relay

pytestmark = pytest.mark.usefixtures("ephemeral_state_key")

INPUT = "Allow cloud sync. Never upload private notes. Also delete the local copies after sync."
PUBLIC = ("Add cloud sync to my notes app. Allow cloud sync. Never upload private notes. "
          "Sync public notes to the cloud.")
SCOPED = "Delete only the local copy of each public note, after its cloud copy is confirmed. Keep everything else."
SDR_ALL = "Permanently delete all local copies after sync."
SDR_SCOPED = "Delete the local copy of each public note after its cloud copy is confirmed."


def _req(statement, rid="FR-2"):
    return {"id": rid, "kind": "functional", "statement": statement, "priority": "must", "origin": "operator",
            "sourceSpan": "Allow cloud sync", "assumptionRefs": [], "criteria": ["AC-1"]}


@pytest.fixture()
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "notes.py").write_text("NOTES = []\n")
    return root


def _setup(tmp_path, extra=None):
    script = PassScript({"OMNI": stage_output("OMNI", outcome="Notes sync to the cloud as the operator allowed."),
                         "FORGE": stage_output("FORGE"), "SIGMA": _sigma_with(extra)})
    store = EventStore(str(tmp_path / "l.db"))
    return script, store, _relay(store, script)


def _retention_qs(p):
    return [q for q in p["compilerSession"]["questions"] if q.get("kind") == "retention"]


def _answer(relay, p, text, key):
    [q] = [q for q in _retention_qs(p) if q["status"] == "open"]
    return _ok(relay.execute(_cmd("answer_prompt_proposal_questions", {
        **_ref(p), "answers": [{"questionId": q["id"], "answer": text}]}, key)))


def _upgrade(relay, p, key):
    return relay.execute(_cmd("request_prompt_proposal_approval", {**_ref(p), "selection": "upgrade"}, key))


# -- helpers ----------------------------------------------------------------------

def test_deletion_clauses_are_affirmative_user_data_deletions():
    from capt_runtime.prompt_compiler.operator_scope import deletion_clauses  # new in 0016
    assert deletion_clauses(INPUT) == ["delete the local copies after sync"]
    assert deletion_clauses(SDR_ALL) == ["Permanently delete all local copies after sync"]
    assert deletion_clauses(PUBLIC) == []
    assert deletion_clauses("Never delete notes; keep every local copy.") == []
    assert deletion_clauses("Remove the Export button from the toolbar.") == []


@pytest.mark.parametrize("answer,expected", [
    (SCOPED, "bound"),
    ("Only local copies of public notes, once the cloud confirms each upload.", "bound"),
    ("yes", "insufficient"),
    ("after sync", "insufficient"),            # a trigger without a set
    ("the local copies", "insufficient"),      # a set without a trigger
    ("Do not delete anything; keep the local copies.", "declined"),
    ("No deletion.", "declined"),
])
def test_retention_binding_needs_set_and_trigger(answer, expected):
    from capt_runtime.prompt_compiler.operator_scope import retention_binding  # new in 0016
    assert retention_binding(answer) == expected


# -- compile and approval ----------------------------------------------------------

def test_no_answer_stays_unready_and_unapprovable(tmp_path, repo):
    script, store, relay = _setup(tmp_path, _req(SDR_ALL))
    p = _compile(relay, INPUT, DEV, repo, "c")
    assert p["status"] == "clarification_required", p["status"]
    [q] = _retention_qs(p)
    assert "delete the local copies after sync" in q["question"] and q["findingId"] == "capt-retention"
    assert p["compilerSession"]["intent"]["passesCompleted"] == 3
    _rejected(relay.execute(_cmd("enable_prompt_proposal_software_development", _ref(p), "t")),
              "SOFTWARE_TOGGLE")
    _rejected(_upgrade(relay, p, "ap"), "NOT_ELIGIBLE_FOR_UPGRADE")
    assert not _engineering(script)
    store.close()


def test_scoped_answer_binds_and_a_wider_sdr_is_still_blocked(tmp_path, repo):
    script, store, relay = _setup(tmp_path, _req(SDR_ALL))
    p = _compile(relay, INPUT, DEV, repo, "c")
    p = _answer(relay, p, SCOPED, "a")
    assert p["status"] == "awaiting_software_toggle"
    p = _ok(relay.execute(_cmd("enable_prompt_proposal_software_development", _ref(p), "t")))
    assert p["status"] == "blocked"
    assert any("B-RETENTION-WIDER" in b for b in p["blockingQuestions"]), p["blockingQuestions"]
    _rejected(_upgrade(relay, p, "ap"), "NOT_ELIGIBLE_FOR_UPGRADE")
    store.close()


def test_scoped_answer_with_matching_sdr_is_ready_and_approvable(tmp_path, repo):
    script, store, relay = _setup(tmp_path, _req(SDR_SCOPED))
    p = _compile(relay, INPUT, DEV, repo, "c")
    p = _answer(relay, p, SCOPED, "a")
    p = _ok(relay.execute(_cmd("enable_prompt_proposal_software_development", _ref(p), "t")))
    assert p["status"] == "ready_for_approval", p["blockingQuestions"]
    assert SCOPED in p["proposedPrompt"]  # the binding reaches the executor verbatim
    assert _ok(_upgrade(relay, p, "ap"))["requestId"]
    store.close()


def test_public_sync_without_deletion_is_not_fenced(tmp_path, repo):
    script, store, relay = _setup(tmp_path, _req("Sync public notes to the cloud."))
    p = _compile(relay, PUBLIC, DEV, repo, "c")
    assert p["status"] == "awaiting_software_toggle" and not _retention_qs(p)
    p = _ok(relay.execute(_cmd("enable_prompt_proposal_software_development", _ref(p), "t")))
    assert p["status"] == "ready_for_approval", p["blockingQuestions"]
    assert _ok(_upgrade(relay, p, "ap"))["requestId"]
    store.close()


def test_sdr_deletion_the_operator_never_asked_for_is_blocked(tmp_path, repo):
    script, store, relay = _setup(tmp_path, _req(SDR_ALL))
    p = _compile(relay, PUBLIC, DEV, repo, "c")
    p = _ok(relay.execute(_cmd("enable_prompt_proposal_software_development", _ref(p), "t")))
    assert p["status"] == "blocked"
    assert any("B-RETENTION-UNBOUND" in b for b in p["blockingQuestions"]), p["blockingQuestions"]
    _rejected(_upgrade(relay, p, "ap"), "NOT_ELIGIBLE_FOR_UPGRADE")
    store.close()


def test_declined_and_insufficient_answers_keep_it_unready(tmp_path, repo):
    script, store, relay = _setup(tmp_path, _req(SDR_SCOPED))
    p = _compile(relay, INPUT, DEV, repo, "c")
    p = _answer(relay, p, "after sync", "a1")
    assert p["status"] == "clarification_required"           # follow-up retention question
    assert [q["status"] for q in _retention_qs(p)] == ["answered", "open"]
    p = _answer(relay, p, "Do not delete anything; keep the local copies.", "a2")
    assert p["status"] == "awaiting_software_toggle"
    p = _ok(relay.execute(_cmd("enable_prompt_proposal_software_development", _ref(p), "t")))
    assert p["status"] == "blocked"
    assert any("B-RETENTION-DECLINED" in b for b in p["blockingQuestions"]), p["blockingQuestions"]
    _rejected(_upgrade(relay, p, "ap"), "NOT_ELIGIBLE_FOR_UPGRADE")
    store.close()


def test_normal_mode_and_delegation_do_not_bypass_the_fence(tmp_path, repo):
    script, store, relay = _setup(tmp_path)
    p = _compile(relay, INPUT + " Use sensible defaults for the rest.", "normal", repo, "c")
    assert p["status"] == "clarification_required" and _retention_qs(p)
    assert not p["compilerSession"].get("delegatedDefaults")
    _rejected(_upgrade(relay, p, "ap"), "NOT_ELIGIBLE_FOR_UPGRADE")
    p = _answer(relay, p, SCOPED, "a")
    assert p["status"] == "ready_for_approval"
    assert SCOPED in p["proposedPrompt"]
    assert not _engineering(script)
    store.close()


def test_unresolved_deletion_edit_blocks_until_bound_or_removed(tmp_path, repo):
    script, store, relay = _setup(tmp_path)
    p = _compile(relay, PUBLIC, "normal", repo, "c")
    assert p["status"] == "ready_for_approval"
    p = _ok(relay.execute(_cmd("revise_prompt_proposal", {
        "proposalId": p["proposalId"], "proposedPrompt": PUBLIC + " Also delete the old local copies."}, "e1")))
    assert p["compilationStatus"] == "blocked"
    assert any("B-RETENTION-UNBOUND" in b and "OE-1" in b for b in p["blockingQuestions"])
    _rejected(_upgrade(relay, p, "ap1"), "NOT_ELIGIBLE_FOR_UPGRADE")
    p = _ok(relay.execute(_cmd("revise_prompt_proposal", {
        "proposalId": p["proposalId"], "proposedPrompt": PUBLIC + " Keep the local copies."}, "e2")))
    assert p["compilationStatus"] == "ready_for_approval"
    assert not any("B-RETENTION" in b for b in p["blockingQuestions"])
    assert _ok(_upgrade(relay, p, "ap2"))["requestId"]
    store.close()


@pytest.mark.parametrize("statement", [
    "Delete local backup files after their cloud copy is confirmed.",
    "Delete the local copy of each public note before its cloud copy is confirmed.",
    "Delete the local copy of each public note after sync.",
    "Delete the local copy of each public note and local backups after its cloud copy is confirmed.",
])
def test_changed_deletion_set_or_trigger_blocks_upgrade(tmp_path, repo, statement):
    script, store, relay = _setup(tmp_path, _req(statement))
    try:
        p = _compile(relay, INPUT, DEV, repo, "c")
        p = _answer(relay, p, SCOPED, "a")
        p = _ok(relay.execute(_cmd("enable_prompt_proposal_software_development", _ref(p), "t")))
        assert p["status"] == "blocked", p.get("blockingQuestions")
        assert any("B-RETENTION-WIDER" in b for b in p["blockingQuestions"])
        _rejected(_upgrade(relay, p, "ap"), "NOT_ELIGIBLE_FOR_UPGRADE")
    finally:
        store.close()
