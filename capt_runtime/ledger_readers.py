"""Durable reader requirements for a CAPT ledger (council P1-5, 2026-12-12).

A ledger records which durable-state features its writers relied on. A reader
that does not support every recorded feature must refuse to open the ledger
instead of silently ignoring state it cannot interpret (for example a reader
that ignores ``targetIdentity`` would grant and run an approval after the
target directory was replaced).

Readers older than this module (tree b7f0ac4e and earlier) do not perform
this check and cannot be made to; ``check_reader`` is the pre-rollback gate
for them: a reader tree without this module supports no features and is
refused for any ledger that records one.

    python3 -m capt_runtime.ledger_readers check --ledger PATH --reader-tree TREE   (from this checkout)
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Iterable, List, Sequence

# Features this reader understands AND writes. Append-only: never remove one.
SUPPORTED_READER_FEATURES: Sequence[str] = (
    # PromptProposalSnapshot.targetIdentity (canonical path + device/inode),
    # approvalBinding.targetIdentityDigest, revalidated at approval/execution.
    "prompt_proposal.targetIdentity/1",
)

TABLE_SQL = (
    "CREATE TABLE IF NOT EXISTS reader_requirements ("
    " feature TEXT PRIMARY KEY, recorded_at TEXT NOT NULL)"
)


class LedgerReaderTooOld(RuntimeError):
    def __init__(self, missing: Iterable[str]) -> None:
        self.missing = sorted(missing)
        super().__init__("CAPT_LEDGER_REQUIRES_NEWER_READER: unsupported durable features %s"
                         % ", ".join(self.missing))


def recorded_features(conn: sqlite3.Connection) -> List[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='reader_requirements'").fetchall()
    if not rows:
        return []
    return sorted(str(r[0]) for r in conn.execute("SELECT feature FROM reader_requirements"))


def enforce_and_record(conn: sqlite3.Connection, now: str) -> None:
    """Refuse a ledger needing features this reader lacks; then record ours."""
    conn.execute(TABLE_SQL)
    missing = set(recorded_features(conn)) - set(SUPPORTED_READER_FEATURES)
    if missing:
        raise LedgerReaderTooOld(missing)
    for feature in SUPPORTED_READER_FEATURES:
        conn.execute("INSERT OR IGNORE INTO reader_requirements (feature, recorded_at) VALUES (?, ?)",
                     (feature, now))


def reader_tree_features(tree: Path) -> List[str]:
    """Features a candidate reader tree supports (none if it predates this module)."""
    module = tree / "capt_runtime" / "ledger_readers.py"
    if not module.is_file():
        return []
    code = ("import json,runpy,sys; ns=runpy.run_path(sys.argv[1]); "
            "print(json.dumps(list(ns['SUPPORTED_READER_FEATURES'])))")
    out = subprocess.run([sys.executable, "-I", "-c", code, str(module)], capture_output=True, text=True, check=True)
    return list(json.loads(out.stdout))


def check_reader(ledger: Path, tree: Path) -> dict:
    conn = sqlite3.connect("file:%s?mode=ro" % ledger, uri=True)
    try:
        required = recorded_features(conn)
    finally:
        conn.close()
    supported = reader_tree_features(tree)
    missing = sorted(set(required) - set(supported))
    return {"ledger": str(ledger), "readerTree": str(tree), "required": required,
            "supported": supported, "missing": missing, "safe": not missing}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="ledger_readers")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check", help="may READER_TREE safely open LEDGER? (read-only)")
    c.add_argument("--ledger", type=Path, required=True)
    c.add_argument("--reader-tree", type=Path, required=True)
    args = ap.parse_args(argv)
    result = check_reader(args.ledger, args.reader_tree)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["safe"] else 3


if __name__ == "__main__":
    sys.exit(main())
