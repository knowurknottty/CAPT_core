"""Drive CAPTPassLiveRuntimeTests (native Swift client) against a REAL daemon.

Usage (macOS, from the repository root):
    python3 -m tests.capt_runtime.swift_pass_probe \
        --package capt_ui/surfaces/desktop_swift --out /tmp/capt-swift-pass-probe

Starts an isolated runtime daemon (temporary state root, fixed at-rest key,
scripted loopback compiler: no model, no network), then runs the five Swift
phases with a daemon restart between phases 1 and 2. Asserts that phase 2
(restore after restart) and phase 5 (alias target root) made no compiler call
and phase 4 (normal mode) made no FORGE/SIGMA call. Writes receipts to --out.

--serve keeps an isolated scripted daemon running for a manual walkthrough of
the native app: it prints a CAPT_STATE_DIR containing runtime.sock,
runtime.token and the runtime-venv/bin operator launchers the app needs, plus
the exact launch line, then waits for Ctrl-C. Nothing is installed.

--swift lets a non-macOS harness substitute its own `swift test` package
(see the Linux verification harness); the Swift test sources are the same.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from tests.capt_runtime.pass_daemon import MODEL, PROVIDER, PassDaemon
from tests.test_pass_operator_controls import _Router

PHASES = (
    ("1", "testPhase1CompileQuestionEarlyToggleAndWrongID"),
    ("2", "testPhase2RestoreAfterRestartIsReadOnly"),
    ("3", "testPhase3AnswerStaleRevisionToggleReadyAndRefusal"),
    ("4", "testPhase4NormalProposalCannotPivotToEngineering"),
    ("5", "testPhase5AliasTargetRootIsRefusedBeforeCompilerAsRuntimeRefusal"),
    # Council P0-3: native approval -> disposable daemon -> independent recorder.
    ("6", "testPhase6SelectionBBindsAndClarificationIsInterrupted"),
    ("7", "testPhase7RestartWithChangedDefaultRestoresBAndQuestionReadOnly"),
    ("8", "testPhase8NegativeBranchRefusedThenValidBranchRunsOnce"),
    ("9", "testPhase9NormalIntentOnlyControlRunsOnceWithoutEngineering"),
    ("10", "testPhase10RetargetAndRevisionChangeRecordZero"),
)
# Executions the independent recorder must see in each phase (exactly).
EXPECTED_EXECUTIONS = {"8": 1, "9": 1}
RESTART_BEFORE = ("2", "7")


def _witness(daemon: PassDaemon, state_file: Path, out: Path, approval_key: str, objective_key: str,
             proposal_key: str, expect_total: int) -> dict:
    """Run the independent verifier on the recorder's bytes vs ledger state."""
    from desktop.desktop_runtime_client import RuntimeClient
    probe = json.loads(state_file.read_text())
    c = RuntimeClient(str(daemon.sock), str(daemon.token))
    c.connect()
    try:
        binding = c.get_state("human_approval-" + probe[approval_key])["scope"]["approvalBinding"]
        proposal = c.get_state("prompt_proposal-" + probe[proposal_key])
    finally:
        c.disconnect()
    ws = out / ("witness-%s.json" % approval_key)
    ws.write_text(json.dumps({"approvalBinding": binding, "proposal": proposal,
                              "objective": probe[objective_key]}, indent=2, sort_keys=True))
    proc = subprocess.run([sys.executable, "-I", str(Path(__file__).with_name("exec_witness_verify.py")),
                           str(daemon.recorder_out), str(ws), "--expect-executions", str(expect_total)],
                          capture_output=True, text=True)
    (out / ("witness-%s-report.json" % approval_key)).write_text(proc.stdout)
    report = json.loads(proc.stdout) if proc.stdout.strip() else {"ok": False, "error": proc.stderr}
    return {"ok": proc.returncode == 0 and report.get("ok", False), "envelope": report.get("envelope"),
            "sdr": report.get("sdr"), "failed": [c["check"] for c in report.get("checks", []) if not c["ok"]]}


