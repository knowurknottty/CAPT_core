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

Leg outcome table (``OUTCOME_TABLE``). The workflow runs the provenance step
only ``if: steps.anti_token.outcome == 'success'``, so of the 16
install x provenance outcomes exactly two are legitimate:

* (success, success) -> FULL      installed and pinned provenance verified
* (failure, skipped) -> DEGRADED  install failed; provenance correctly not run
* every other pair   -> BLOCKED   provenance failed (wrong pinned artifact),
                                  interrupted (cancelled), never ran (skipped
                                  install), or unreachable under the workflow

The credential flag refines this. FULL also requires the leg to report that
the deploy-key credential was available (``credentialAvailable == "true"``).
DEGRADED is legitimate only when the credential was *not* available
(``CREDENTIAL_UNAVAILABLE``); an install that fails while the credential was
present is BLOCKED (``INSTALL_FAILED_WITH_CREDENTIAL``), so once the key is
installed a broken dependency can no longer fall back to a quiet DEGRADED.

A control-level PASS is only accepted from the gate result produced in this
same run and attempt (``sourceSha``, ``runId``, ``runAttempt`` written by
``security_gate evaluate --run-id --run-attempt``) and only when it is
internally consistent (every row pass or not_applicable, at least one pass, no
blocking control). A PASS copied from another attempt of the same commit, or a
hand-written ``{"decision": "PASS"}``, is BLOCKED. Control-level PASS and
release-level FULL stay distinct fields. The bindings (SHA, run id, run
attempt, leg) are *contextual*: they detect stale, replayed or misrouted records
inside the workflow. They are not signatures; anyone able to change the workflow
or its job outputs could fabricate them. Authenticity rests on GitHub Actions
and branch protection, not on this module.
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
LEG_CLASSES = (FULL, DEGRADED, BLOCKED)
_CREDENTIAL = ("true", "false")
_SHA = re.compile(r"^[0-9a-f]{40}$")
_NUM = re.compile(r"^[1-9][0-9]*$")
_LEG = re.compile(r"^[A-Za-z0-9._-]{1,32}$")
_STEP_OUTCOMES = ("success", "failure", "cancelled", "skipped")

# (install, provenance) -> (leg classification, reason). Exhaustive over
# _STEP_OUTCOMES x _STEP_OUTCOMES; anything not FULL/DEGRADED is BLOCKED.
OUTCOME_TABLE: Dict[tuple, tuple] = {}
for _i in _STEP_OUTCOMES:
    for _p in _STEP_OUTCOMES:
        if (_i, _p) == ("success", "success"):
            OUTCOME_TABLE[(_i, _p)] = (FULL, "INSTALLED_AND_PROVENANCE_VERIFIED")
        elif (_i, _p) == ("failure", "skipped"):
            OUTCOME_TABLE[(_i, _p)] = (DEGRADED, "INSTALL_FAILED_PROVENANCE_NOT_RUN")
        elif (_i, _p) == ("success", "failure"):
            OUTCOME_TABLE[(_i, _p)] = (BLOCKED, "PINNED_PROVENANCE_FAILED")
        elif "cancelled" in (_i, _p):
            OUTCOME_TABLE[(_i, _p)] = (BLOCKED, "INTERRUPTED")
        elif _i == "skipped":
            OUTCOME_TABLE[(_i, _p)] = (BLOCKED, "INSTALL_NEVER_RAN")
        else:
            OUTCOME_TABLE[(_i, _p)] = (BLOCKED, "UNREACHABLE_UNDER_WORKFLOW")


