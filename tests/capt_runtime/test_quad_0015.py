"""QUAD patch 0015 (Capt via Dot, 2026-12-12) on tree 4fed4b66: two operator-scope fixes.

1. A clause-anchored "choose/pick/select <topic> yourself" is a topical delegation:
   "Choose example rows yourself" covers "Which example rows should I include?"
   and nothing unrelated. Negated, consequential and conflicting choices still ask.
2. A proposed positive capability is checked against the operator's prohibitions
   before their permissions: "Allow cloud sync. Never upload private notes." plus a
   requirement "Upload private notes to the cloud." contradicts and is never Ready.
   Clearly allowed cases stay allowed; capabilities never mentioned stay unsupported.

Helper-level cases were red on 4fed4b66 (see the receipt); the compile cases run the
real command path with a scripted transport (no model, no network).
"""
from __future__ import annotations

import copy

import pytest

from capt_runtime.prompt_compiler.operator_scope import OperatorScope, delegated_by, operator_delegations
from capt_runtime.store import EventStore
from tests.capt_runtime.pass_scripts import PassScript, finding, stage_output
from tests.capt_runtime.test_dogfood_r2 import CLOUD, DEV, ROUGH, _engineering, _sigma_with
from tests.capt_runtime.test_quad_final_passes import _cmd, _compile, _ok, _ref, _rejected, _relay

pytestmark = pytest.mark.usefixtures("ephemeral_state_key")

ROWS = "Choose example rows yourself"
ROWS_Q = "Which example rows should I include?"
MIXED = "Allow cloud sync. Never upload private notes."
UPLOAD_PRIVATE = "Upload private notes to the cloud."


@pytest.fixture()
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "notes.py").write_text("NOTES = []\n")
    return root


# -- fix 1: helper ----------------------------------------------------------------

def test_choose_topic_yourself_is_topical_delegation():
    [d] = operator_delegations(ROWS)
    assert d.span == ROWS and d.topic == frozenset({"example", "row"})
    assert delegated_by({"kind": "unknown", "question": ROWS_Q}, [d]) is d
    for verb in ("Pick", "Select", "please choose"):
        [d2] = operator_delegations("%s the example rows yourself." % verb)
        assert delegated_by({"kind": "unknown", "question": ROWS_Q}, [d2]) is d2


@pytest.mark.parametrize("text,question,kind", [
    (ROWS, "What should the app be called?", "unknown"),                       # unrelated topic
    (ROWS, "Should example rows include private customer records?", "unknown"),  # consequential
    (ROWS, "Should example rows be deleted after the demo?", "unknown"),         # consequential
    (ROWS, "You asked for real rows and for fake rows; which example rows?", "conflict"),
])
def test_choose_topic_yourself_never_covers_other_or_consequential(text, question, kind):
    assert delegated_by({"kind": kind, "question": question}, operator_delegations(text)) is None


@pytest.mark.parametrize("text", [
    "Don't choose example rows yourself", "Never pick the example rows yourself",
    "I will choose example rows myself", "Choose example rows", "Ask me before you choose example rows yourself",
])
def test_choose_topic_yourself_negated_or_unanchored_is_not_delegation(text):
    assert operator_delegations(text) == []


# -- fix 2: helper ----------------------------------------------------------------

def test_prohibition_checked_before_permission():
    scope = OperatorScope.from_corpus(MIXED)
    assert scope.check(UPLOAD_PRIVATE) == [("cloud_sync", "contradicts")]
    assert scope.check("Sync private notes across my devices.") == [("cloud_sync", "contradicts")]
    # Clearly allowed: the permitted capability on something the prohibition does not name.
    assert scope.check("Sync note titles to the cloud.") == []
    assert scope.check("Sync settings across my devices.") == []
    # Missing: a capability the operator never mentioned stays unsupported.
    assert scope.check("Users sign in before editing.") == [("user_accounts", "unsupported")]
    # Unchanged: blanket prohibition, plain permission, nothing said.
    assert OperatorScope.from_corpus("never sync it anywhere").check("Sync note titles.") == [
        ("cloud_sync", "contradicts")]
    assert OperatorScope.from_corpus("sync it to my phone").check("Sync notes to the phone.") == []
    assert OperatorScope.from_corpus(ROUGH).check(UPLOAD_PRIVATE) == [("cloud_sync", "unsupported")]


