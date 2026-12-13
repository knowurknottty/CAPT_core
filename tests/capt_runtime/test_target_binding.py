"""Council P0-1 (2026-12-12): exact canonical target binding.

Every proposal binds its canonical target (path + device/inode) before the
first compiler call; approval and execution revalidate it. A genuine retarget
(a different directory placed at the same path) inherits no authority, an
unavailable root is refused, and nothing falls back to another root.
Synthetic fixtures only; no provider is dispatched.
"""
from __future__ import annotations

import copy

import pytest

from capt_runtime.authority import AuthorityViolation
from capt_runtime.prompt_proposals import (
    authoritative_proposal_binding_for_execution, bind_target_identity, require_bound_target,
)
from capt_runtime.store import EventStore
from tests.capt_runtime.pass_scripts import PassScript, stage_output
from tests.capt_runtime.test_quad_final_passes import _cmd, _compile, _ok, _ref, _rejected, _relay, _sigma

DEV = "software-development"


@pytest.fixture()
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "notes.py").write_text("NOTES = []\n")
    return root


def _ready_software(tmp_path, repo):
    script = PassScript({"OMNI": stage_output("OMNI"), "FORGE": stage_output("FORGE"), "SIGMA": _sigma})
    store = EventStore(str(tmp_path / "ledger.db"))
    relay = _relay(store, script)
    p = _compile(relay, "Add a dark mode switch to the settings page of my app.", DEV, repo, "c1")
    p = _ok(relay.execute(_cmd("enable_prompt_proposal_software_development", _ref(p), "t1")))
    assert p["status"] == "ready_for_approval"
    return script, store, relay, p


def _retarget(repo):
    """Replace the directory at the same canonical path (same name, new inode)."""
    repo.rename(repo.parent / "repo-old")
    repo.mkdir()
    (repo / "notes.py").write_text("NOTES = []\n")


def test_identity_is_bound_before_first_compile_in_both_modes(tmp_path, repo):
    for mode, cid in (("normal", "n1"), (DEV, "d1")):
        script = PassScript({"OMNI": stage_output("OMNI")})
        store = EventStore(str(tmp_path / ("ledger-%s.db" % cid)))
        p = _compile(_relay(store, script), "Make my notes app remember notes.", mode, repo, cid)
        snap = store.require_state("prompt_proposal-" + p["proposalId"])
        assert snap["targetIdentity"] == bind_target_identity(str(repo))
        store.close()


def test_unavailable_and_non_canonical_roots_refused_with_zero_compiler_calls(tmp_path, repo):
    script = PassScript({"OMNI": stage_output("OMNI")})
    store = EventStore(str(tmp_path / "ledger.db"))
    relay = _relay(store, script)
    for cid, root, code in (("missing", tmp_path / "nope", "PROMPT_PROPOSAL_TARGET_ROOT_NOT_CANONICAL"),
                            ("slash", str(repo) + "/", "PROMPT_PROPOSAL_TARGET_ROOT_NOT_CANONICAL")):
        for mode in ("normal", DEV):
            _rejected(relay.execute(_cmd("compile_prompt_proposal", {
                "originalPrompt": "remember notes", "targetRoot": str(root), "promptIntelligence": "AUTO",
                "mode": mode, "provider": "local", "model": "fixture", "requestedContextBudget": 32000,
                "requestedCapabilities": []}, cid + mode)), code)
    assert script.calls() == []
    assert not [a for a in store.all_aggregates() if a[0].startswith("prompt_proposal-")]
    store.close()


def test_content_edit_is_not_a_retarget(tmp_path, repo):
    _, store, relay, p = _ready_software(tmp_path, repo)
    (repo / "notes.py").write_text("NOTES = ['edited']\n")
    (repo / "new.py").write_text("X = 1\n")
    approval = _ok(relay.execute(_cmd("request_prompt_proposal_approval", {**_ref(p), "selection": "upgrade"}, "ap")))
    out = authoritative_proposal_binding_for_execution(store, approval["requestId"], p["proposedPrompt"])
    assert out["targetIdentityDigest"]
    store.close()


def test_retarget_before_approval_is_refused_and_records_nothing(tmp_path, repo):
    _, store, relay, p = _ready_software(tmp_path, repo)
    _retarget(repo)
    before = len(store.all_aggregates())
    _rejected(relay.execute(_cmd("request_prompt_proposal_approval", {**_ref(p), "selection": "upgrade"}, "ap")),
              "PROMPT_PROPOSAL_TARGET_CHANGED_AT_APPROVAL")
    assert len(store.all_aggregates()) == before
    store.close()


def test_retarget_after_approval_fails_closed_at_execution(tmp_path, repo):
    _, store, relay, p = _ready_software(tmp_path, repo)
    approval = _ok(relay.execute(_cmd("request_prompt_proposal_approval", {**_ref(p), "selection": "upgrade"}, "ap")))
    _retarget(repo)
    with pytest.raises(AuthorityViolation, match="PROMPT_PROPOSAL_TARGET_CHANGED_AT_EXECUTION"):
        authoritative_proposal_binding_for_execution(store, approval["requestId"], p["proposedPrompt"])
    store.close()


def test_removed_root_after_approval_is_unavailable_at_execution(tmp_path, repo):
    _, store, relay, p = _ready_software(tmp_path, repo)
    approval = _ok(relay.execute(_cmd("request_prompt_proposal_approval", {**_ref(p), "selection": "upgrade"}, "ap")))
    repo.rename(repo.parent / "gone")
    with pytest.raises(AuthorityViolation, match="PROMPT_PROPOSAL_TARGET_UNAVAILABLE_AT_EXECUTION"):
        authoritative_proposal_binding_for_execution(store, approval["requestId"], p["proposedPrompt"])
    store.close()


def test_legacy_proposal_without_identity_is_refused_not_defaulted(tmp_path, repo):
    _, store, _, p = _ready_software(tmp_path, repo)
    legacy = copy.deepcopy(store.require_state("prompt_proposal-" + p["proposalId"]))
    legacy.pop("targetIdentity")
    for where in ("APPROVAL", "EXECUTION"):
        with pytest.raises(AuthorityViolation, match="PROMPT_PROPOSAL_TARGET_IDENTITY_MISSING_AT_" + where):
            require_bound_target(legacy, where)
    store.close()


def test_execution_binding_without_target_digest_fails_closed(tmp_path, repo):
    _, store, relay, p = _ready_software(tmp_path, repo)
    approval = _ok(relay.execute(_cmd("request_prompt_proposal_approval", {**_ref(p), "selection": "upgrade"}, "ap")))
    stream = "human_approval-" + approval["requestId"]
    state = store.require_state(stream)
    forged = copy.deepcopy(state)
    forged["scope"]["approvalBinding"]["targetIdentityDigest"] = "sha256:" + "0" * 64

    class _View:
        def require_state(self, sid):
            return forged if sid == stream else store.require_state(sid)
    with pytest.raises(AuthorityViolation, match="PROMPT_PROPOSAL_TARGET_BINDING_MISMATCH_AT_EXECUTION"):
        authoritative_proposal_binding_for_execution(_View(), approval["requestId"], p["proposedPrompt"])
    store.close()
