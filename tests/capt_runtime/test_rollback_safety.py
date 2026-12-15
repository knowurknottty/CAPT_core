"""Council P1-5 (2026-12-12): rollback safety and older-reader refusal.

* A reader refuses a ledger that records a durable feature it does not
  support, before READY, without writing to it.
* The pre-rollback gate refuses a reader tree that predates reader
  requirements (b7f0ac4e and earlier) for any ledger this code has opened.
* Unresolved execution, consumed authority and clarification provenance are
  preserved across a refused rollback and a return to this reader.
Scripted loopback provider only.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from capt_runtime.ledger_readers import (
    SUPPORTED_READER_FEATURES, LedgerReaderTooOld, check_reader,
)
from capt_runtime.store import EventStore
from desktop.desktop_runtime_client import RuntimeClient
from tests.capt_runtime.pass_daemon import MODEL, PROVIDER, REPO, PassDaemon
from tests.capt_runtime.test_exec_witness import _approve, _ok, _ready_software, _compile, REMEMBER
from tests.test_pass_operator_controls import _Router


def _files_hash(ledger: Path) -> str:
    h = hashlib.sha256()
    for f in sorted(ledger.parent.glob(ledger.name + "*")):
        h.update(f.name.encode())
        h.update(f.read_bytes())
    return h.hexdigest()


def test_store_records_features_and_refuses_unknown_future_feature(tmp_path, ephemeral_state_key):
    ledger = tmp_path / "ledger.db"
    EventStore(str(ledger)).close()
    conn = sqlite3.connect(str(ledger))
    assert [r[0] for r in conn.execute("SELECT feature FROM reader_requirements")] == list(SUPPORTED_READER_FEATURES)
    conn.execute("INSERT INTO reader_requirements VALUES ('future.feature/9', '2030-01-01T00:00:00Z')")
    conn.commit()
    conn.close()
    with pytest.raises(LedgerReaderTooOld, match="future.feature/9"):
        EventStore(str(ledger))


def test_pre_rollback_gate_refuses_reader_without_requirements(tmp_path, ephemeral_state_key):
    ledger = tmp_path / "ledger.db"
    EventStore(str(ledger)).close()
    old_tree = tmp_path / "old-reader"  # stands in for b7f0ac4e: no ledger_readers module
    (old_tree / "capt_runtime").mkdir(parents=True)
    refused = check_reader(ledger, old_tree)
    assert refused["safe"] is False and refused["missing"] == list(SUPPORTED_READER_FEATURES)
    assert check_reader(ledger, REPO)["safe"] is True
    out = subprocess.run([sys.executable, "-m", "capt_runtime.ledger_readers", "check", "--ledger", str(ledger),
                          "--reader-tree", str(old_tree)], cwd=str(REPO), capture_output=True, text=True)
    assert out.returncode == 3 and json.loads(out.stdout)["safe"] is False


def test_refused_rollback_preserves_execution_authority_and_provenance(tmp_path):
    d = PassDaemon(tmp_path, _Router(), recorder=True)
    d.start()
    try:
        c = RuntimeClient(str(d.sock), str(d.token))
        c.connect()
        clar = _compile(c, REMEMBER, "software-development", d.target, "rb-clar")
        answered = _ready_software(c, d.target, "rb-ans")
        used = _ready_software(c, d.target, "rb-used")
        ap_used, run_used = _approve(c, used, d.target, "rb-used")
        _ok(c.command("run_approved_hermes_inspection", {**run_used, "objective": used["proposedPrompt"]}, "rb-used-run"))
        pending = _ready_software(c, d.target, "rb-open")
        ap_open, run_open = _approve(c, pending, d.target, "rb-open")
        streams = {"clarification": "prompt_proposal-" + clar["proposalId"],
                   "answered": "prompt_proposal-" + answered["proposalId"],
                   "consumed": "human_approval-" + ap_used["requestId"],
                   "unresolved": "human_approval-" + ap_open["requestId"]}
        before = {k: c.get_state(v) for k, v in streams.items()}
        c.disconnect()
        d.stop()

        # A reader that lacks a recorded feature (simulated by a future feature
        # on a COPY of the ledger) refuses before READY and writes nothing.
        copy_dir = tmp_path / "copy"
        copy_dir.mkdir()
        for f in d.state.glob("ledger.db*"):
            shutil.copy2(f, copy_dir / f.name)
        conn = sqlite3.connect(str(copy_dir / "ledger.db"))
        conn.execute("INSERT INTO reader_requirements VALUES ('future.feature/9', '2030-01-01T00:00:00Z')")
        conn.commit()
        conn.close()
        h0 = _files_hash(copy_dir / "ledger.db")
        log = tmp_path / "refused.log"
        proc = subprocess.run(
            [sys.executable, "-m", "desktop.capt_runtime_service", "--ledger", str(copy_dir / "ledger.db"),
             "--sock", str(tmp_path / "refused.sock"), "--token-file", str(copy_dir / "token")],
            cwd=str(REPO), env=d.env, stdout=open(log, "w"), stderr=subprocess.STDOUT, timeout=60)
        text = log.read_text()
        assert proc.returncode != 0 and "CAPT_RUNTIME_SERVICE_READY" not in text, text[-2000:]
        assert "CAPT_LEDGER_REQUIRES_NEWER_READER" in text, text[-2000:]
        assert _files_hash(copy_dir / "ledger.db") == h0

        # Back on this reader: everything preserved; the unresolved approval runs once.
        d.start()
        c = RuntimeClient(str(d.sock), str(d.token))
        c.connect()
        after = {k: c.get_state(v) for k, v in streams.items()}
        assert after == before
        assert [q["id"] for q in after["clarification"]["compilerSession"]["questions"]] == ["UQ-1-1"]
        prov = after["answered"]["compilerSession"]["answers"][0]
        assert prov["questionId"] == "UQ-1-1" and prov["actorKind"] == "human" and prov["commandId"]
        assert after["consumed"]["state"] == "consumed" and after["consumed"]["remainingUses"] == 0
        assert after["unresolved"]["state"] == "approved" and after["unresolved"]["remainingUses"] == 1
        execs = len(d.executions())
        _ok(c.command("run_approved_hermes_inspection", {**run_open, "objective": pending["proposedPrompt"]}, "rb-open-run"))
        assert len(d.executions()) == execs + 1
        c.disconnect()
    finally:
        d.close()
