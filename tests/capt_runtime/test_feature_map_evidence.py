"""Feature map + capt.evidence/1 ontology, and the early canonical-root refusal.

Owned synthetic samples only (a three-file notes app written into tmp_path).
The compiler is a ``PassScript`` (no model, no network): these tests prove the
projection, the ontology's admission rules and the authority boundary. They are
NOT evidence of model output quality.
"""
from __future__ import annotations

import copy
import json
import os
import subprocess
import uuid
from pathlib import Path

import pytest

from capt_runtime.prompt_compiler import evidence_ontology as onto
from capt_runtime.prompt_compiler import feature_map_doc as doc
from capt_runtime.prompt_compiler.feature_map import build_proposal_feature_map, render_feature_map_markdown
from capt_runtime.prompt_compiler.repository_intelligence import take_repository_snapshot
from capt_runtime.prompt_proposals import proposal_feature_map
from capt_runtime.store import EventStore
from tests.capt_runtime.pass_scripts import PassScript, finding, stage_output
from tests.capt_runtime.sdr_fixture import sdr_for_payload
from tests.capt_runtime.test_quad_final_passes import DEV, _cmd, _ok, _ref, _rejected, _relay

# In-process EventStores must never reach the operator's macOS Keychain.
pytestmark = pytest.mark.usefixtures("ephemeral_state_key")

REPO = Path(__file__).resolve().parents[2]
HUMAN_MAP = REPO / "docs" / "feature-map" / "capt-governed-compiler.featuremap.json"
PROMPT = "make my app remember notes after i close it"
CRITERION = "A note typed before closing is shown after reopening."


@pytest.fixture()
def repo(tmp_path):
    root = (tmp_path / "repo")
    (root / "tests").mkdir(parents=True)
    (root / "notes.py").write_text("NOTES = []\n")
    (root / "storage.py").write_text("def save(notes):\n    return notes\n")
    (root / "tests" / "test_notes.py").write_text("def test_restore():\n    assert True\n")
    return root.resolve()


def _sigma(payload):
    sdr = sdr_for_payload(payload, feature="notes that survive a restart")
    sec = {s["key"]: s for s in sdr["sections"]}
    sec["stakeholders"]["items"] = ["Shop owner using the notes app on one computer."]
    sec["architecture"]["items"] = ["Persist notes through storage.py behind notes.py.", "Surface: the notes window"]
    sec["operations"]["items"] = ["Trigger: the user closes the app with unsaved notes.",
                                  "Precondition: the notes file is writable.",
                                  "Failure: the disk is full; Recovery: keep the note in memory and show an error."]
    sec["verification"]["items"] = [*sec["verification"]["items"], "Run: `python -m pytest tests/test_notes.py`"]
    sdr["acceptanceCriteria"][0]["method"] = "automated test `python -m pytest tests/test_notes.py::test_restore`"
    return stage_output("SIGMA", sdr=sdr)


def _script():
    return PassScript(
        {"OMNI": stage_output("OMNI", criteria=(CRITERION,)), "FORGE": stage_output("FORGE"), "SIGMA": _sigma},
        critiques={("META", 1): [finding(kind="unknown", severity="material", target="scope", detail="where",
                                         needs_operator=True, question="Should notes stay on this computer only?")],
                   ("META", 2): [finding(kind="conflict", severity="material", target="constraints",
                                         detail="offline only versus sync")]})


def _compile_payload(root, mode=DEV, prompt=PROMPT):
    return {"originalPrompt": prompt, "targetRoot": str(root), "promptIntelligence": "AUTO", "mode": mode,
            "provider": "local", "model": "fixture", "requestedContextBudget": 32000, "requestedCapabilities": []}


