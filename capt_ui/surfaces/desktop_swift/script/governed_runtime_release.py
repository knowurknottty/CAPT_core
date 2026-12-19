#!/usr/bin/env python3
"""Governed release controller for the local CAPT RuntimeService.

This is the controller that ``reversible_runtime_switch.py`` requires. It
upgrades ``<state>/runtime-venv`` to a candidate staged by
``install_local_runtime.sh --stage-only`` without bypassing any CAPT rule:

* Every gate comes from the authenticated RuntimeService or from the stopped
  ledger itself, never from a flag, a local boolean or a JSON file.
* The service is checkpointed and stopped only while the release lock is
  held, and only after the authenticated readiness witness reports it
  eligible for quiescence (no unresolved reservations, no active runs or
  tool executions, clean recovery, a current checkpoint).
* After the stop, the ledger head must still be the checkpoint head. A
  supervisor that restarts the service, or any write after the checkpoint,
  aborts the release before a directory moves.
* After activation the service is started from the new directory and the
  controller proves: a new process from the new venv, an authenticated and
  intact EventStore whose chain still contains the pinned checkpoint digest,
  a clean current checkpoint, the expected source marker, and installed files
  matching the wheel's RECORD hashes.
* On any failure the switch module rolls the directories back, and this
  controller restarts the previous runtime and verifies it the same way.
* ``--reconcile-plan`` is the one, narrow exception to "eligible for
  quiescence": when the only blockers are reservations that need a human
  finding, and the plan names exactly those reservations (checked against
  the authenticated readiness witness and the checkpoint), the release goes
  ahead. Right after the new runtime passes its postcheck, each finding is
  applied through the human-only ``reconcile_reservation`` command and a
  fresh checkpoint must come back clean. The plan grants nothing: the
  RuntimeService applies each finding under the human operator's token and
  refuses any reservation that moved since it was reviewed. A failure before
  the first finding rolls back as usual; once findings are written, no
  switch back is offered and the result says what is still unresolved.

It never edits the ledger, rotates credentials, kills a process by signal or
touches anything outside the state directory. Run it with the CANDIDATE's
interpreter and ``-I`` so that every module is loaded before directories
move. ``--plan`` is read-only.

Exit codes: 0 released (or plan ok), 2 usage, 3 blocked before any stop,
4 release failed and the previous runtime is serving again, 5 manual
reconciliation required.
"""
from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Dict, List, Optional
from uuid import uuid4

SCRIPT_DIR = Path(__file__).resolve().parent
SWITCH = runpy.run_path(str(SCRIPT_DIR / "reversible_runtime_switch.py"))
switch_runtime = SWITCH["switch_runtime"]
ReleaseBlocked = SWITCH["ReleaseBlocked"]

SHA_RE = re.compile(r"[0-9a-f]{40}")
STOP_TIMEOUT_S = 30.0
SETTLE_S = 3.0
START_TIMEOUT_S = 70.0