# -- compile regressions ----------------------------------------------------------

def _delegation_compile(tmp_path, repo, prompt, question, kind="unknown"):
    script = PassScript(
        {"OMNI": stage_output("OMNI")},
        critiques={("META", 1): [finding(kind=kind, severity="material", target="constraints",
                                         detail="unstated choice", needs_operator=True, question=question)]},
        repairs={("OMNI", 1): lambda prev, payload: (
            {**copy.deepcopy(prev), "constraints": [*prev["constraints"], "Use three short example rows."]},
            [{"findingId": "F-1", "action": "repaired", "note": "chose a default"}])})
    store = EventStore(str(tmp_path / "l.db"))
    p = _compile(_relay(store, script), prompt, "normal", repo, "c")
    store.close()
    assert not _engineering(script)
    return p


def test_compile_choose_yourself_records_default_not_question(tmp_path, repo):
    p = _delegation_compile(tmp_path, repo, ROUGH + ". " + ROWS + ".", ROWS_Q)
    assert p["status"] == "ready_for_approval"
    [d] = p["compilerSession"]["delegatedDefaults"]
    assert d["question"] == ROWS_Q and d["delegationSpan"] == ROWS and d["scope"] == "topic"
    assert p["compilerSession"]["questions"] == []


@pytest.mark.parametrize("prompt,question,kind", [
    (ROUGH + ". " + ROWS + ".", "What should the app be called?", "unknown"),
    (ROUGH + ". Don't choose example rows yourself.", ROWS_Q, "unknown"),
    (ROUGH + ". " + ROWS + ".", "Should example rows include private customer records?", "unknown"),
    (ROUGH + ". " + ROWS + ".", "You asked for real rows and for fake rows; which example rows?", "conflict"),
])
def test_compile_choose_yourself_still_asks(tmp_path, repo, prompt, question, kind):
    p = _delegation_compile(tmp_path, repo, prompt, question, kind)
    assert p["status"] == "clarification_required"
    assert [q["question"] for q in p["compilerSession"]["questions"]] == [question]
    assert not p["compilerSession"].get("delegatedDefaults")


@pytest.mark.parametrize("case,prompt,statement,expected", [
    ("prohibited-wins", ROUGH + ". " + MIXED, UPLOAD_PRIVATE, "refused"),
    ("allowed-stays-allowed", ROUGH + ". " + MIXED, "Sync note titles to the cloud.", "ready_for_approval"),
    ("missing-stays-unsupported", ROUGH, UPLOAD_PRIVATE, "blocked"),
])
def test_compile_prohibition_before_permission(tmp_path, repo, case, prompt, statement, expected):
    script = PassScript({"OMNI": stage_output("OMNI"), "FORGE": stage_output("FORGE"),
                         "SIGMA": _sigma_with({**CLOUD, "statement": statement})})
    store = EventStore(str(tmp_path / "l.db"))
    relay = _relay(store, script)
    p = _compile(relay, prompt, DEV, repo, "c")
    p = _ok(relay.execute(_cmd("enable_prompt_proposal_software_development", _ref(p), "t")))
    art = p.get("artifact") or {}
    assert p["status"] == expected, (case, art.get("blockers"), art.get("defects"))
    if expected == "refused":
        assert any("E-SDR-SCOPE-CONTRADICTS-OPERATOR" in d and "cloud_sync" in d for d in art["defects"])
    if expected != "ready_for_approval":
        _rejected(relay.execute(_cmd("request_prompt_proposal_approval", {**_ref(p), "selection": "upgrade"},
                                     "ap")), "NOT_ELIGIBLE_FOR_UPGRADE")
    store.close()