def _run_phase(args, daemon: PassDaemon, phase: str, method: str, state: Path, out: Path) -> dict:
    env = dict(os.environ,
               CAPT_PASS_PROBE_PHASE=phase, CAPT_PASS_PROBE_SOCKET=str(daemon.sock),
               CAPT_PASS_PROBE_TOKEN=str(daemon.token), CAPT_PASS_PROBE_TARGET=str(daemon.target),
               CAPT_PASS_PROBE_PROVIDER=PROVIDER, CAPT_PASS_PROBE_MODEL=MODEL,
               CAPT_PASS_PROBE_STATE=str(state))
    cmd = [args.swift, "test", "--package-path", str(args.package),
           "--filter", "CAPTPassLiveRuntimeTests/" + method]
    started = time.monotonic()
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=args.timeout)
    elapsed = round(time.monotonic() - started, 2)
    log = proc.stdout + proc.stderr
    (out / ("phase%s.log" % phase)).write_text(log)
    passed = (proc.returncode == 0 and ("Test Case '-[CAPTCoreDesktopTests.CAPTPassLiveRuntimeTests %s]' passed" % method in log
                                        or "CAPTPassLiveRuntimeTests.%s' passed" % method in log))
    skipped = "skipped" in log and method in log and not passed
    return {"phase": phase, "test": method, "returncode": proc.returncode, "passed": passed,
            "skipped": skipped, "seconds": elapsed}


REPO = Path(__file__).resolve().parents[2]

# The native app reaches the runtime through the operator CLIs it looks for
# under <CAPT_STATE_DIR>/runtime-venv/bin (CAPTRuntimeProfile). Without them
# the app shows "CAPT operator CLI missing" and nothing can run.
OPERATOR_SHIMS = (("capt-ui", "capt_ui.operator.cli"), ("capt", "capt_cli"))


def write_operator_shims(state_dir: Path, daemon_env: dict) -> list:
    """Write scratch launchers that run THIS checkout against the scratch daemon.

    They pin the daemon's scratch HOME and at-rest key, so a CLI started by the
    app can never fall back to the login Keychain or the operator's real state.
    Nothing is installed: the files live inside the temporary state directory.
    """
    import shlex
    bin_dir = state_dir / "runtime-venv" / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for name, module in OPERATOR_SHIMS:
        path = bin_dir / name
        path.write_text(
            "#!/bin/sh\n"
            "# Scratch launcher written by swift_pass_probe --serve; runs the candidate checkout.\n"
            "unset PYTHONUNBUFFERED\n"
            "export HOME=%s CAPT_STATE_KEY_B64=%s PYTHONPATH=%s NO_PROXY=127.0.0.1,localhost\n"
            "exec %s -m %s \"$@\"\n" % (
                shlex.quote(daemon_env["HOME"]), shlex.quote(daemon_env["CAPT_STATE_KEY_B64"]),
                shlex.quote(str(REPO)), shlex.quote(sys.executable), module))
        path.chmod(0o700)
        written.append(path)
    return written


