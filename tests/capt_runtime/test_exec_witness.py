"""Council P0-3 (2026-12-12): executor witness through a REAL daemon and an
INDEPENDENT recorder process that stores the exact bytes it receives.

One positive action reaches the recorder exactly once; each changed target,
revision, prompt or SDR records zero executions. Normal (intent-only) and
Software (explicit post-pass-3) controls are both covered. Refresh and
reconnect are read-only (zero compiler calls, zero executions, no events).
Scripted loopback provider only: no model, no network, no real provider.
The native Swift client is exercised against the same daemon by
swift_pass_probe.py phases 6-9.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from desktop.desktop_runtime_client import RuntimeClient
from tests.capt_runtime.pass_daemon import MODEL, PROVIDER, PassDaemon
from tests.test_pass_operator_controls import QUESTION, _Router

HERE = Path(__file__).resolve().parent
REMEMBER = "make my app remember stuff after i close it"
GUIDE = "write a short guide for my staff on opening the shop"


@pytest.fixture()
def daemon(tmp_path):
    d = PassDaemon(tmp_path, _Router(), recorder=True)
    d.start()
    yield d
    d.close()


def _client(d):
    c = RuntimeClient(str(d.sock), str(d.token))
    c.connect()
    return c


def _ok(r):
    assert r["status"] in ("accepted", "applied"), r
    return r["result"]


def _rej(r, code):
    assert r["status"] == "rejected", r
    assert code in json.dumps(r), r


def _compile(c, prompt, mode, root, key):
    return _ok(c.command("compile_prompt_proposal", {
        "originalPrompt": prompt, "targetRoot": str(root), "promptIntelligence": "AUTO", "mode": mode,
        "provider": PROVIDER, "model": MODEL, "requestedContextBudget": 32000, "requestedCapabilities": []}, key))


def _ref(p):
    return {"proposalId": p["proposalId"], "proposalRevision": p["revision"]}


def _ready_software(c, root, tag):
    p = _compile(c, REMEMBER, "software-development", root, tag + "-c")
    assert p["status"] == "clarification_required"
    p = _ok(c.command("answer_prompt_proposal_questions", {
        **_ref(p), "answers": [{"questionId": "UQ-1-1", "answer": "Only this computer."}]}, tag + "-a"))
    assert p["status"] == "awaiting_software_toggle"
    p = _ok(c.command("enable_prompt_proposal_software_development", _ref(p), tag + "-t"))
    assert p["status"] == "ready_for_approval" and p["artifact"]["documentDigest"].startswith("sha256:")
    return p


def _approve(c, p, root, tag, selection="upgrade"):
    ap = _ok(c.command("request_prompt_proposal_approval", {
        **_ref(p), "selection": selection, "responseMode": "SPOCK", "humanVerificationRequired": True,
        "expiresAt": "2030-01-01T00:00:00Z"}, tag + "-ap"))
    _ok(c.command("submit_approval_decision", {"requestId": ap["requestId"], "decision": "approve"}, tag + "-d"))
    run = {"targetRoot": str(root), "provider": PROVIDER, "model": MODEL, "requestedContextBudget": 32000,
           "approvalRequestId": ap["requestId"], "missionId": ap.get("missionId"), "taskId": ap.get("taskId"),
           "driverRunId": ap.get("driverRunId"), "responseMode": "SPOCK", "humanVerificationRequired": True}
    return ap, run


def _verify(d, state, expect):
    path = d.root / ("witness-state-%d.json" % expect)
    path.write_text(json.dumps(state))
    out = subprocess.run([sys.executable, "-I", str(HERE / "exec_witness_verify.py"), str(d.recorder_out),
                          str(path), "--expect-executions", str(expect)], capture_output=True, text=True)
    report = json.loads(out.stdout)
    assert out.returncode == 0 and report["ok"], json.dumps(report, indent=2)
    return report


def test_software_positive_once_and_every_negative_zero(daemon):
    d, c = daemon, _client(daemon)
    p = _ready_software(c, d.target, "s")

    # Negative: revision changed after approval (revise bumps the revision).
    ap_rev, run_rev = _approve(c, p, d.target, "neg-rev")
    _ok(c.command("revise_prompt_proposal", {"proposalId": p["proposalId"],
                                             "proposedPrompt": p["proposedPrompt"]}, "neg-rev-revise"))
    _rej(c.command("run_approved_hermes_inspection", {**run_rev, "objective": p["proposedPrompt"]}, "neg-rev-run"),
         "PROMPT_PROPOSAL_REVISION_MISMATCH_AT_EXECUTION")
    assert d.executions() == []
    p = c.get_state("prompt_proposal-" + p["proposalId"])
    assert p["compilationStatus"] == "ready_for_approval"

    ap, run = _approve(c, p, d.target, "pos")
    art = p["artifact"]
    begin = p["proposedPrompt"].index("=== CAPT SDR HANDOFF")
    # Negative: prompt edited (one changed byte outside the SDR).
    edited = p["proposedPrompt"].replace(p["proposedPrompt"][:1], p["proposedPrompt"][:1].swapcase(), 1)
    assert edited != p["proposedPrompt"]
    _rej(c.command("run_approved_hermes_inspection", {**run, "objective": edited}, "neg-prompt"),
         "SELECTED_PROMPT_MISMATCH_AT_EXECUTION")
    # Negative: SDR omitted / SDR substituted.
    _rej(c.command("run_approved_hermes_inspection",
                   {**run, "objective": p["proposedPrompt"][:begin].rstrip()}, "neg-sdr-omitted"), "AT_EXECUTION")
    _rej(c.command("run_approved_hermes_inspection",
                   {**run, "objective": p["proposedPrompt"].replace(art["documentDigest"], "sha256:" + "0" * 64)},
                   "neg-sdr-substituted"), "AT_EXECUTION")
    assert d.executions() == []

    # Positive: exactly once, verified from the recorder's own bytes.
    _ok(c.command("run_approved_hermes_inspection", {**run, "objective": p["proposedPrompt"]}, "pos-run"))
    binding = c.get_state("human_approval-" + ap["requestId"])["scope"]["approvalBinding"]
    report = _verify(d, {"approvalBinding": binding, "proposal": p, "objective": p["proposedPrompt"]}, 1)
    assert report["sdr"]["digest"] == art["documentDigest"]
    # Replay of the same run (same idempotency key) and a second run on the
    # consumed approval do not reach the executor again.
    c.command("run_approved_hermes_inspection", {**run, "objective": p["proposedPrompt"]}, "pos-run")
    second = c.command("run_approved_hermes_inspection", {**run, "objective": p["proposedPrompt"]}, "pos-run-2")
    assert second["status"] != "accepted" or len(d.executions()) == 1, second
    assert len(d.executions()) == 1
    c.disconnect()


def test_target_replaced_after_approval_records_zero(daemon):
    d, c = daemon, _client(daemon)
    root = d.root / "target-b"
    root.mkdir()
    (root / "notes.py").write_text("NOTES = []\n")
    p = _ready_software(c, root, "t")
    _, run = _approve(c, p, root, "t")
    shutil.move(str(root), str(d.root / "target-b-old"))
    root.mkdir()
    (root / "notes.py").write_text("NOTES = []\n")
    _rej(c.command("run_approved_hermes_inspection", {**run, "objective": p["proposedPrompt"]}, "t-run"),
         "PROMPT_PROPOSAL_TARGET_CHANGED_AT_EXECUTION")
    assert d.executions() == []
    # A fresh proposal for the new directory needs its own approval (no inherited authority).
    p2 = _ready_software(c, root, "t2")
    assert p2["targetIdentity"]["inode"] != p["targetIdentity"]["inode"]
    c.disconnect()


def test_normal_intent_only_control_reaches_recorder_once_without_engineering(daemon):
    d, c = daemon, _client(daemon)
    p = _compile(c, GUIDE, "normal", d.target, "n-c")
    assert p["status"] == "ready_for_approval"
    assert not [x for x in d.calls if x.get("stage") in ("FORGE", "SIGMA")]
    ap, run = _approve(c, p, d.target, "n")
    _ok(c.command("run_approved_hermes_inspection", {**run, "objective": p["proposedPrompt"]}, "n-run"))
    binding = c.get_state("human_approval-" + ap["requestId"])["scope"]["approvalBinding"]
    assert "sdrDigest" not in binding
    _verify(d, {"approvalBinding": binding, "proposal": p, "objective": p["proposedPrompt"]}, 1)
    c.disconnect()


def test_refresh_reconnect_and_status_reads_are_read_only(daemon):
    d, c = daemon, _client(daemon)
    p = _compile(c, REMEMBER, "software-development", d.target, "r-c")
    calls, recorded = len(d.calls), len(d.recorded())
    head = c.identity()["headSequence"]
    for _ in range(3):
        c.get_state("prompt_proposal-" + p["proposalId"])
        c.get_stream_events("prompt_proposal-" + p["proposalId"])
    c.disconnect()
    d.stop()
    d.start()
    c2 = _client(d)
    snap = c2.get_state("prompt_proposal-" + p["proposalId"])
    assert snap["compilerSession"]["questions"][0]["id"] == "UQ-1-1"
    assert len(d.calls) == calls and len(d.recorded()) == recorded
    assert c2.identity()["headSequence"] == head
    c2.disconnect()


def test_verifier_detects_tampered_bytes_and_sdr(daemon, tmp_path):
    """The verifier is not a rubber stamp: altered bytes and an altered SDR fail."""
    d, c = daemon, _client(daemon)
    p = _ready_software(c, d.target, "v")
    ap, run = _approve(c, p, d.target, "v")
    _ok(c.command("run_approved_hermes_inspection", {**run, "objective": p["proposedPrompt"]}, "v-run"))
    binding = c.get_state("human_approval-" + ap["requestId"])["scope"]["approvalBinding"]
    state = {"approvalBinding": binding, "proposal": p, "objective": p["proposedPrompt"]}
    _verify(d, state, 1)
    from tests.capt_runtime import exec_witness_verify as v
    exec_entry = [e for e in d.recorded() if e["kind"] == "execution"][0]
    copy = tmp_path / "rec-copy"
    shutil.copytree(d.recorder_out, copy)
    f = copy / exec_entry["file"]
    raw = f.read_bytes()
    ac = p["artifact"]["document"]["acceptanceCriteria"][0]["id"]
    f.write_bytes(raw.replace(("- %s " % ac).encode(), ("- %s " % ac.lower()).encode(), 1))
    report = v.verify(copy, state, 1)
    failed = {x["check"] for x in report["checks"] if not x["ok"]}
    assert "envelope-integrity#%d" % exec_entry["seq"] in failed
    assert {"sdr-segment-bytes-equal", "sdr-ids-case-exact"} <= failed
    c.disconnect()


def test_serve_witness_reads_ledger_and_recorder_not_expectations(daemon):
    """The --witness helper Dot uses after a native-app approval: it derives the
    approved text from the ledger by selectedPromptKind and checks the recorder's
    bytes. Before any run it reports no execution; after one run it passes; with
    a wrong expected count it fails."""
    from tests.capt_runtime.swift_pass_probe import native_witness
    d, c = daemon, _client(daemon)
    (d.root / "serve.json").write_text(json.dumps(
        {"sock": str(d.sock), "token": str(d.token), "recorder": str(d.recorder_out)}))
    p = _ready_software(c, d.target, "w")
    ap, run = _approve(c, p, d.target, "w")
    before = native_witness(d.root, ap["requestId"], 1)
    assert not before["ok"] and before["executionCount"] == 0
    _ok(c.command("run_approved_hermes_inspection", {**run, "objective": p["proposedPrompt"]}, "w-run"))
    after = native_witness(d.root, ap["requestId"], 1)
    assert after["ok"], json.dumps(after, indent=2)
    assert {"sdr-digest", "sdr-segment-bytes-equal", "target-identity", "prompt-digest"} <= {
        x["check"] for x in after["checks"] if x["ok"]}
    assert not native_witness(d.root, ap["requestId"], 2)["ok"]
    latest = native_witness(d.root, "latest", 1)
    assert latest["ok"] and latest["approvalId"] == ap["requestId"]
    c.disconnect()