def _software_ready(tmp_path, repo):
    script = _script()
    store = EventStore(str(tmp_path / "ledger.db"))
    relay = _relay(store, script)
    p = _ok(relay.execute(_cmd("compile_prompt_proposal", _compile_payload(repo), "c1")))
    p = _ok(relay.execute(_cmd("answer_prompt_proposal_questions", {
        **_ref(p), "answers": [{"questionId": "UQ-1-1", "answer": "Only this computer."}]}, "a1")))
    p = _ok(relay.execute(_cmd("enable_prompt_proposal_software_development", _ref(p), "t1")))
    assert p["status"] == "ready_for_approval", p
    return store, script, store.require_state("prompt_proposal-" + p["proposalId"])


def _ids(fmap, kind=None):
    return {n["id"] for n in fmap["nodes"] if kind is None or n["kind"] == kind}


def _node(fmap, nid):
    return next(n for n in fmap["nodes"] if n["id"] == nid)


# -- ontology -----------------------------------------------------------------

def _minimal():
    return {"schema": onto.FEATURE_MAP_SCHEMA, "ontology": onto.ONTOLOGY_VERSION, "authoritative": False, "nodes": [
        onto.node("source", "SRC-OP", "operator prompt", "observed", origin="operator_prompt", digest="sha256:x"),
        onto.node("source", "SRC-SIGMA", "SIGMA output", "inferred", origin="model_stage"),
        onto.node("goal", "GOAL-1", "notes survive restart", "observed", sources=["SRC-OP"]),
        onto.node("verification", "VER-1", "restore test", "inferred", state="runnable",
                  command="python -m pytest tests/test_notes.py::test_restore"),
        onto.node("obligation", "OBL-AC-1", "needs a passing receipt", "inferred", subject="AC-1 note restored",
                  state="unmet", satisfiedBy=["VER-1"]),
    ]}


@pytest.mark.parametrize("mutate, code", [
    (lambda m: m.update(authoritative=True), "E-MAP-AUTHORITY"),
    (lambda m: m["nodes"][2].update(id="goal-1"), "E-MAP-ID"),
    (lambda m: m["nodes"][2].update(id="ACT-1"), "E-MAP-ID"),
    (lambda m: m["nodes"].append(copy.deepcopy(m["nodes"][2])), "E-MAP-DUPLICATE-ID"),
    (lambda m: m["nodes"][2].update(stage="SIGMA"), "E-MAP-STAGE"),
    (lambda m: m["nodes"][2].update(sources=["SRC-SIGMA"]), "E-MAP-OBSERVED-UNSOURCED"),
    (lambda m: m["nodes"][2].update(sources=["SRC-NOPE"]), "E-MAP-DANGLING"),
    (lambda m: m["nodes"][2].update(sources=["VER-1"]), "E-MAP-SOURCE-KIND"),
    (lambda m: m["nodes"][1].update(epistemic="observed"), "E-MAP-SOURCE-EPISTEMIC"),
    (lambda m: m["nodes"].append(onto.node("source", "SRC-F", "f", "observed", origin="repository_file", path="a.py")),
     "E-MAP-SOURCE-PIN"),
    (lambda m: m["nodes"][3].update(state="verified", epistemic="verified"), "E-MAP-VERIFIED-WITHOUT-RECEIPT"),
    (lambda m: m["nodes"][3].update(state="verified", epistemic="verified", receipt={"digest": "d", "exitCode": 1}),
     "E-MAP-VERIFIED-WITHOUT-RECEIPT"),
    (lambda m: m["nodes"][2].update(epistemic="verified", receipt={"digest": "d", "exitCode": 0}), "E-MAP-VERIFIED-KIND"),
    (lambda m: m["nodes"][3].update(command=""), "E-MAP-VERIFICATION-COMMAND"),
    (lambda m: m["nodes"][4].update(state="met"), "E-MAP-OBLIGATION-MET-UNVERIFIED"),
    (lambda m: m["nodes"][4].update(satisfiedBy=[]), "E-MAP-OBLIGATION-ORPHAN"),
    (lambda m: m["nodes"][4].update(satisfiedBy=["GOAL-1"]), "E-MAP-OBLIGATION-LINK"),
    (lambda m: m["nodes"][4].update(subject="First we will investigate how storage works"), "E-MAP-PLAN-AS-PASS"),
    (lambda m: m["nodes"].append(onto.node("failure", "FAIL-1", "disk full", "inferred")), "E-MAP-FAILURE-RECOVERY"),
    (lambda m: m["nodes"].append(onto.node("operator_unknown", "UNK-1", "sync?", "inferred")), "E-MAP-UNKNOWN-QUESTION"),
])
def test_ontology_rejects_each_false_claim(mutate, code):
    fmap = _minimal()
    assert onto.validate_feature_map(fmap) == []
    mutate(fmap)
    defects = onto.validate_feature_map(fmap)
    assert any(d.startswith("[%s]" % code) for d in defects), defects