def _serve() -> int:
    import base64
    root = Path(tempfile.mkdtemp(prefix="capt-swift-pass-ui-")).resolve()  # canonical: macOS /var is an alias
    daemon = PassDaemon(root, _Router(), recorder=True)
    daemon.start()
    state_dir = daemon.token.parent
    (root / "serve.json").write_text(json.dumps({
        "sock": str(daemon.sock), "token": str(daemon.token), "recorder": str(daemon.recorder_out)}))
    (state_dir / "runtime.sock").symlink_to(daemon.sock)
    (state_dir / "runtime.token").symlink_to(daemon.token)
    write_operator_shims(state_dir, daemon.env)
    session_key = root / "native-session-key.b64"
    session_key.write_text(base64.b64encode(os.urandom(32)).decode())
    session_key.chmod(0o600)
    print("Isolated scripted CAPT runtime (no model, no network).")
    print("export CAPT_STATE_DIR=%s" % state_dir)
    print("target root: %s" % daemon.target)
    print("provider/model: %s / %s" % (PROVIDER, MODEL))
    print("launch the native app (scratch session key, so the login Keychain is not used):")
    print("  CAPT_STATE_DIR=%s CAPT_NATIVE_SESSION_KEY_B64=$(cat %s) \\" % (state_dir, session_key))
    print("    capt_ui/surfaces/desktop_swift/.build/debug/CAPTNativeMac")
    print("then: set TARGET ROOT to the target root above before the first send; the first")
    print("send binds the root shown (labelled DEFAULT when unchanged) and the runtime refuses")
    print("a root it cannot resolve canonically.")
    print("independent executor recorder: %s" % daemon.recorder_out)
    print("after approving and running in the app, verify the bytes the executor received:")
    print("  python3 -m tests.capt_runtime.swift_pass_probe --witness %s --approval-id latest" % root)
    print("prompts: 'make my app remember stuff after i close it' (question UQ-1-1),")
    print("         'Implement the app and write a deployment template report' (refused)")
    sys.stdout.flush()
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        daemon.close()
    return 0


