"""Carry the per-leg security-gate classification into the release decision.

Each ``python`` matrix leg of Release Security decides whether it ran the full
security suite (``FULL_SECURITY_GATE``: the pinned anti-token-extraction
dependency installed and its provenance verified) or a degraded one
(``DEGRADED_OPTIONAL_DEPENDENCY``). Before this module that classification
stayed inside the leg, so the checklist gate could report ``PASS`` for a
degraded run and nothing downstream could tell the two apart.

``record`` writes one leg's classification bound to the exact source SHA,
workflow run id and run attempt. ``qualify`` takes every expected leg's record
plus the control-level gate result and produces the release qualification:

* ``FULL_SECURITY_GATE``           every leg FULL and the control gate PASS
* ``DEGRADED_OPTIONAL_DEPENDENCY`` control gate PASS, every leg valid, at least
                                   one leg DEGRADED
* ``BLOCKED``                      anything else: control gate not PASS, a leg
                                   missing, duplicated, unknown, malformed,
                                   contradictory, or bound to another SHA, run or
                                   attempt

The qualification is fail-closed: there is no input under which a missing or
inconsistent record yields FULL or DEGRADED.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence

SCHEMA = "capt.security-gate-classification/1"
QUAL_SCHEMA = "capt.security-qualification/1"
FULL = "FULL_SECURITY_GATE"
DEGRADED = "DEGRADED_OPTIONAL_DEPENDENCY"
BLOCKED = "BLOCKED"
LEG_CLASSES = (FULL, DEGRADED)
_SHA = re.compile(r"^[0-9a-f]{40}$")
_NUM = re.compile(r"^[1-9][0-9]*$")
_LEG = re.compile(r"^[A-Za-z0-9._-]{1,32}$")
_STEP_OUTCOMES = ("success", "failure", "cancelled", "skipped")


def _require(cond: bool, code: str) -> None:
    if not cond:
        raise ValueError(code)


def build_record(
    *,
    leg: str,
    source_sha: str,
    run_id: str,
    run_attempt: str,
    install_outcome: str,
    provenance_outcome: str,
) -> Dict[str, object]:
    """Classify one leg from its own step outcomes (never from a claimed label)."""
    _require(bool(_LEG.match(leg)), "CLASSIFICATION_LEG_INVALID")
    _require(bool(_SHA.match(source_sha)), "CLASSIFICATION_SHA_INVALID")
    _require(bool(_NUM.match(run_id)), "CLASSIFICATION_RUN_ID_INVALID")
    _require(bool(_NUM.match(run_attempt)), "CLASSIFICATION_RUN_ATTEMPT_INVALID")
    _require(install_outcome in _STEP_OUTCOMES, "CLASSIFICATION_INSTALL_OUTCOME_INVALID")
    _require(provenance_outcome in _STEP_OUTCOMES, "CLASSIFICATION_PROVENANCE_OUTCOME_INVALID")
    full = install_outcome == "success" and provenance_outcome == "success"
    return {
        "schema": SCHEMA,
        "leg": leg,
        "classification": FULL if full else DEGRADED,
        "sourceSha": source_sha,
        "runId": run_id,
        "runAttempt": run_attempt,
        "antiTokenInstall": install_outcome,
        "antiTokenProvenance": provenance_outcome,
    }


def _check_record(
    rec: object, *, source_sha: str, run_id: str, run_attempt: str
) -> List[str]:
    if not isinstance(rec, Mapping):
        return ["CLASSIFICATION_RECORD_NOT_OBJECT"]
    problems: List[str] = []
    leg = str(rec.get("leg") or "?")
    if rec.get("schema") != SCHEMA:
        problems.append("CLASSIFICATION_SCHEMA:%s" % leg)
    cls = rec.get("classification")
    if cls not in LEG_CLASSES:
        problems.append("CLASSIFICATION_VALUE_UNKNOWN:%s" % leg)
    if rec.get("sourceSha") != source_sha:
        problems.append("CLASSIFICATION_STALE_SHA:%s" % leg)
    if rec.get("runId") != run_id:
        problems.append("CLASSIFICATION_STALE_RUN:%s" % leg)
    if rec.get("runAttempt") != run_attempt:
        problems.append("CLASSIFICATION_STALE_ATTEMPT:%s" % leg)
    install = rec.get("antiTokenInstall")
    prov = rec.get("antiTokenProvenance")
    if install not in _STEP_OUTCOMES or prov not in _STEP_OUTCOMES:
        problems.append("CLASSIFICATION_OUTCOME_INVALID:%s" % leg)
    else:
        derived = FULL if (install == "success" and prov == "success") else DEGRADED
        if cls in LEG_CLASSES and cls != derived:
            problems.append("CLASSIFICATION_CONTRADICTS_OUTCOMES:%s" % leg)
    return problems


def qualify(
    *,
    records: Mapping[str, object],
    expected_legs: Sequence[str],
    gate_result: Mapping[str, object],
    source_sha: str,
    run_id: str,
    run_attempt: str,
) -> Dict[str, object]:
    """Combine the control gate result with every expected leg's record."""
    _require(bool(_SHA.match(source_sha)), "QUALIFICATION_SHA_INVALID")
    _require(bool(_NUM.match(run_id)), "QUALIFICATION_RUN_ID_INVALID")
    _require(bool(_NUM.match(run_attempt)), "QUALIFICATION_RUN_ATTEMPT_INVALID")
    expected = list(expected_legs)
    _require(bool(expected), "QUALIFICATION_NO_EXPECTED_LEGS")
    _require(len(set(expected)) == len(expected), "QUALIFICATION_EXPECTED_LEGS_DUPLICATE")

    reasons: List[str] = []
    control_decision = gate_result.get("decision") if isinstance(gate_result, Mapping) else None
    if control_decision != "PASS":
        reasons.append("CONTROL_GATE_NOT_PASS:%s" % control_decision)
    if not isinstance(gate_result, Mapping) or gate_result.get("sourceSha") != source_sha:
        reasons.append("CONTROL_GATE_STALE_SHA")

    legs: Dict[str, Optional[str]] = {}
    for leg in expected:
        rec = records.get(leg)
        if rec is None or rec == "":
            reasons.append("CLASSIFICATION_MISSING:%s" % leg)
            legs[leg] = None
            continue
        problems = _check_record(rec, source_sha=source_sha, run_id=run_id, run_attempt=run_attempt)
        if isinstance(rec, Mapping) and rec.get("leg") != leg:
            problems.append("CLASSIFICATION_LEG_MISMATCH:%s" % leg)
        reasons.extend(problems)
        legs[leg] = None if problems else str(rec["classification"])  # type: ignore[index]
    for leg in records:
        if leg not in expected:
            reasons.append("CLASSIFICATION_UNEXPECTED_LEG:%s" % leg)

    if reasons:
        qualification = BLOCKED
    elif all(v == FULL for v in legs.values()):
        qualification = FULL
    else:
        qualification = DEGRADED
    gate_bytes = json.dumps(gate_result, sort_keys=True, separators=(",", ":")).encode()
    return {
        "schema": QUAL_SCHEMA,
        "qualification": qualification,
        "fullSecurityGate": qualification == FULL,
        "controlDecision": control_decision,
        "sourceSha": source_sha,
        "runId": run_id,
        "runAttempt": run_attempt,
        "legs": legs,
        "reasons": reasons,
        "controlGateResultSha256": hashlib.sha256(gate_bytes).hexdigest(),
    }