class ControllerError(RuntimeError):
    """A release step failed. ``code`` is a stable machine-readable reason."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(code + ((": " + detail) if detail else ""))
        self.code = code


# --------------------------------------------------------------------------
# Pure checks (unit-tested without a RuntimeService)
# --------------------------------------------------------------------------

def site_packages(venv: Path) -> Path:
    sites = sorted((venv / "lib").glob("python*/site-packages"))
    if len(sites) != 1 or sites[0].is_symlink():
        raise ControllerError("VENV_SITE_PACKAGES_AMBIGUOUS", str(venv))
    return sites[0]


def verify_wheel_record(venv: Path, distribution: str = "capt_solo") -> Dict[str, Any]:
    """Check every hashed file in the distribution's RECORD against disk."""
    site = site_packages(venv)
    infos = sorted(site.glob(distribution + "-*.dist-info"))
    if len(infos) != 1:
        raise ControllerError("DIST_INFO_AMBIGUOUS", distribution)
    record = infos[0] / "RECORD"
    if record.is_symlink() or not record.is_file():
        raise ControllerError("RECORD_MISSING", str(record))
    checked = 0
    skipped = 0
    with record.open(newline="", encoding="utf-8") as stream:
        for row in csv.reader(stream):
            if len(row) < 2 or not row[1]:
                continue
            algo, _, expected = row[1].partition("=")
            if algo != "sha256":
                raise ControllerError("RECORD_HASH_ALGORITHM", row[1])
            rel = Path(row[0])
            if rel.is_absolute():
                raise ControllerError("RECORD_ABSOLUTE_PATH", row[0])
            target = (site / rel)
            resolved = target.resolve()
            if site.resolve() not in resolved.parents:
                # Console scripts live in <venv>/bin and carry an absolute
                # interpreter path that the switch legitimately rewrites
                # when the venv moves, so their install-time hash is stale.
                if venv.resolve() in resolved.parents and rel.parts[:3] == ("..", "..", ".."):
                    skipped += 1
                    continue
                raise ControllerError("RECORD_PATH_ESCAPES_VENV", row[0])
            if target.is_symlink() or not target.is_file():
                raise ControllerError("RECORD_FILE_MISSING", row[0])
            actual = base64.urlsafe_b64encode(
                hashlib.sha256(target.read_bytes()).digest()).rstrip(b"=").decode()
            if actual != expected:
                raise ControllerError("RECORD_DIGEST_MISMATCH", row[0])
            checked += 1
    if checked < 50:
        raise ControllerError("RECORD_TOO_SMALL", str(checked))
    return {"distInfo": infos[0].name, "filesVerified": checked, "scriptsSkipped": skipped}


def read_marker(venv: Path, name: str = "CAPT_SOURCE_HEAD") -> str:
    marker = venv / name
    if marker.is_symlink() or not marker.is_file():
        raise ControllerError("SOURCE_MARKER_MISSING", str(marker))
    return marker.read_text(encoding="utf-8").strip()


def stopped_ledger_head(ledger: Path, pinned_seq: int) -> Dict[str, Any]:
    """Read the stopped ledger read-only: head sequence and the pinned digest."""
    db = sqlite3.connect("file:" + str(ledger) + "?mode=ro", uri=True)
    try:
        head = db.execute("select max(global_sequence) from events").fetchone()[0]
        row = db.execute("select chain_digest from events where global_sequence=?",
                         (pinned_seq,)).fetchone()
    finally:
        db.close()
    return {"headSequence": head, "pinnedDigest": row[0] if row else None}


# The only readiness blockers a human reconciliation plan can answer.
PLAN_COVERED_BLOCKERS = frozenset({"UNRESOLVED_RESERVATIONS", "CHECKPOINT_RECOVERY_NOT_CLEAN"})