def test_ontology_ids_are_case_sensitive_and_plan_detection_is_narrow():
    assert onto.is_plan_statement("Then decide on storage")
    assert onto.is_plan_statement("TODO: pick a database")
    assert not onto.is_plan_statement("The note typed before closing is shown after reopening.")
    assert not onto.is_plan_statement("Notes persist through storage.py.")
    fmap = _minimal()
    fmap["nodes"][4]["satisfiedBy"] = ["ver-1"]
    assert any("E-MAP-OBLIGATION-LINK" in d for d in onto.validate_feature_map(fmap))


# -- per-proposal projection --------------------------------------------------

def test_projection_software_proposal_synthetic_repo(tmp_path, repo):
    store, script, proposal = _software_ready(tmp_path, repo)
    calls = len(script.calls())
    fmap = build_proposal_feature_map(proposal, snapshot=take_repository_snapshot(str(repo)))
    assert fmap["authoritative"] is False and fmap["defects"] == [] and fmap["findings"] == []
    assert len(script.calls()) == calls  # projection makes no model call
    # OMNI: the operator's goal is observed from the prompt; model goals are inferred.
    assert _node(fmap, "GOAL-OP")["epistemic"] == "observed"
    assert any(n["kind"] == "journey" and n["statement"] == CRITERION for n in fmap["nodes"])
    # META: the human-answered question and the conflict both appear with stable ids.
    unk = _node(fmap, "UNK-UQ-1-1")
    assert unk["questionId"] == "UQ-1-1" and unk["status"] == "answered"
    assert any(i.startswith("CON-META-2-") for i in _ids(fmap, "contradiction"))
    # FORGE: repository surfaces are observed and pinned; trigger/precondition/failure come from labelled lines.
    surf = {n["path"]: n for n in fmap["nodes"] if n["kind"] == "surface" and n.get("path")}
    assert {"notes.py", "storage.py"} <= set(surf) and all(n["epistemic"] == "observed" for n in surf.values())
    pinned = {n["path"]: n["sha256"] for n in fmap["nodes"] if n.get("origin") == "repository_file"}
    assert set(pinned) >= {"notes.py", "storage.py"}
    assert _ids(fmap, "trigger") and _ids(fmap, "precondition")
    fail = [n for n in fmap["nodes"] if n["kind"] == "failure"]
    assert fail and fail[0]["recovery"].startswith("keep the note in memory")
    # SIGMA: every acceptance criterion has an obligation; nothing is met or verified.
    obligations = [n for n in fmap["nodes"] if n["kind"] == "obligation"]
    sdr_ac = [c["id"] for c in proposal["sdrArtifact"]["acceptanceCriteria"]] if proposal.get("sdrArtifact") else None
    assert obligations and all(n["state"] == "unmet" for n in obligations)
    if sdr_ac is not None:
        assert {n["criterionId"] for n in obligations} == set(sdr_ac)
    assert not [n for n in fmap["nodes"] if n["epistemic"] == "verified"]
    assert any(n["state"] == "runnable" for n in fmap["nodes"] if n["kind"] == "verification")
    md = render_feature_map_markdown(fmap)
    assert "Nothing here is verified" in md and "UQ-1-1" in md
    store.close()