def _parse_leg_arg(value: str) -> tuple[str, object]:
    leg, sep, raw = value.partition("=")
    if not sep:
        raise ValueError("QUALIFICATION_LEG_ARG_FORMAT")
    raw = raw.strip()
    if not raw:
        return leg, ""
    try:
        return leg, json.loads(raw)
    except json.JSONDecodeError:
        return leg, "<malformed>"


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m capt_runtime.security_classification")
    sub = parser.add_subparsers(dest="command", required=True)
    r = sub.add_parser("record")
    for name in ("leg", "source-sha", "run-id", "run-attempt", "install-outcome", "provenance-outcome"):
        r.add_argument("--" + name, required=True)
    q = sub.add_parser("qualify")
    q.add_argument("--gate-result", type=Path, required=True)
    q.add_argument("--expect-leg", action="append", default=[])
    q.add_argument("--leg", action="append", default=[], help="LEG=<record json>, empty if absent")
    q.add_argument("--source-sha", required=True)
    q.add_argument("--run-id", required=True)
    q.add_argument("--run-attempt", required=True)
    q.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)

    if args.command == "record":
        rec = build_record(
            leg=args.leg,
            source_sha=args.source_sha,
            run_id=args.run_id,
            run_attempt=args.run_attempt,
            install_outcome=args.install_outcome,
            provenance_outcome=args.provenance_outcome,
        )
        print(json.dumps(rec, sort_keys=True, separators=(",", ":")))
        return 0

    try:
        gate = json.loads(args.gate_result.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        gate = {"decision": "UNREADABLE"}
    records: Dict[str, object] = {}
    duplicate: List[str] = []
    for value in args.leg:
        leg, rec = _parse_leg_arg(value)
        if leg in records:
            duplicate.append(leg)
        records[leg] = rec
    result = qualify(
        records=records,
        expected_legs=args.expect_leg,
        gate_result=gate,
        source_sha=args.source_sha,
        run_id=args.run_id,
        run_attempt=args.run_attempt,
    )
    if duplicate:
        result["reasons"] = list(result["reasons"]) + ["CLASSIFICATION_DUPLICATE:%s" % d for d in duplicate]
        result["qualification"] = BLOCKED
        result["fullSecurityGate"] = False
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    if isinstance(gate, dict) and "results" in gate:
        # The control-level "decision" stays as evaluated; the release
        # qualification travels in the same file so no reader of the gate
        # result can see PASS without also seeing FULL vs DEGRADED vs BLOCKED.
        gate["releaseQualification"] = result["qualification"]
        gate["fullSecurityGate"] = result["fullSecurityGate"]
        gate["qualificationBinding"] = {
            "runId": result["runId"],
            "runAttempt": result["runAttempt"],
            "legs": result["legs"],
            "reasons": result["reasons"],
        }
        args.gate_result.write_text(json.dumps(gate, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, indent=2))
    return {FULL: 0, DEGRADED: 0, BLOCKED: 2}[str(result["qualification"])]


if __name__ == "__main__":
    raise SystemExit(main())
