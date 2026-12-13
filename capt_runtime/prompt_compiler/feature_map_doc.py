"""Check, pin, render and (opt-in) verify a versioned human feature map.

The human map lives in ``docs/feature-map/*.featuremap.json`` and uses the same
``capt.featuremap/1`` schema and ``capt.evidence/1`` ontology as the per-proposal
projection, plus three things a hand-written map needs:

* ``mapVersion``: semantic version of the map, bumped by people;
* repository sources carry ``path`` (+ optional ``symbol``) and a pinned
  ``sha256``. ``check`` fails when the file changed and the pin did not
  (``E-DOC-PIN-STALE``) so the map cannot silently describe old code;
* verifications carry a pytest node id command. ``check`` proves the test file
  and function exist; only ``verify`` runs them.

``verify`` never edits the committed map. It writes receipts plus a derived map
(VER -> verified, OBL -> met) into a directory the caller names, and only for a
command whose receipt shows exit 0. A verified claim therefore always has a
receipt, and a stale receipt cannot be committed as a fact.

Usage::

    python3 -m capt_runtime.prompt_compiler.feature_map_doc check  MAP [--root R]
    python3 -m capt_runtime.prompt_compiler.feature_map_doc pin    MAP [--root R]
    python3 -m capt_runtime.prompt_compiler.feature_map_doc render MAP [--root R]
    python3 -m capt_runtime.prompt_compiler.feature_map_doc verify MAP --out DIR [--root R] [--only VER-ID ...]
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .evidence_ontology import validate_feature_map
from .feature_map import render_feature_map_markdown

_SEMVER = re.compile(r"^\d+\.\d+\.\d+$")
_RUNNERS: Tuple[Tuple[str, ...], ...] = (("python3", "-m", "pytest"), ("python", "-m", "pytest"))
_NODEID = re.compile(r"^(?P<path>[A-Za-z0-9_./-]+\.py)(?:::(?P<func>[A-Za-z_][A-Za-z0-9_]*))?$")
_VERIFY_TIMEOUT_S = 900


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _repo_path(root: Path, rel: str) -> Optional[Path]:
    """Resolve a map path inside the repo; refuse absolute, traversal or symlink escapes."""
    if not rel or rel.startswith("/") or "\\" in rel or any(p in ("", ".", "..") for p in rel.split("/")):
        return None
    candidate = root / rel
    try:
        resolved = candidate.resolve(strict=True)
    except OSError:
        return None
    if resolved != candidate or root not in resolved.parents or not resolved.is_file():
        return None
    return resolved


def _command_argv(command: str) -> Optional[List[str]]:
    """Only pytest node ids are runnable from a map: no shell, no other programs."""
    try:
        argv = shlex.split(command)
    except ValueError:
        return None
    for runner in _RUNNERS:
        if tuple(argv[: len(runner)]) == runner:
            rest = argv[len(runner):]
            flags = [a for a in rest if a.startswith("-")]
            targets = [a for a in rest if not a.startswith("-")]
            if targets and all(f in ("-q", "-x", "-p", "no:cacheprovider") for f in flags) and \
                    all(_NODEID.match(t) or t == "no:cacheprovider" for t in targets):
                return argv
    return None


def _targets(argv: Sequence[str]) -> List[Tuple[str, Optional[str]]]:
    out = []
    for arg in argv:
        m = _NODEID.match(arg)
        if m:
            out.append((m.group("path"), m.group("func")))
    return out


def load(path: Path) -> Dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def markdown_path(map_path: Path) -> Path:
    return map_path.with_name(map_path.name.replace(".featuremap.json", ".md"))


def render(fmap: Mapping[str, Any]) -> str:
    head = "<!-- Generated from %s mapVersion %s by capt_runtime.prompt_compiler.feature_map_doc render. Do not edit. -->\n" % (
        fmap.get("feature", {}).get("mapFile", "?"), fmap.get("mapVersion", "?"))
    return head + render_feature_map_markdown(fmap)


def check(fmap: Mapping[str, Any], root: Path, *, map_path: Optional[Path] = None) -> List[str]:
    """Deterministic, offline admission of a human map against the working tree."""
    root = root.resolve()
    defects = list(validate_feature_map(fmap))

    def bad(code: str, detail: str) -> None:
        defects.append("[%s] %s" % (code, detail))

    if not _SEMVER.match(str(fmap.get("mapVersion") or "")):
        bad("E-DOC-VERSION", "mapVersion must be MAJOR.MINOR.PATCH")
    for item in fmap.get("nodes") or []:
        if not isinstance(item, Mapping):
            continue
        nid = item.get("id")
        if item.get("kind") == "source" and item.get("origin") == "repository_file":
            target = _repo_path(root, str(item.get("path") or ""))
            if target is None:
                bad("E-DOC-PATH", "%s: %r is not a regular file inside the repository" % (nid, item.get("path")))
                continue
            if item.get("sha256") and item.get("sha256") != _sha256(target):
                bad("E-DOC-PIN-STALE", "%s: %s changed since it was pinned; re-read it, update the map, then pin" % (
                    nid, item.get("path")))
            symbol = str(item.get("symbol") or "")
            if symbol and not re.search(r"(?m)\b%s\b" % re.escape(symbol), target.read_text(encoding="utf-8", errors="replace")):
                bad("E-DOC-SYMBOL", "%s: symbol %r not found in %s" % (nid, symbol, item.get("path")))
        if item.get("kind") == "verification" and item.get("state") in ("runnable", "verified"):
            argv = _command_argv(str(item.get("command") or ""))
            if argv is None:
                bad("E-DOC-COMMAND", "%s: only 'python3 -m pytest -q <file>::<test>' commands are runnable from a map" % nid)
                continue
            for rel, func in _targets(argv):
                target = _repo_path(root, rel)
                if target is None:
                    bad("E-DOC-TEST-MISSING", "%s: test file %s does not exist" % (nid, rel))
                elif func and not re.search(r"(?m)^(?:async\s+)?def %s\(" % re.escape(func),
                                            target.read_text(encoding="utf-8", errors="replace")):
                    bad("E-DOC-TEST-MISSING", "%s: %s has no test %s" % (nid, rel, func))
    if map_path is not None:
        md = markdown_path(map_path)
        if not md.exists() or md.read_text(encoding="utf-8") != render(fmap):
            bad("E-DOC-RENDER-DRIFT", "%s is not the rendering of %s; run render" % (md.name, map_path.name))
    return defects


def pin(fmap: Dict[str, Any], root: Path) -> List[str]:
    """Refresh sha256 pins. Returns the ids whose pin changed (for review)."""
    root = root.resolve()
    changed = []
    for item in fmap.get("nodes") or []:
        if item.get("kind") == "source" and item.get("origin") == "repository_file":
            target = _repo_path(root, str(item.get("path") or ""))
            if target is None:
                raise ValueError("%s: %r is not a regular file inside the repository" % (item.get("id"), item.get("path")))
            digest = _sha256(target)
            if item.get("sha256") != digest:
                item["sha256"] = digest
                changed.append(str(item.get("id")))
    return changed


def verify(fmap: Mapping[str, Any], root: Path, out_dir: Path, *, only: Sequence[str] = (),
           runner=subprocess.run, timeout: int = _VERIFY_TIMEOUT_S) -> Dict[str, Any]:
    """Run runnable verifications; write receipts and a derived map to out_dir.

    The committed map is never modified. A VER becomes verified only with an
    exit-0 receipt; an OBL becomes met only when every VER it names is verified.
    """
    root = root.resolve()
    pre = check(fmap, root)
    if pre:
        raise ValueError("map does not pass check; refusing to run: " + "; ".join(pre[:5]))
    out_dir.mkdir(parents=True, exist_ok=True)
    derived = copy.deepcopy(dict(fmap))
    receipts: Dict[str, Dict[str, Any]] = {}
    env = dict(os.environ)
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    for item in derived["nodes"]:
        if item.get("kind") != "verification" or item.get("state") != "runnable":
            continue
        if only and item["id"] not in only:
            continue
        argv = _command_argv(str(item["command"]))
        assert argv is not None  # check() passed
        started = time.monotonic()
        at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        try:
            proc = runner(argv, cwd=str(root), env=env, capture_output=True, timeout=timeout, check=False)
            code, output = proc.returncode, (proc.stdout or b"") + (proc.stderr or b"")
        except subprocess.TimeoutExpired as exc:
            code, output = 124, (exc.stdout or b"") + b"\n[timeout]"
        log = out_dir / ("%s.log" % item["id"])
        log.write_bytes(output)
        receipt = {"command": item["command"], "exitCode": code, "at": at,
                   "durationMs": int((time.monotonic() - started) * 1000),
                   "digest": hashlib.sha256(output).hexdigest(), "log": log.name}
        receipts[item["id"]] = receipt
        if code == 0:
            item.update(state="verified", epistemic="verified", receipt=receipt)
        else:
            item["lastReceipt"] = receipt
    by_id = {n["id"]: n for n in derived["nodes"]}
    for item in derived["nodes"]:
        if item.get("kind") == "obligation":
            sat = [by_id[r] for r in item.get("satisfiedBy") or [] if r in by_id]
            if sat and all(s.get("epistemic") == "verified" for s in sat):
                item["state"] = "met"
    derived["derivedBy"] = "feature_map_doc verify (not authoritative; receipts in this directory)"
    defects = validate_feature_map(derived)
    (out_dir / "receipts.json").write_text(json.dumps(receipts, indent=2, sort_keys=True) + "\n")
    (out_dir / "verified.featuremap.json").write_text(json.dumps(derived, indent=2, sort_keys=True) + "\n")
    summary = {"ran": len(receipts), "passed": sum(1 for r in receipts.values() if r["exitCode"] == 0),
               "failed": sorted(k for k, r in receipts.items() if r["exitCode"] != 0),
               "obligationsMet": sorted(n["id"] for n in derived["nodes"] if n.get("kind") == "obligation" and n.get("state") == "met"),
               "obligationsUnmet": sorted(n["id"] for n in derived["nodes"] if n.get("kind") == "obligation" and n.get("state") != "met"),
               "derivedDefects": defects}
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n")
    return summary


def _default_root(map_path: Path) -> Path:
    for parent in map_path.resolve().parents:
        if (parent / ".git").exists() or (parent / "capt_runtime").is_dir():
            return parent
    return Path.cwd()


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="feature_map_doc", description=__doc__.split("\n\n")[0])
    parser.add_argument("action", choices=("check", "pin", "render", "verify"))
    parser.add_argument("map", type=Path)
    parser.add_argument("--root", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--only", nargs="*", default=())
    args = parser.parse_args(argv)
    root = (args.root or _default_root(args.map)).resolve()
    fmap = load(args.map)
    if args.action == "check":
        defects = check(fmap, root, map_path=args.map)
        for d in defects:
            print(d)
        print("feature map %s v%s: %s" % (args.map.name, fmap.get("mapVersion"), "OK" if not defects else "%d defect(s)" % len(defects)))
        return 0 if not defects else 1
    if args.action == "pin":
        changed = pin(fmap, root)
        args.map.write_text(json.dumps(fmap, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print("re-pinned: %s" % (", ".join(changed) or "nothing changed"))
        return 0
    if args.action == "render":
        markdown_path(args.map).write_text(render(fmap), encoding="utf-8")
        print("wrote %s" % markdown_path(args.map))
        return 0
    if args.out is None:
        parser.error("verify needs --out DIR (outside the committed map)")
    summary = verify(fmap, root, args.out, only=args.only)
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0 if not summary["failed"] and not summary["derivedDefects"] else 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
