"""Governed release controller: gate logic and the transaction, with a fake
RuntimeService. The real-venv proof is the controller's own isolated-proof
mode, run on macOS against copies (see the module docstring)."""
from __future__ import annotations

import base64
import hashlib
import runpy
import sqlite3
from pathlib import Path

import pytest

SCRIPT = (Path(__file__).resolve().parents[2]
          / "capt_ui/surfaces/desktop_swift/script/governed_runtime_release.py")
MOD = runpy.run_path(str(SCRIPT))
ControllerError = MOD["ControllerError"]
OLD = "a" * 40
NEW = "b" * 40
DIGEST = "sha256:" + "c" * 64


def make_venv(path: Path, sha: str, files: int = 60) -> Path:
    site = path / "lib/python3.14/site-packages"
    pkg = site / "capt_runtime"
    pkg.mkdir(parents=True)
    (path / "bin").mkdir()
    rows = []
    for i in range(files):
        f = pkg / ("m%d.py" % i)
        f.write_text("X = %d  # %s\n" % (i, sha))
        h = base64.urlsafe_b64encode(hashlib.sha256(f.read_bytes()).digest()).rstrip(b"=").decode()
        rows.append("capt_runtime/m%d.py,sha256=%s,%d" % (i, h, f.stat().st_size))
    script = path / "bin/capt"
    script.write_text("#!" + str(path / "bin/python") + "\nimport capt_cli\n")
    h = base64.urlsafe_b64encode(hashlib.sha256(script.read_bytes()).digest()).rstrip(b"=").decode()
    rows.append("../../../bin/capt,sha256=%s,%d" % (h, script.stat().st_size))
    info = site / "capt_solo-0.5.0.dist-info"
    info.mkdir()
    rows.append("capt_solo-0.5.0.dist-info/RECORD,,")
    (info / "RECORD").write_text("\n".join(rows) + "\n")
    (path / "CAPT_SOURCE_HEAD").write_text(sha + "\n")
    return path


def make_ledger(path: Path, head: int) -> None:
    db = sqlite3.connect(path)
    db.execute("create table if not exists events(global_sequence integer, chain_digest text)")
    db.execute("delete from events")
    for seq in range(1, head + 1):
        db.execute("insert into events values(?,?)",
                   (seq, DIGEST if seq == 5 else "sha256:%064d" % seq))
    db.commit()
    db.close()


class FakeClient:
    def __init__(self, ops):
        self.ops = ops

    def command(self, op, payload, key):
        self.ops.calls.append(op)
        if op == "checkpoint_runtime":
            return {"status": "accepted", "result": {
                "checkpointId": "cp-1", "ledgerPosition": {"globalSequence": 5},
                "ledgerDigest": DIGEST, "recoveryState": {"kind": "clean"}}}
        if op == "shutdown":
            if self.ops.write_after_checkpoint:
                make_ledger(self.ops.ledger, 6)
            self.ops.is_up = False
            return {"status": "accepted", "result": {"shutdown": "accepted"}}
        raise AssertionError(op)

    def _query(self, req):
        return {"result": {"checkpoints": [{"integrityVerified": True,
                                            "recoveryState": "clean", "globalSequence": 5}]}}

    def disconnect(self):
        pass


class FakeOps:
    def __init__(self, state: Path, *, blockers=(), write_after_checkpoint=False,
                 stale_process=False):
        self.state = state
        self.ledger = state / "runtime.db"
        make_ledger(self.ledger, 5)
        self.is_up = True
        self.calls = []
        self.started_from = []
        self.blockers = list(blockers)
        self.write_after_checkpoint = write_after_checkpoint
        self.stale_process = stale_process
        self.verify_checkpoint = lambda m: None

    def running(self):
        return self.is_up

    def client(self):
        if not self.is_up:
            raise ControllerError("NOT_RUNNING")
        return FakeClient(self), {"integrity": "ok", "headSequence": 5,
                                  "ledgerChainDigest": DIGEST}

    def readiness(self, sha):
        return {"eligibleForQuiescence": not self.blockers, "blockers": self.blockers,
                "checkpointId": "cp-1", "headSequence": 5}

    def pid(self):
        return 4242

    def service_process_alive(self, pid):
        return self.is_up

    def wait_stopped(self, pid):
        assert not self.is_up

    def start(self, venv):
        self.started_from.append((venv / "CAPT_SOURCE_HEAD").read_text().strip())
        self.is_up = True

    def process_from(self, pid, venv, not_before):
        if self.stale_process and (venv / "CAPT_SOURCE_HEAD").read_text().strip() == NEW:
            raise ControllerError("RUNTIME_PROCESS_PREDATES_ACTIVATION")
        return {"pid": pid}