def classify_outcomes(install: str, provenance: str, credential_available: str) -> tuple:
    """Return (classification, reason) for one leg's observed outcomes."""
    cls, reason = OUTCOME_TABLE[(install, provenance)]
    if cls == FULL and credential_available != "true":
        return BLOCKED, "FULL_WITHOUT_CREDENTIAL"
    if cls == DEGRADED and credential_available != "false":
        # With the deploy credential present a failed install is an unexplained
        # failure (bad key, revoked key, network, tampered pin), not the
        # documented "dependency unavailable" degradation.
        return BLOCKED, "INSTALL_FAILED_WITH_CREDENTIAL"
    if cls == DEGRADED:
        reason = "CREDENTIAL_UNAVAILABLE"
    return cls, reason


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
    credential_available: str,
) -> Dict[str, object]:
    """Classify one leg from its own step outcomes (never from a claimed label)."""
    _require(bool(_LEG.match(leg)), "CLASSIFICATION_LEG_INVALID")
    _require(bool(_SHA.match(source_sha)), "CLASSIFICATION_SHA_INVALID")
    _require(bool(_NUM.match(run_id)), "CLASSIFICATION_RUN_ID_INVALID")
    _require(bool(_NUM.match(run_attempt)), "CLASSIFICATION_RUN_ATTEMPT_INVALID")
    _require(install_outcome in _STEP_OUTCOMES, "CLASSIFICATION_INSTALL_OUTCOME_INVALID")
    _require(provenance_outcome in _STEP_OUTCOMES, "CLASSIFICATION_PROVENANCE_OUTCOME_INVALID")
    _require(credential_available in _CREDENTIAL, "CLASSIFICATION_CREDENTIAL_FLAG_INVALID")
    cls, reason = classify_outcomes(install_outcome, provenance_outcome, credential_available)
    return {
        "schema": SCHEMA,
        "leg": leg,
        "classification": cls,
        "reason": reason,
        "credentialAvailable": credential_available,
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
    cred = rec.get("credentialAvailable")
    if install not in _STEP_OUTCOMES or prov not in _STEP_OUTCOMES or cred not in _CREDENTIAL:
        problems.append("CLASSIFICATION_OUTCOME_INVALID:%s" % leg)
    else:
        derived, reason = classify_outcomes(install, prov, cred)
        if cls in LEG_CLASSES and (cls != derived or rec.get("reason") != reason):
            problems.append("CLASSIFICATION_CONTRADICTS_OUTCOMES:%s" % leg)
        elif derived == BLOCKED:
            problems.append("CLASSIFICATION_LEG_BLOCKED:%s:%s" % (leg, reason))
    return problems


def _check_control_gate(gate: object, *, source_sha: str, run_id: str, run_attempt: str) -> List[str]:
    """The control-level result must belong to this SHA, run and attempt, and a
    PASS must be internally consistent (no blocking, failed or unverified row)."""
    if not isinstance(gate, Mapping):
        return ["CONTROL_GATE_NOT_OBJECT"]
    problems: List[str] = []
    if gate.get("sourceSha") != source_sha:
        problems.append("CONTROL_GATE_STALE_SHA")
    if gate.get("runId") != run_id:
        problems.append("CONTROL_GATE_STALE_RUN")
    if gate.get("runAttempt") != run_attempt:
        problems.append("CONTROL_GATE_STALE_ATTEMPT")
    if gate.get("decision") == "PASS":
        results = gate.get("results")
        counts = gate.get("counts") if isinstance(gate.get("counts"), Mapping) else {}
        if not isinstance(results, list) or not results:
            problems.append("CONTROL_GATE_PASS_WITHOUT_RESULTS")
        else:
            statuses = [r.get("status") if isinstance(r, Mapping) else None for r in results]
            if any(s not in ("pass", "not_applicable") for s in statuses):
                problems.append("CONTROL_GATE_PASS_INCONSISTENT_RESULTS")
            if statuses.count("pass") == 0:
                problems.append("CONTROL_GATE_PASS_WITHOUT_ANY_PASSING_CONTROL")
        if gate.get("blockingControls") or counts.get("fail") or counts.get("not_verified"):
            problems.append("CONTROL_GATE_PASS_WITH_BLOCKING")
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
    reasons.extend(_check_control_gate(gate_result, source_sha=source_sha, run_id=run_id, run_attempt=run_attempt))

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
        if problems and isinstance(rec, Mapping) and rec.get("classification") in LEG_CLASSES:
            legs[leg] = BLOCKED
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
    for name in ("leg", "source-sha", "run-id", "run-attempt", "install-outcome", "provenance-outcome", "credential-available"):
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
            credential_available=args.credential_available,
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
    if isinstance(gate, dict) and "results" in gate and gate.get("sourceSha") == args.source_sha:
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