def test_projection_normal_proposal_has_no_engineering_nodes(tmp_path, repo):
    script = PassScript({"OMNI": stage_output("OMNI", criteria=("Every staff member can find the checklist.",)),
                         "FORGE": stage_output("FORGE"), "SIGMA": _sigma})
    store = EventStore(str(tmp_path / "ledger.db"))
    relay = _relay(store, script)
    p = _ok(relay.execute(_cmd("compile_prompt_proposal", _compile_payload(
        repo, mode="normal", prompt="write a short guide for my staff on opening the shop"), "c1")))
    fmap = proposal_feature_map(store, p["proposalId"])["featureMap"]
    assert fmap["defects"] == []
    assert "GAP-NORMAL-MODE" in _ids(fmap)
    assert not [n for n in fmap["nodes"] if n["stage"] in ("FORGE", "SIGMA")]
    assert fmap["repository"]["observed"] is False  # normal mode does not scan the repository
    assert not [c for c in script.calls() if c[0] in ("FORGE", "SIGMA")]
    store.close()


def test_projection_alias_and_stale_repository_are_gaps(tmp_path, repo):
    store, _script_, proposal = _software_ready(tmp_path, repo)
    (repo / "storage.py").write_text("def save(notes):\n    raise NotImplementedError\n")
    stale = build_proposal_feature_map(proposal, snapshot=take_repository_snapshot(str(repo)))
    assert "GAP-REPO-STALE" in _ids(stale) and stale["defects"] == []
    alias = build_proposal_feature_map(proposal, snapshot=None, snapshot_error="TARGET_ROOT_NOT_CANONICAL: x")
    assert "GAP-REPO-UNOBSERVED" in _ids(alias) and alias["repository"]["error"].startswith("TARGET_ROOT")
    assert not [n for n in alias["nodes"] if n.get("origin") == "repository_file"]
    store.close()


# -- canonical target root: same enforcement, earlier and typed ----------------

def _alias(tmp_path, repo):
    link = tmp_path / "alias"
    link.symlink_to(repo, target_is_directory=True)
    return link


def test_alias_root_compile_refused_before_any_compiler_call(tmp_path, repo):
    script = _script()
    store = EventStore(str(tmp_path / "ledger.db"))
    relay = _relay(store, script)
    for cid, root in (("c-link", _alias(tmp_path, repo)), ("c-dots", Path(str(repo) + "/../repo")),
                      ("c-rel", Path("repo"))):
        receipt = relay.execute(_cmd("compile_prompt_proposal", _compile_payload(root), cid))
        _rejected(receipt, "PROMPT_PROPOSAL_TARGET_ROOT_NOT_CANONICAL")
    assert script.calls() == []
    assert not [a for a in store.all_aggregates() if a[0].startswith("prompt_proposal-")]
    # The refusal names the canonical path for the symlink case, so the operator can fix it.
    detail = str(relay.execute(_cmd("compile_prompt_proposal", _compile_payload(tmp_path / "alias"),
                                    "c-again")).get("detail"))
    assert str(repo) in detail
    # Root enforcement is unchanged: the canonical path compiles.
    p = _ok(relay.execute(_cmd("compile_prompt_proposal", _compile_payload(repo), "c-ok")))
    assert p["status"] == "clarification_required"
    store.close()