@pytest.fixture
def state(tmp_path):
    root = tmp_path / "capt"
    root.mkdir()
    make_venv(root / "runtime-venv", OLD)
    make_venv(root / "runtime-releases" / "cand", NEW)
    return root


def test_record_verification_detects_tampering_and_skips_relocated_scripts(tmp_path):
    venv = make_venv(tmp_path / "v", NEW)
    out = MOD["verify_wheel_record"](venv)
    assert out == {"distInfo": "capt_solo-0.5.0.dist-info", "filesVerified": 60, "scriptsSkipped": 1}
    (venv / "bin/capt").write_text("#!/elsewhere/bin/python\n")
    assert MOD["verify_wheel_record"](venv)["filesVerified"] == 60
    (venv / "lib/python3.14/site-packages/capt_runtime/m7.py").write_text("tampered\n")
    with pytest.raises(ControllerError, match="RECORD_DIGEST_MISMATCH"):
        MOD["verify_wheel_record"](venv)


def test_gate_refuses_blockers_and_writes_after_checkpoint():
    cp = {"checkpointId": "cp-1", "ledgerPosition": {"globalSequence": 5},
          "ledgerDigest": DIGEST, "recoveryState": {"kind": "clean"}}
    ident = {"headSequence": 5, "ledgerChainDigest": DIGEST}
    ready = {"eligibleForQuiescence": True, "blockers": [], "checkpointId": "cp-1", "headSequence": 5}
    good = {"headSequence": 5, "pinnedDigest": DIGEST}
    assert MOD["assert_gate"](cp, ident, ready, good) == {
        "checkpointHeadSequence": 5, "checkpointChainDigest": DIGEST}
    with pytest.raises(ControllerError, match="NOT_ELIGIBLE_FOR_QUIESCENCE"):
        MOD["assert_gate"](cp, ident, {**ready, "eligibleForQuiescence": False,
                                       "blockers": ["ACTIVE_EXECUTION"]}, good)
    with pytest.raises(ControllerError, match="LEDGER_WRITTEN_AFTER_CHECKPOINT"):
        MOD["assert_gate"](cp, ident, ready, {**good, "headSequence": 6})
    with pytest.raises(ControllerError, match="LEDGER_MOVED_DURING_CHECKPOINT"):
        MOD["assert_gate"](cp, {**ident, "headSequence": 6}, ready, good)
    with pytest.raises(ControllerError, match="CHECKPOINT_RECOVERY_NOT_CLEAN"):
        MOD["assert_gate"]({**cp, "recoveryState": {"kind": "dirty"}}, ident, ready, good)


@pytest.mark.parametrize("raw,seconds", [("00:07", 7), ("12:34", 754),
                                         ("01:02:03", 3723), ("2-00:00:01", 172801)])
def test_parse_etime(raw, seconds):
    assert MOD["parse_etime"](raw) == seconds


def test_release_switches_and_proves_new_runtime(state):
    ops = FakeOps(state)
    out = MOD["release"](state, state / "runtime-releases/cand", NEW, ops=ops, log=lambda s: None)
    assert out["status"] == "released"
    assert (state / "runtime-venv/CAPT_SOURCE_HEAD").read_text().strip() == NEW
    assert (Path(out["retainedPrevious"]) / "CAPT_SOURCE_HEAD").read_text().strip() == OLD
    assert ops.calls == ["checkpoint_runtime", "shutdown"]
    assert ops.started_from == [NEW]
    assert out["proof"]["record"]["filesVerified"] == 60


def test_blockers_stop_nothing(state):
    ops = FakeOps(state, blockers=["UNRESOLVED_RESERVATIONS"])
    out = MOD["release"](state, state / "runtime-releases/cand", NEW, ops=ops, log=lambda s: None)
    assert out["status"] == "blocked" and out["reason"] == "NOT_ELIGIBLE_FOR_QUIESCENCE"
    assert "shutdown" not in ops.calls and ops.is_up
    assert (state / "runtime-venv/CAPT_SOURCE_HEAD").read_text().strip() == OLD


def test_write_after_checkpoint_restarts_previous_runtime(state):
    ops = FakeOps(state, write_after_checkpoint=True)
    out = MOD["release"](state, state / "runtime-releases/cand", NEW, ops=ops, log=lambda s: None)
    assert out["status"] == "rolled_back" and out["reason"] == "LEDGER_WRITTEN_AFTER_CHECKPOINT"
    assert ops.started_from == [OLD]
    assert (state / "runtime-venv/CAPT_SOURCE_HEAD").read_text().strip() == OLD
    assert (state / "runtime-releases/cand/CAPT_SOURCE_HEAD").read_text().strip() == NEW


