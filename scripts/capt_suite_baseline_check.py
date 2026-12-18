#!/usr/bin/env python3
"""BM-C010 — Core suite baseline as a runnable check (Phase 4, 2026-11-27).

Runs the full CAPT_core suite with the three baseline settings the audit
verified (see bmc010_suite_baseline.md) and compares the result against the
known-failure list. Exit 0 only if every failure is a KNOWN failure; any
new failure exits 1.

The three settings (all required — each was verified by a run):
  1. `ulimit -n 8192` — the governed Node's launchd fd limit is 256;
     without this the run collapses with ~1,872 errors.
  2. `TMPDIR=/tmp` — macOS ~104-char AF_UNIX socket-path limit vs pytest's
     long tmpdir paths; without this ~13 socket-bind failures appear.
  3. The suite's default markers/deselections (16 deselected) are left as
     the repo defines them.

Usage (on the Mac, from /Users/knowurknot/CAPT_core):
    ulimit -n 8192; TMPDIR=/tmp .venv/bin/python -m pytest tests/ -q --tb=line -rf -p no:cacheprovider  # the raw command
    python3 bmc010_suite_baseline_check.py [--pytest-args ...]  # this check (runs the suite, then judges it)

Known failures (2026-11-27, Phase 4 run: 5 failed, 2681 passed, 46 skipped,
16 deselected in 127.51s — op bm-p4-suite-001, branch 3edbca0e):

  LONG-STANDING (diagnosed in the audit, bmc010_suite_baseline.md):
  - tests/capt_runtime/test_contracts.py::test_cross_language_fixture_parity
    (tsc not on the governed Node's PATH; plane setting, Kirk's call)
  - tests/capt_runtime/test_hermes_driver.py::test_timeout_budget_fails_closed
    (BM-C013; diagnosed 2026-11-27 in bmc013_diagnosis_2026-11-27.md:
    safe mode reads no profile default, driver must pass --model explicitly)

  PENDING-DECISION (NOT regressions — tests pin the pre-fix semantics that
  the APPROVED BM-C003 remedy changes; see the receipt BM-C003-TESTS):
  - tests/capt_runtime/test_read_projections.py::test_approved_then_window_passed_reads_approved_but_is_derived_stale
  - tests/capt_runtime/test_read_projections.py::test_lazy_expiry_refuses_to_approve_a_past_due_request
  - tests/capt_runtime/test_read_projections.py::test_future_dated_approval_is_not_stale_and_filters_work
    Each asserts awaitingDecision/awaitingConsumption True for an EXPIRED
    row. BM-C003 (approved) specifies False for expired rows. Bisect
    verified: 10/10 pass on the pre-patch base 0e7fad80, 3 fail on the
    patched branch — the remedy, not a regression. Updating these three
    tests to the approved semantics is a milestone-merge decision
    (Kirk/Syn review); this check reports them distinctly until then.
    Do NOT "fix" them by weakening the remedy or by editing the tests
    without that decision recorded.

Baseline history:
  - 2026-11-26 (audit run 003, pre-#253 checkout e4f72d4d):
    2 failed, 2544 passed, 28 skipped, 16 deselected in 114.97s.
  - 2026-11-27 (Phase 4 run, branch 3edbca0e: Fix 1 + BM-C003 + BM-C014 +
    PRs #205/#254/#255/#207): 5 failed, 2681 passed, 46 skipped,
    16 deselected in 127.51s. Passes +137 (the PRs' new tests); skips +18
    (16 node-e2e root-gated + Docker/Keychain-gated PR tests).
"""
import re
import subprocess
import sys

KNOWN_LONG_STANDING = {
    "tests/capt_runtime/test_contracts.py::test_cross_language_fixture_parity",
    "tests/capt_runtime/test_hermes_driver.py::test_timeout_budget_fails_closed",
}

KNOWN_PENDING_DECISION = {
    "tests/capt_runtime/test_read_projections.py::test_approved_then_window_passed_reads_approved_but_is_derived_stale",
    "tests/capt_runtime/test_read_projections.py::test_lazy_expiry_refuses_to_approve_a_past_due_request",
    "tests/capt_runtime/test_read_projections.py::test_future_dated_approval_is_not_stale_and_filters_work",
}

KNOWN = KNOWN_LONG_STANDING | KNOWN_PENDING_DECISION

SUMMARY_RE = re.compile(
    r"^(?:(\d+) failed, )?(\d+) passed(?:, (\d+) skipped)?(?:, (\d+) deselected)?.*in ([\d.]+)s"
)


def main(argv) -> int:
    cmd = [
        sys.executable, "-m", "pytest", "tests/", "-q", "--tb=line",
        "-rf", "-p", "no:cacheprovider",
    ] + argv[1:]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    out = proc.stdout + proc.stderr
    failed = sorted(set(re.findall(r"^FAILED (\S+)", out, re.M)))
    summary = None
    for line in reversed(out.splitlines()):
        m = SUMMARY_RE.match(line.strip())
        if m:
            summary = line.strip()
            break
    print(summary or "(no summary line parsed)")
    print(f"failed tests: {len(failed)}")
    unknown = [f for f in failed if f not in KNOWN]
    pending = [f for f in failed if f in KNOWN_PENDING_DECISION]
    standing = [f for f in failed if f in KNOWN_LONG_STANDING]
    for f in standing:
        print(f"  KNOWN (long-standing): {f}")
    for f in pending:
        print(f"  KNOWN (pending merge decision): {f}")
    for f in unknown:
        print(f"  NEW FAILURE: {f}")
    if unknown:
        print("BASELINE CHECK: FAIL — new failures above (not in the known list).")
        return 1
    if pending:
        print("BASELINE CHECK: PASS with pending-decision items — "
              "the 3 read_projections failures are the approved BM-C003 "
              "semantics change, awaiting the merge decision. Do not treat "
              "them as green.")
        return 0
    print("BASELINE CHECK: PASS (only long-standing known failures).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
