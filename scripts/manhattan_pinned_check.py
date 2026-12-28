"""Record reproducible check metadata on a clean checkout; not an attestation.

Invoke from the repository root as: python scripts/manhattan_pinned_check.py
-- <command> [args...]. Redirect stdout AND stderr into a fresh log. Commands
are executed without a shell. Do not pass credentials or private inputs.
Before/after Git identity snapshots cannot detect writes to ignored files
or tracked files modified and restored between snapshots.
"""
import datetime
import json
import os
import subprocess
import sys


def git(*args):
    return subprocess.check_output(["git", *args], text=True).strip()


def identity():
    return {
        "commit": git("rev-parse", "HEAD"),
        "tree": git("rev-parse", "HEAD^{tree}"),
        "status": git("status", "--porcelain", "--untracked-files=normal"),
    }


def emit(record):
    print(json.dumps(record, sort_keys=True), flush=True)


def main():
    if len(sys.argv) < 3 or sys.argv[1] != "--":
        raise SystemExit("usage: manhattan_pinned_check.py -- command [args...]")
    if os.path.realpath(os.getcwd()) != os.path.realpath(git("rev-parse", "--show-toplevel")):
        raise SystemExit("run from repository root")
    before = identity()
    emit({
        "kind": "manhattan_check_start_v1", **before,
        "utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "python": subprocess.check_output([sys.executable, "-VV"], text=True).strip(),
        "python_executable": sys.executable,
        "uname": subprocess.check_output(["uname", "-a"], text=True).strip(),
        "argv": sys.argv[2:],
    })
    if before["status"]:
        raise SystemExit("refused dirty checkout")
    try:
        code = subprocess.run(sys.argv[2:], check=False).returncode
    except OSError as exc:
        emit({"kind": "manhattan_check_exec_error_v1", "error": str(exc)})
        return 125
    after = identity()
    emit({
        "kind": "manhattan_check_end_v1", **after,
        "utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "command_exit": code,
        "identity_unchanged": after == before,
    })
    if after != before:
        return 125
    return code if code >= 0 else 128 - code


if __name__ == "__main__":
    sys.exit(main())