def test_failed_postcheck_rolls_back_and_proves_previous_runtime(state):
    ops = FakeOps(state, stale_process=True)
    out = MOD["release"](state, state / "runtime-releases/cand", NEW, ops=ops, log=lambda s: None)
    assert out["status"] == "rolled_back"
    assert ops.started_from == [NEW, OLD]
    assert ops.calls.count("shutdown") == 2
    assert out["restored"]["sourceSha"] == OLD
    assert (state / "runtime-venv/CAPT_SOURCE_HEAD").read_text().strip() == OLD
    assert (state / "runtime-releases/cand/CAPT_SOURCE_HEAD").read_text().strip() == NEW


# -- releases that carry unresolved reservations over under a human plan ------

IDS = ["res-a", "res-b", "res-c"]
EV = "sha256:" + "e" * 64


class ReconClient(FakeClient):
    def command(self, op, payload, key):
        ops = self.ops
        if op == "reconcile_reservation":
            ops.calls.append(op)
            ops.recon_keys.append(key)
            if payload["reservationId"] in ops.refuse:
                return {"status": "rejected", "detail": "reservation moved"}
            ops.unresolved.discard(payload["reservationId"])
            return {"status": "accepted", "result": {}}
        if op == "checkpoint_runtime":
            ops.calls.append(op)
            rec = ({"kind": "clean"} if not ops.unresolved else
                   {"kind": "awaiting_reconciliation", "openReservationIds": sorted(ops.unresolved)})
            return {"status": "accepted", "result": {
                "checkpointId": "cp-%d" % ops.calls.count(op), "ledgerPosition": {"globalSequence": 5},
                "ledgerDigest": DIGEST, "recoveryState": rec}}
        return super().command(op, payload, key)

    def _query(self, req):
        kind = "clean" if not self.ops.unresolved else "awaiting_reconciliation"
        return {"result": {"checkpoints": [{"integrityVerified": True, "recoveryState": kind,
                                            "openReservations": sorted(self.ops.unresolved),
                                            "globalSequence": 5}]}}


class ReconOps(FakeOps):
    def __init__(self, state, *, extra_blockers=(), refuse=(), **kw):
        super().__init__(state, **kw)
        self.unresolved = set(IDS)
        self.extra_blockers = list(extra_blockers)
        self.refuse = set(refuse)
        self.recon_keys = []

    def client(self):
        if not self.is_up:
            raise ControllerError("NOT_RUNNING")
        return ReconClient(self), {"integrity": "ok", "headSequence": 5, "ledgerChainDigest": DIGEST}

    def readiness(self, sha):
        blockers = self.extra_blockers + (
            ["CHECKPOINT_RECOVERY_NOT_CLEAN", "UNRESOLVED_RESERVATIONS"] if self.unresolved else [])
        return {"eligibleForQuiescence": not blockers, "blockers": blockers,
                "checkpointId": "cp-1", "headSequence": 5,
                "unresolvedReservationIds": sorted(self.unresolved)}


def recon_plan(ids=IDS):
    return {"reservations": [{"grantId": "g-" + i, "reservationId": i,
                              "priorState": "awaiting_reconciliation",
                              "disposition": "no_external_effect",
                              "reason": "Reviewed by Capt.", "evidenceDigest": EV} for i in ids]}


def test_plan_covering_exactly_releases_then_reconciles(state):
    ops = ReconOps(state)
    out = MOD["release"](state, state / "runtime-releases/cand", NEW, ops=ops,
                         log=lambda s: None, reconcile_plan=recon_plan())
    assert out["status"] == "released", out
    assert ops.calls == ["checkpoint_runtime", "shutdown"] + ["reconcile_reservation"] * 3 + [
        "checkpoint_runtime"]
    assert ops.started_from == [NEW]
    assert out["reconciliation"]["applied"] == 3 and out["reconciliation"]["clean"]
    # Keys come from the plan, so a rerun replays instead of acting twice.
    assert len(set(ops.recon_keys)) == 3 and all(k.startswith("release-recon-" + NEW[:12]) for k in ops.recon_keys)


@pytest.mark.parametrize("ids", [IDS[:2], IDS + ["res-z"]])
def test_plan_that_does_not_match_stops_nothing(state, ids):
    ops = ReconOps(state)
    out = MOD["release"](state, state / "runtime-releases/cand", NEW, ops=ops,
                         log=lambda s: None, reconcile_plan=recon_plan(ids))
    assert out["status"] == "blocked" and out["reason"] in (
        "RECONCILIATION_PLAN_MISMATCH", "CHECKPOINT_RECOVERY_NOT_CLEAN"), out
    assert "shutdown" not in ops.calls and ops.is_up
    assert (state / "runtime-venv/CAPT_SOURCE_HEAD").read_text().strip() == OLD