def native_witness(serve_root: Path, approval_id: str, expect_total=None, objective_file=None) -> dict:
    """Verify, against a running --serve daemon, the bytes its executor received for an approval.

    For a native-app approval: the app approves and runs; this reads the approval
    binding and proposal from the ledger, and the recorder's received bytes, and runs
    the independent verifier. The objective is the approved prompt text: the
    proposal's upgrade or original prompt by the binding's selectedPromptKind, or an
    operator-supplied file for an edited prompt. Nothing is regenerated from
    expectations; a mismatch fails.
    """
    from desktop.desktop_runtime_client import RuntimeClient
    info = json.loads((serve_root / "serve.json").read_text())
    c = RuntimeClient(info["sock"], info["token"])
    c.connect()
    try:
        if approval_id == "latest":
            # The prompt approval whose most recent event is newest in the ledger.
            best = None
            for agg in c.list_aggregates():
                if agg.get("kind") != "human_approval":
                    continue
                if not (c.get_state(agg["streamId"]).get("scope") or {}).get("approvalBinding"):
                    continue
                seq = max(int(e["globalSequence"]) for e in c.get_stream_events(agg["streamId"]))
                if best is None or seq > best[0]:
                    best = (seq, agg["streamId"][len("human_approval-"):])
            if best is None:
                raise SystemExit("no prompt approval in this runtime yet")
            approval_id = best[1]
        binding = c.get_state("human_approval-" + approval_id)["scope"]["approvalBinding"]
        proposal = c.get_state("prompt_proposal-" + binding["proposalId"])
    finally:
        c.disconnect()
    if objective_file:
        objective = Path(objective_file).read_text()
    else:
        kind = binding.get("selectedPromptKind")
        objective = {"upgrade": proposal.get("proposedPrompt"), "original": proposal.get("originalPrompt")}.get(kind)
        if objective is None:
            raise SystemExit("selectedPromptKind %r needs --objective-file with the exact approved text" % kind)
    ws = serve_root / ("witness-%s.json" % approval_id)
    ws.write_text(json.dumps({"approvalBinding": binding, "proposal": proposal, "objective": objective},
                             indent=2, sort_keys=True))
    cmd = [sys.executable, "-I", str(Path(__file__).with_name("exec_witness_verify.py")), info["recorder"], str(ws)]
    if expect_total is not None:
        cmd += ["--expect-executions", str(expect_total)]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    (serve_root / ("witness-%s-report.json" % approval_id)).write_text(proc.stdout)
    report = json.loads(proc.stdout) if proc.stdout.strip() else {"ok": False, "error": proc.stderr}
    report["ok"] = proc.returncode == 0 and report.get("ok", False)
    report["approvalId"] = approval_id
    return report


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--package", type=Path, default=Path("capt_ui/surfaces/desktop_swift"))
    parser.add_argument("--swift", default="swift")
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--timeout", type=int, default=1200)
    parser.add_argument("--serve", action="store_true")
    parser.add_argument("--witness", type=Path, default=None, help="a --serve root to verify")
    parser.add_argument("--approval-id", default=None)
    parser.add_argument("--expect-executions", type=int, default=None)
    parser.add_argument("--objective-file", default=None)
    args = parser.parse_args(argv)
    if args.serve:
        return _serve()
    if args.witness:
        if not args.approval_id:
            parser.error("--witness needs --approval-id")
        report = native_witness(args.witness, args.approval_id, args.expect_executions, args.objective_file)
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0 if report["ok"] else 1
    args.package = args.package.resolve()
    out = (args.out or Path(tempfile.mkdtemp(prefix="capt-swift-pass-probe-"))).resolve()
    out.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="capt-swift-pass-daemon-")).resolve()  # canonical: macOS /var is an alias
    state = root / "probe-state.json"
    daemon = PassDaemon(root, _Router(), recorder=True)
    receipts = []
    ok = True
    daemon.start()
    try:
        for phase, method in PHASES:
            if phase in RESTART_BEFORE:
                daemon.stop()
                daemon.start()
            calls_before = list(daemon.compiler_calls())
            recorded_before = len(daemon.recorded())
            execs_before = len(daemon.executions())
            receipt = _run_phase(args, daemon, phase, method, state, out)
            new_calls = daemon.compiler_calls()[len(calls_before):]
            receipt["compilerCalls"] = len(new_calls)
            receipt["engineeringCalls"] = sum(1 for c in new_calls if c[0] in ("FORGE", "SIGMA"))
            receipt["recorderEntries"] = len(daemon.recorded()) - recorded_before
            receipt["recordedExecutions"] = len(daemon.executions()) - execs_before
            want = EXPECTED_EXECUTIONS.get(phase, 0)
            if receipt["passed"] and receipt["recordedExecutions"] != want:
                receipt["passed"] = False
                receipt["failure"] = "recorder saw %d execution(s), expected exactly %d" % (
                    receipt["recordedExecutions"], want)
            if phase == "7" and (receipt["compilerCalls"] or receipt["recorderEntries"]):
                receipt["passed"] = False
                receipt["failure"] = "restore after restart was not read-only"
            if phase == "9" and receipt["engineeringCalls"] != 0:
                receipt["passed"] = False
                receipt["failure"] = "normal-mode control reached FORGE/SIGMA"
            if receipt["passed"] and phase == "8":
                receipt["witness"] = _witness(daemon, state, out, "positiveApprovalId", "positiveObjective",
                                              "positiveProposalId", len(daemon.executions()))
                receipt["passed"] = receipt["witness"]["ok"]
            if receipt["passed"] and phase == "9":
                receipt["witness"] = _witness(daemon, state, out, "normalApprovalId", "normalObjective",
                                              "normalWitnessProposalId", len(daemon.executions()))
                receipt["passed"] = receipt["witness"]["ok"]
            if phase == "4" and receipt["engineeringCalls"] != 0:
                receipt["passed"] = False
                receipt["failure"] = "normal-mode proposal reached FORGE/SIGMA"
            if phase == "5" and receipt["compilerCalls"] != 0:
                receipt["passed"] = False
                receipt["failure"] = "alias target root reached the compiler"
            if phase == "2" and receipt["compilerCalls"] != 0:
                receipt["passed"] = False
                receipt["failure"] = "restore after restart dispatched a compiler call"
            receipts.append(receipt)
            ok = ok and receipt["passed"]
            if not receipt["passed"]:
                break
    finally:
        daemon.close()
    summary = {"ok": ok, "phases": receipts,
               "probeState": json.loads(state.read_text()) if state.exists() else None,
               "totalCompilerCalls": sum(r["compilerCalls"] for r in receipts)}
    (out / "receipts.json").write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n")
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