def test_alias_root_toggle_refused_and_state_unchanged(tmp_path, repo):
    script = _script()
    store = EventStore(str(tmp_path / "ledger.db"))
    relay = _relay(store, script)
    p = _ok(relay.execute(_cmd("compile_prompt_proposal", _compile_payload(repo), "c1")))
    p = _ok(relay.execute(_cmd("answer_prompt_proposal_questions", {
        **_ref(p), "answers": [{"questionId": "UQ-1-1", "answer": "Only this computer."}]}, "a1")))
    assert p["status"] == "awaiting_software_toggle"
    # The stored root stops being canonical (the folder is replaced by a link).
    real = repo.parent / "repo-real"
    repo.rename(real)
    repo.symlink_to(real, target_is_directory=True)
    stream = "prompt_proposal-" + p["proposalId"]
    before, events, calls = store.require_state(stream), len(store.read_stream(stream)), len(script.calls())
    _rejected(relay.execute(_cmd("enable_prompt_proposal_software_development", _ref(p), "t1")),
              "PROMPT_PROPOSAL_TARGET_ROOT_NOT_CANONICAL")
    assert store.require_state(stream) == before and len(store.read_stream(stream)) == events
    assert len(script.calls()) == calls and not [c for c in script.calls() if c[0] in ("FORGE", "SIGMA")]
    assert before["compilerSession"]["software"]["enabled"] is False
    store.close()


def test_normal_mode_alias_root_is_refused_before_any_compiler_call(tmp_path, repo):
    # Council P0-1 (2026-12-12): every proposal binds the exact canonical target
    # before its first compile, so Normal mode no longer accepts an alias root.
    script = PassScript({"OMNI": stage_output("OMNI", criteria=("Every staff member can find the checklist.",))})
    store = EventStore(str(tmp_path / "ledger.db"))
    relay = _relay(store, script)
    _rejected(relay.execute(_cmd("compile_prompt_proposal", _compile_payload(
        _alias(tmp_path, repo), mode="normal", prompt="write a short guide for my staff on opening the shop"), "c1")),
        "PROMPT_PROPOSAL_TARGET_ROOT_NOT_CANONICAL")
    assert script.calls() == []
    p = _ok(relay.execute(_cmd("compile_prompt_proposal", _compile_payload(
        repo, mode="normal", prompt="write a short guide for my staff on opening the shop"), "c2")))
    assert p["status"] == "ready_for_approval"
    snap = store.require_state("prompt_proposal-" + p["proposalId"])
    assert snap["targetIdentity"]["canonicalPath"] == str(repo)
    store.close()


# -- the read-only query over a real daemon -----------------------------------

def test_feature_map_query_over_real_daemon_is_read_only(tmp_path):
    from capt_ui.operator.runtime import Operator
    from desktop.desktop_runtime_client import RuntimeClient
    from tests.capt_runtime.pass_daemon import MODEL, PROVIDER, PassDaemon
    script = _script()
    d = PassDaemon(tmp_path, script)
    d.start()
    try:
        op = Operator(str(d.sock), str(d.token))
        op.connect()
        r = op.compile_prompt_proposal({**_compile_payload(d.target.resolve()), "provider": PROVIDER, "model": MODEL},
                                       "fm-" + uuid.uuid4().hex)
        assert r["status"] == "accepted", r
        pid = r["result"]["proposalId"]
        events = op.client.get_stream_events("prompt_proposal-" + pid)
        calls = list(d.calls)
        client = RuntimeClient(str(d.sock), str(d.token))
        client.connect()
        out = client.prompt_proposal_feature_map(pid)
        fmap = out["featureMap"]
        assert fmap["authoritative"] is False and fmap["defects"] == []
        assert fmap["feature"]["proposalId"] == pid and "UNK-UQ-1-1" in _ids(fmap)
        assert out["markdown"].startswith("# Feature map")
        assert op.client.get_stream_events("prompt_proposal-" + pid) == events and d.calls == calls
        with pytest.raises(Exception, match="PROMPT_PROPOSAL_ID_INVALID|PROMPT_PROPOSAL_NOT_FOUND"):
            client.prompt_proposal_feature_map("../etc/passwd")
        with pytest.raises(Exception, match="PROMPT_PROPOSAL_NOT_FOUND"):
            client.prompt_proposal_feature_map("pp-" + "0" * 24)
    finally:
        d.close()