def test_plan_does_not_answer_other_blockers(state):
    ops = ReconOps(state, extra_blockers=["ACTIVE_EXECUTION"])
    out = MOD["release"](state, state / "runtime-releases/cand", NEW, ops=ops,
                         log=lambda s: None, reconcile_plan=recon_plan())
    assert out["status"] == "blocked" and out["reason"] == "NOT_ELIGIBLE_FOR_QUIESCENCE"
    assert "ACTIVE_EXECUTION" in out["detail"] and "shutdown" not in ops.calls


def test_no_plan_still_blocks_on_unresolved(state):
    ops = ReconOps(state)
    out = MOD["release"](state, state / "runtime-releases/cand", NEW, ops=ops, log=lambda s: None)
    assert out["status"] == "blocked" and out["reason"] == "CHECKPOINT_RECOVERY_NOT_CLEAN"
    assert "shutdown" not in ops.calls


def test_failed_postcheck_rolls_back_before_any_reconcile(state):
    ops = ReconOps(state, stale_process=True)
    out = MOD["release"](state, state / "runtime-releases/cand", NEW, ops=ops,
                         log=lambda s: None, reconcile_plan=recon_plan())
    assert out["status"] == "rolled_back"
    assert "reconcile_reservation" not in ops.calls and ops.unresolved == set(IDS)
    assert (state / "runtime-venv/CAPT_SOURCE_HEAD").read_text().strip() == OLD


def test_refused_finding_reports_incomplete_without_rollback(state):
    ops = ReconOps(state, refuse={"res-b"})
    out = MOD["release"](state, state / "runtime-releases/cand", NEW, ops=ops,
                         log=lambda s: None, reconcile_plan=recon_plan())
    assert out["status"] == "released_reconcile_incomplete"
    rec = out["reconciliation"]
    assert rec["applied"] == 2 and rec["refused"][0]["reservationId"] == "res-b" and not rec["clean"]
    assert (state / "runtime-venv/CAPT_SOURCE_HEAD").read_text().strip() == NEW


def test_gate_accepts_awaiting_state_only_when_plan_matches():
    cp = {"checkpointId": "cp-1", "ledgerPosition": {"globalSequence": 5}, "ledgerDigest": DIGEST,
          "recoveryState": {"kind": "awaiting_reconciliation", "openReservationIds": IDS}}
    ident = {"headSequence": 5, "ledgerChainDigest": DIGEST}
    ready = {"eligibleForQuiescence": False, "checkpointId": "cp-1", "headSequence": 5,
             "blockers": ["CHECKPOINT_RECOVERY_NOT_CLEAN", "UNRESOLVED_RESERVATIONS"],
             "unresolvedReservationIds": IDS}
    good = {"headSequence": 5, "pinnedDigest": DIGEST}
    assert MOD["assert_gate"](cp, ident, ready, good, frozenset(IDS))["checkpointHeadSequence"] == 5
    with pytest.raises(ControllerError, match="CHECKPOINT_RECOVERY_NOT_CLEAN"):
        MOD["assert_gate"](cp, ident, ready, good)
    with pytest.raises(ControllerError, match="CHECKPOINT_RECOVERY_NOT_CLEAN"):
        MOD["assert_gate"](cp, ident, ready, good, frozenset(IDS[:2]))
    with pytest.raises(ControllerError, match="CHECKPOINT_RECOVERY_NOT_CLEAN"):
        MOD["assert_gate"]({**cp, "recoveryState": {"kind": "degraded"}}, ident, ready, good,
                           frozenset(IDS))


@pytest.mark.parametrize("mutate,code", [
    (lambda p: p["reservations"].append(dict(p["reservations"][0])), "duplicate"),
    (lambda p: p["reservations"][0].update(disposition="retry"), "res-a"),
    (lambda p: p["reservations"][0].update(priorState="finalized"), "res-a"),
    (lambda p: p["reservations"][0].update(evidenceDigest="nope"), "res-a"),
    (lambda p: p["reservations"][0].update(extra=1), "entry fields"),
    (lambda p: p.update(reservations=[]), "reservations list missing"),
])
def test_plan_file_is_validated(tmp_path, mutate, code):
    import json
    p = recon_plan()
    mutate(p)
    f = tmp_path / "plan.json"
    f.write_text(json.dumps(p))
    with pytest.raises(ControllerError, match="RECONCILIATION_PLAN_INVALID") as err:
        MOD["load_reconcile_plan"](f)
    assert code in str(err.value)


def test_plan_file_digest_is_recorded(tmp_path):
    import json
    f = tmp_path / "plan.json"
    f.write_text(json.dumps(recon_plan()))
    plan = MOD["load_reconcile_plan"](f)
    assert plan["planDigest"] == "sha256:" + hashlib.sha256(f.read_bytes()).hexdigest()