def assert_gate(checkpoint: Dict[str, Any], identity_after: Dict[str, Any],
                readiness: Dict[str, Any], stopped: Dict[str, Any],
                plan_ids: Optional[frozenset] = None) -> Dict[str, Any]:
    """Combine the authenticated facts into the switch's preflight gate.

    With a reconciliation plan, an awaiting_reconciliation checkpoint passes
    only when the plan names exactly its open reservations, and the only
    readiness blockers are the ones those reservations cause.
    """
    rec = checkpoint.get("recoveryState") or {}
    kind = rec.get("kind") if isinstance(rec, dict) else rec
    if kind != "clean":
        open_ids = rec.get("openReservationIds") if isinstance(rec, dict) else None
        if not (plan_ids and kind == "awaiting_reconciliation"
                and isinstance(open_ids, list) and frozenset(open_ids) == plan_ids
                and len(open_ids) == len(plan_ids)):
            raise ControllerError("CHECKPOINT_RECOVERY_NOT_CLEAN", str(kind))
    blockers = list(readiness.get("blockers") or [])
    if plan_ids:
        if frozenset(readiness.get("unresolvedReservationIds") or []) != plan_ids:
            raise ControllerError("RECONCILIATION_PLAN_MISMATCH",
                                  "plan does not name exactly the unresolved reservations")
        blockers = [b for b in blockers if b not in PLAN_COVERED_BLOCKERS]
        readiness = dict(readiness, blockers=blockers, eligibleForQuiescence=not blockers)
    seq = (checkpoint.get("ledgerPosition") or {}).get("globalSequence")
    digest = checkpoint.get("ledgerDigest")
    if not isinstance(seq, int) or seq < 1 or not str(digest or "").startswith("sha256:"):
        raise ControllerError("CHECKPOINT_POSITION_INVALID")
    if identity_after.get("headSequence") != seq or identity_after.get("ledgerChainDigest") != digest:
        raise ControllerError("LEDGER_MOVED_DURING_CHECKPOINT")
    if readiness.get("eligibleForQuiescence") is not True or readiness.get("blockers"):
        raise ControllerError("NOT_ELIGIBLE_FOR_QUIESCENCE",
                              ",".join(readiness.get("blockers") or []))
    if readiness.get("checkpointId") != checkpoint.get("checkpointId"):
        raise ControllerError("READINESS_CHECKPOINT_MISMATCH")
    if readiness.get("headSequence") != seq:
        raise ControllerError("READINESS_HEAD_MISMATCH")
    if stopped.get("headSequence") != seq:
        raise ControllerError("LEDGER_WRITTEN_AFTER_CHECKPOINT",
                              "%s != %s" % (stopped.get("headSequence"), seq))
    if stopped.get("pinnedDigest") != digest:
        raise ControllerError("PINNED_CHAIN_DIGEST_MISMATCH")
    return {"checkpointHeadSequence": seq, "checkpointChainDigest": digest}


def parse_etime(value: str) -> int:
    """Parse BSD/GNU ``ps -o etime`` ([[dd-]hh:]mm:ss) into seconds."""
    value = value.strip()
    days = 0
    if "-" in value:
        d, value = value.split("-", 1)
        days = int(d)
    parts = [int(p) for p in value.split(":")]
    while len(parts) < 3:
        parts.insert(0, 0)
    h, m, s = parts[-3:]
    return ((days * 24 + h) * 60 + m) * 60 + s


# --------------------------------------------------------------------------
# Operations against a live state directory
# --------------------------------------------------------------------------