# -- the versioned human map ---------------------------------------------------

def test_human_feature_map_checks_against_tree():
    fmap = doc.load(HUMAN_MAP)
    assert doc.check(fmap, REPO, map_path=HUMAN_MAP) == []
    assert fmap["mapVersion"] and fmap["authoritative"] is False
    stages = {n["stage"] for n in fmap["nodes"]}
    assert stages == {"OMNI", "META", "FORGE", "SIGMA"}
    assert not [n for n in fmap["nodes"] if n["epistemic"] == "verified"]  # never committed as verified


def test_human_map_check_catches_stale_pin_missing_symbol_and_bad_command(tmp_path):
    fmap = doc.load(HUMAN_MAP)
    broken = copy.deepcopy(fmap)
    src = next(n for n in broken["nodes"] if n.get("origin") == "repository_file")
    src["sha256"] = "0" * 64
    src2 = [n for n in broken["nodes"] if n.get("origin") == "repository_file"][1]
    src2["symbol"] = "no_such_symbol_xyz"
    ver = next(n for n in broken["nodes"] if n["kind"] == "verification")
    ver["command"] = "bash -c 'rm -rf /'"
    ver2 = [n for n in broken["nodes"] if n["kind"] == "verification"][1]
    ver2["command"] = "python3 -m pytest -q tests/capt_runtime/test_quad_final_passes.py::test_does_not_exist"
    escape = next(n for n in broken["nodes"] if n.get("origin") == "repository_file" and n is not src and n is not src2)
    escape["path"] = "../outside.py"
    defects = " ".join(doc.check(broken, REPO))
    for code in ("E-DOC-PIN-STALE", "E-DOC-SYMBOL", "E-DOC-COMMAND", "E-DOC-TEST-MISSING", "E-DOC-PATH"):
        assert code in defects, code
    with pytest.raises(ValueError, match="refusing to run"):
        doc.verify(broken, REPO, tmp_path / "out")


def test_verify_upgrades_only_with_passing_receipt(tmp_path):
    fmap = doc.load(HUMAN_MAP)
    original = json.dumps(fmap, sort_keys=True)
    target = {"VER-ONTOLOGY": 0, "VER-MAP-QUERY": 1}
    seen = []

    def runner(argv, **kw):
        nid = next(n["id"] for n in fmap["nodes"] if n.get("command") and doc._command_argv(n["command"]) == argv)
        seen.append((nid, kw["cwd"], "shell" in kw))
        return subprocess.CompletedProcess(argv, target[nid], stdout=b"synthetic " + nid.encode(), stderr=b"")

    summary = doc.verify(fmap, REPO, tmp_path / "out", only=list(target), runner=runner)
    assert sorted(n for n, _c, _s in seen) == sorted(target) and all(c == str(REPO) and not s for _n, c, s in seen)
    assert summary["ran"] == 2 and summary["passed"] == 1 and summary["failed"] == ["VER-MAP-QUERY"]
    assert summary["derivedDefects"] == []
    derived = json.loads((tmp_path / "out" / "verified.featuremap.json").read_text())
    by_id = {n["id"]: n for n in derived["nodes"]}
    assert by_id["VER-ONTOLOGY"]["epistemic"] == "verified" and by_id["VER-ONTOLOGY"]["receipt"]["exitCode"] == 0
    assert by_id["VER-MAP-QUERY"]["epistemic"] == "inferred" and by_id["VER-MAP-QUERY"]["lastReceipt"]["exitCode"] == 1
    assert by_id["OBL-EVIDENCE"]["state"] == "unmet"  # one of its two checks failed
    assert json.dumps(fmap, sort_keys=True) == original  # the committed map is never edited
    assert json.loads(HUMAN_MAP.read_text()) == fmap