class RuntimeOps:
    """Authenticated operations for one state directory."""

    def __init__(self, state_dir: Path, env: Optional[Dict[str, str]] = None) -> None:
        from desktop.desktop_runtime_client import RuntimeClient
        from capt_runtime.cli_ramp import is_running
        from capt_runtime.checkpoint import verify_checkpoint
        from capt_runtime.release_readiness import read_authenticated_release_readiness
        self._client_cls = RuntimeClient
        self._is_running = is_running
        self.verify_checkpoint = verify_checkpoint
        self._readiness = read_authenticated_release_readiness
        self.state = state_dir
        self.sock = state_dir / "runtime.sock"
        self.token = state_dir / "runtime.token"
        self.ledger = state_dir / "runtime.db"
        self.pid_file = state_dir / "runtime.pid"
        self.env = env

    def running(self) -> bool:
        return self.sock.exists() and self._is_running(self.sock)

    def client(self):
        c = self._client_cls(str(self.sock), str(self.token), command_timeout=60.0)
        identity = c.connect()
        if identity.get("integrity") != "ok":
            c.disconnect()
            raise ControllerError("EVENTSTORE_INTEGRITY_NOT_OK")
        if identity.get("ledgerPath") != str(self.ledger):
            c.disconnect()
            raise ControllerError("AUTHENTICATED_LEDGER_PATH_MISMATCH",
                                  str(identity.get("ledgerPath")))
        return c, identity

    def readiness(self, candidate_sha: str) -> Dict[str, Any]:
        return self._readiness(self.state, candidate_sha)

    def pid(self) -> Optional[int]:
        try:
            return int(self.pid_file.read_text().strip())
        except (OSError, ValueError):
            return None

    def wait_stopped(self, old_pid: Optional[int]) -> None:
        deadline = time.monotonic() + STOP_TIMEOUT_S
        while time.monotonic() < deadline:
            alive = False
            if old_pid:
                try:
                    os.kill(old_pid, 0)
                    alive = True
                except ProcessLookupError:
                    alive = False
                except PermissionError:
                    alive = True
            if not alive and not self.running():
                break
            time.sleep(0.2)
        else:
            raise ControllerError("RUNTIME_DID_NOT_STOP")
        # A supervisor (launchd KeepAlive, an app's auto-start) must not
        # bring a runtime back while directories move.
        time.sleep(SETTLE_S)
        if self.running():
            raise ControllerError("RUNTIME_RESTARTED_BY_SUPERVISOR")

    def service_process_alive(self, pid: Optional[int]) -> bool:
        """True if ``pid`` is a live RuntimeService for this ledger, even one
        that has not opened its socket yet."""
        if not pid:
            return False
        ps = subprocess.run(["/bin/ps", "-o", "command=", "-p", str(pid)],
                            capture_output=True, text=True, timeout=10)
        command = ps.stdout.strip()
        return (ps.returncode == 0 and "desktop.capt_runtime_service" in command
                and str(self.ledger) in command)

    def start(self, venv: Path) -> None:
        env = dict(os.environ if self.env is None else self.env)
        env.pop("PYTHONPATH", None)
        env.pop("PYTHONHOME", None)
        proc = subprocess.run(
            [str(venv / "bin" / "python"), "-I", "-m", "capt_cli", "--json", "start",
             "--state-dir", str(self.state)],
            cwd=str(self.state), env=env, capture_output=True, text=True,
            timeout=START_TIMEOUT_S)
        if proc.returncode != 0:
            log = self.state / "start.log"
            tail = log.read_text(errors="replace")[-800:] if log.is_file() else ""
            raise ControllerError("RUNTIME_START_FAILED",
                                  (proc.stderr[-400:] + " | " + tail).strip())

    def process_from(self, pid: int, venv: Path, not_before: float) -> Dict[str, Any]:
        """Prove that ``pid`` is a RuntimeService started after ``not_before``
        whose loaded files come from ``venv``."""
        ps = subprocess.run(["/bin/ps", "-o", "etime=", "-o", "command=", "-p", str(pid)],
                            capture_output=True, text=True, timeout=10)
        line = ps.stdout.strip()
        if ps.returncode != 0 or not line:
            raise ControllerError("RUNTIME_PROCESS_MISSING", str(pid))
        etime, _, command = line.partition(" ")
        started = time.time() - parse_etime(etime)
        if started < not_before - 2:
            raise ControllerError("RUNTIME_PROCESS_PREDATES_ACTIVATION", str(pid))
        if "desktop.capt_runtime_service" not in command or str(self.ledger) not in command:
            raise ControllerError("RUNTIME_PROCESS_IDENTITY_MISMATCH", command[:200])
        lsof = shutil.which("lsof") or "/usr/sbin/lsof"
        out = subprocess.run([lsof, "-n", "-P", "-p", str(pid), "-Fn"],
                             capture_output=True, text=True, timeout=20).stdout
        paths = [l[1:] for l in out.splitlines() if l.startswith("n/")]
        root = str(venv.resolve()) + "/lib/"
        inside = [p for p in paths if p.startswith(root)]
        if not inside:
            raise ControllerError("RUNTIME_PROCESS_VENV_UNVERIFIED", str(pid))
        return {"pid": pid, "startedAt": round(started, 1), "venvFilesMapped": len(inside)}


# --------------------------------------------------------------------------
# The release transaction
# --------------------------------------------------------------------------

def postcheck_for(ops: RuntimeOps, venv: Path, expected_sha: str, seq: int, digest: str,
                  not_before: float, plan_ids: Optional[frozenset] = None) -> Dict[str, Any]:
    if not ops.running():
        ops.start(venv)
    pid = ops.pid()
    if pid is None:
        raise ControllerError("RUNTIME_PID_UNPUBLISHED")
    process = ops.process_from(pid, venv, not_before)
    client, identity = ops.client()
    try:
        if not isinstance(identity.get("headSequence"), int) or identity["headSequence"] < seq:
            raise ControllerError("POSTCHECK_HEAD_REGRESSED")
        newest = client._query({"op": "checkpoints"})["result"]["checkpoints"][0]
    finally:
        client.disconnect()
    carried = (plan_ids and newest.get("recoveryState") == "awaiting_reconciliation"
               and frozenset(newest.get("openReservations") or []) == plan_ids)
    if newest.get("integrityVerified") is not True or not (
            newest.get("recoveryState") == "clean" or carried):
        raise ControllerError("POSTCHECK_CHECKPOINT_NOT_CLEAN")
    if newest.get("globalSequence", seq) < seq:
        raise ControllerError("POSTCHECK_CHECKPOINT_REGRESSED")
    if stopped_ledger_head(ops.ledger, seq)["pinnedDigest"] != digest:
        raise ControllerError("POSTCHECK_PINNED_DIGEST_MISMATCH")
    if read_marker(venv) != expected_sha:
        raise ControllerError("POSTCHECK_SOURCE_MARKER_MISMATCH")
    record = verify_wheel_record(venv)
    return {
        "authenticatedRuntimeService": True, "sourceDigestsVerified": True,
        "eventStoreContinuityVerified": True, "processHealthy": True,
        "sourceSha": expected_sha, "stateRoot": str(ops.state),
        "process": process, "record": record, "headSequence": identity["headSequence"],
    }


RECON_DISPOSITIONS = ("no_external_effect", "not_executed", "effect_accepted")
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


def load_reconcile_plan(path: Path) -> Dict[str, Any]:
    """A human's findings, one per unresolved reservation. Data, not authority:
    the runtime applies each one only for the human operator's token."""
    raw = Path(path).read_text(encoding="utf-8")
    plan = json.loads(raw)
    entries = plan.get("reservations") if isinstance(plan, dict) else None
    if not isinstance(entries, list) or not entries or len(entries) > 4096:
        raise ControllerError("RECONCILIATION_PLAN_INVALID", "reservations list missing")
    seen = set()
    for e in entries:
        if not isinstance(e, dict) or set(e) != {"grantId", "reservationId", "priorState",
                                                  "disposition", "reason", "evidenceDigest"}:
            raise ControllerError("RECONCILIATION_PLAN_INVALID", "entry fields")
        if (not isinstance(e["grantId"], str) or not e["grantId"]
                or not isinstance(e["reservationId"], str) or not e["reservationId"]
                or e["priorState"] not in ("open", "awaiting_reconciliation")
                or e["disposition"] not in RECON_DISPOSITIONS
                or not isinstance(e["reason"], str) or not e["reason"].strip()
                or len(e["reason"]) > 2048
                or not DIGEST_RE.fullmatch(str(e["evidenceDigest"]))):
            raise ControllerError("RECONCILIATION_PLAN_INVALID", e.get("reservationId", "?"))
        if e["reservationId"] in seen:
            raise ControllerError("RECONCILIATION_PLAN_INVALID", "duplicate " + e["reservationId"])
        seen.add(e["reservationId"])
    plan["planDigest"] = "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return plan


def apply_reconcile_plan(ops: RuntimeOps, plan: Dict[str, Any], tag: str,
                         log: Callable[[str], None]) -> Dict[str, Any]:
    """Apply each finding through the human-only reconcile_reservation command,
    then checkpoint. Keys are derived from the plan, so a rerun replays rather
    than acting twice. Nothing here is retried or rolled back."""
    applied, refused = 0, []
    client, _ = ops.client()
    try:
        for e in plan["reservations"]:
            key = "release-recon-" + tag + "-" + hashlib.sha256(
                e["reservationId"].encode("utf-8")).hexdigest()[:24]
            receipt = client.command("reconcile_reservation", dict(e), key)
            if receipt.get("status") in ("accepted", "idempotent"):
                applied += 1
            else:
                refused.append({"reservationId": e["reservationId"],
                                "error": str(receipt.get("detail") or receipt.get("error"))[:200]})
        log("reconciled %d of %d reservations" % (applied, len(plan["reservations"])))
        cp = client.command("checkpoint_runtime", {}, "release-recon-cp-" + tag)
    finally:
        client.disconnect()
    checkpoint = cp.get("result") or {}
    rec = checkpoint.get("recoveryState") or {}
    kind = rec.get("kind") if isinstance(rec, dict) else rec
    return {"applied": applied, "refused": refused, "planDigest": plan.get("planDigest"),
            "checkpointId": checkpoint.get("checkpointId"), "recoveryState": kind,
            "clean": cp.get("status") == "accepted" and kind == "clean" and not refused}


def release(state_dir: Path, candidate: Path, expected_sha: str, *,
            env: Optional[Dict[str, str]] = None, log: Callable[[str], None] = print,
            ops: Optional[RuntimeOps] = None,
            reconcile_plan: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    plan_ids = (frozenset(e["reservationId"] for e in reconcile_plan["reservations"])
                if reconcile_plan else None)
    state_dir = state_dir.resolve(strict=True)
    active = state_dir / "runtime-venv"
    backup_root = state_dir / "runtime-backups"
    if not SHA_RE.fullmatch(expected_sha):
        raise ControllerError("INVALID_SOURCE_SHA")
    if active.is_symlink() or not active.is_dir():
        raise ControllerError("ACTIVE_RUNTIME_NOT_A_DIRECTORY")
    if read_marker(candidate) != expected_sha:
        raise ControllerError("CANDIDATE_SOURCE_IDENTITY_MISMATCH")
    previous_sha = read_marker(active)
    if previous_sha == expected_sha:
        raise ControllerError("CANDIDATE_ALREADY_ACTIVE")
    candidate_record = verify_wheel_record(candidate)
    log("candidate verified: %s files" % candidate_record["filesVerified"])
    ops = ops or RuntimeOps(state_dir, env)
    if not ops.running():
        raise ControllerError("RUNTIME_NOT_RUNNING", "nothing to quiesce")
    pinned: Dict[str, Any] = {}
    stopped_by_us = {"value": False}

    def preflight() -> Dict[str, Any]:
        tag = expected_sha[:12] + "-" + uuid4().hex[:8]
        client, _ = ops.client()
        try:
            receipt = client.command("checkpoint_runtime", {}, "release-cp-" + tag)
            if receipt.get("status") != "accepted":
                raise ControllerError("CHECKPOINT_REFUSED", str(receipt.get("error"))[:200])
            checkpoint = receipt["result"]
            ops.verify_checkpoint(checkpoint)
        finally:
            client.disconnect()
        # A fresh authenticated identity: the head must still be the checkpoint.
        client, identity_after = ops.client()
        client.disconnect()
        readiness = ops.readiness(expected_sha)
        seq = (checkpoint.get("ledgerPosition") or {}).get("globalSequence")
        log("checkpoint %s at sequence %s; readiness blockers %s"
            % (checkpoint.get("checkpointId"), seq, readiness.get("blockers")))
        # Fail before the stop when anything already disqualifies the release.
        assert_gate(checkpoint, identity_after, readiness,
                    {"headSequence": seq, "pinnedDigest": checkpoint.get("ledgerDigest")},
                    plan_ids)
        old_pid = ops.pid()
        client, _ = ops.client()
        try:
            stop = client.command("shutdown", {}, "release-stop-" + tag)
        finally:
            client.disconnect()
        if stop.get("status") != "accepted":
            raise ControllerError("SHUTDOWN_REFUSED", str(stop.get("error"))[:200])
        stopped_by_us["value"] = True
        ops.wait_stopped(old_pid)
        stopped = stopped_ledger_head(ops.ledger, seq)
        gate = assert_gate(checkpoint, identity_after, readiness, stopped, plan_ids)
        pinned.update(gate)
        log("runtime stopped at sequence %s" % stopped["headSequence"])
        return {"authenticatedRuntimeService": True, "quiescent": True,
                "checkpointVerified": True, "runtimeStopped": True,
                "stateRoot": str(state_dir), **gate}

    activated_at = {"t": 0.0}

    def postcheck() -> Dict[str, Any]:
        activated_at["t"] = time.time()
        proof = postcheck_for(ops, active, expected_sha, pinned["checkpointHeadSequence"],
                              pinned["checkpointChainDigest"], activated_at["t"], plan_ids)
        pinned["proof"] = proof
        return proof

    def quiesce_failed() -> bool:
        # A service that is still booting from the new venv has no socket
        # yet; give it time to come up so it can be stopped through IPC.
        deadline = time.monotonic() + STOP_TIMEOUT_S
        while (not ops.running() and ops.service_process_alive(ops.pid())
               and time.monotonic() < deadline):
            time.sleep(0.5)
        if ops.running():
            pid = ops.pid()
            client, _ = ops.client()
            try:
                client.command("shutdown", {}, "release-abort-" + uuid4().hex[:12])
            finally:
                client.disconnect()
            ops.wait_stopped(pid)
        return not ops.running() and not ops.service_process_alive(ops.pid())

    started = time.time()
    try:
        retained = switch_runtime(active, candidate, backup_root, expected_sha,
                                  preflight, postcheck, quiesce_failed)
    except Exception as exc:  # noqa: BLE001 - every failure restores service
        code = getattr(exc, "code", None) or str(exc).split(":")[0] or type(exc).__name__
        log("release failed: %s" % exc)
        manual = "MANUAL_RECONCILIATION" in str(exc) or "NOT_QUIESCENT" in str(exc)
        restored: Dict[str, Any] = {}
        if stopped_by_us["value"] and not manual:
            try:
                if read_marker(active) != previous_sha:
                    manual = True
                elif pinned:
                    restored = postcheck_for(ops, active, previous_sha,
                                             pinned["checkpointHeadSequence"],
                                             pinned["checkpointChainDigest"], started, plan_ids)
                    log("previous runtime %s is serving again" % previous_sha[:12])
                else:
                    if not ops.running():
                        ops.start(active)
                    restored = {"restarted": True, "sourceSha": read_marker(active)}
                    log("previous runtime restarted without a pinned checkpoint")
            except Exception as restore_exc:  # noqa: BLE001
                manual = True
                restored = {"error": str(restore_exc)[:300]}
        status = ("manual_reconciliation_required" if manual
                  else "rolled_back" if stopped_by_us["value"] else "blocked")
        return {"status": status,
                "reason": code, "detail": str(exc)[:400], "previousSourceSha": previous_sha,
                "restored": restored}
    out = {"status": "released", "sourceSha": expected_sha, "previousSourceSha": previous_sha,
           "retainedPrevious": str(retained), "proof": pinned.get("proof"),
           "checkpointHeadSequence": pinned.get("checkpointHeadSequence")}
    if reconcile_plan:
        # Past this point the switch back is not offered: the close records are
        # written by the new runtime.
        recon = apply_reconcile_plan(ops, reconcile_plan, expected_sha[:12], log)
        out["reconciliation"] = recon
        if not recon["clean"]:
            out["status"] = "released_reconcile_incomplete"
    out["seconds"] = round(time.time() - started, 1)
    return out


def plan(state_dir: Path, candidate: Path, expected_sha: str,
         reconcile_plan: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Read-only: everything the release would check before it stops anything."""
    state_dir = state_dir.resolve(strict=True)
    active = state_dir / "runtime-venv"
    ops = RuntimeOps(state_dir)
    out: Dict[str, Any] = {
        "activeSourceSha": read_marker(active),
        "candidateSourceSha": read_marker(candidate),
        "candidateRecord": verify_wheel_record(candidate),
        "running": ops.running(),
    }
    if out["running"]:
        out["readiness"] = ops.readiness(expected_sha)
    eligible = bool(out.get("readiness", {}).get("eligibleForQuiescence"))
    if reconcile_plan and out["running"]:
        r = out["readiness"]
        ids = frozenset(e["reservationId"] for e in reconcile_plan["reservations"])
        unresolved = frozenset(r.get("unresolvedReservationIds") or [])
        rest = [b for b in r.get("blockers") or [] if b not in PLAN_COVERED_BLOCKERS]
        out["reconcilePlan"] = {"planDigest": reconcile_plan.get("planDigest"),
                                "entries": len(ids), "coversExactly": ids == unresolved,
                                "missing": sorted(unresolved - ids)[:20],
                                "extra": sorted(ids - unresolved)[:20],
                                "otherBlockers": rest}
        eligible = ids == unresolved and not rest
    out["ok"] = (out["candidateSourceSha"] == expected_sha
                 and out["activeSourceSha"] != expected_sha and out["running"] and eligible)
    return out


def isolated_proof(state_dir: Path, candidate: Path, expected_sha: str) -> Dict[str, Any]:
    """Run the whole release on COPIES in a temporary root with a synthetic key.

    Never reads the production ledger or Keychain key. The copied previous
    runtime is started with ``--seed`` so the proof has real events.
    """
    td = Path(tempfile.mkdtemp(prefix="capt-governed-release-", dir="/tmp"))
    env = {"HOME": str(td), "CAPT_STATE_DIR": str(td),
           "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "en_US.UTF-8",
           "CAPT_STATE_KEY_B64": base64.b64encode(b"\x42" * 32).decode("ascii")}
    active = td / "runtime-venv"
    cand = td / "runtime-releases" / candidate.name
    shutil.copytree(state_dir / "runtime-venv", active, symlinks=True)
    shutil.copytree(candidate, cand, symlinks=True)
    ops = RuntimeOps(td, env)
    lines: List[str] = []
    try:
        proc = subprocess.run([str(active / "bin/python"), "-I", "-m", "capt_cli", "--json",
                               "start", "--state-dir", str(td), "--seed"],
                              cwd=str(td), env=env, capture_output=True, text=True, timeout=70)
        if proc.returncode != 0:
            raise ControllerError("ISOLATED_SEED_START_FAILED", proc.stderr[-300:])
        result = release(td, cand, expected_sha, env=env, log=lines.append, ops=ops)
        result["log"] = lines
        result["root"] = str(td)
        return result
    finally:
        try:
            if ops.running():
                client, _ = ops.client()
                try:
                    client.command("shutdown", {}, "isolated-cleanup-" + uuid4().hex[:8])
                finally:
                    client.disconnect()
                ops.wait_stopped(ops.pid())
        except Exception:  # noqa: BLE001
            pass


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("mode", choices=("plan", "isolated-proof", "release"))
    ap.add_argument("--state-dir", default=os.environ.get("CAPT_STATE_DIR", str(Path.home() / ".capt")))
    ap.add_argument("--candidate", required=True)
    ap.add_argument("--source-sha", required=True)
    ap.add_argument("--reconcile-plan", help="JSON findings that close exactly the unresolved reservations")
    args = ap.parse_args(argv)
    state, cand = Path(args.state_dir), Path(args.candidate)
    try:
        recon = load_reconcile_plan(Path(args.reconcile_plan)) if args.reconcile_plan else None
        if args.mode == "plan":
            out = plan(state, cand, args.source_sha, recon)
            print(json.dumps(out, indent=1, sort_keys=True, default=str))
            return 0 if out["ok"] else 3
        if args.mode == "isolated-proof":
            out = isolated_proof(state, cand, args.source_sha)
        else:
            out = release(state, cand, args.source_sha, reconcile_plan=recon)
    except ControllerError as exc:
        print(json.dumps({"status": "blocked", "reason": exc.code, "detail": str(exc)[:400]}))
        return 3
    print(json.dumps(out, indent=1, sort_keys=True, default=str))
    return {"released": 0, "blocked": 3, "rolled_back": 4,
            "released_reconcile_incomplete": 6}.get(out["status"], 5)


if __name__ == "__main__":
    sys.exit(main())
