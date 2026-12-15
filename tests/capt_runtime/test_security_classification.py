"""Release security qualification: FULL vs DEGRADED vs BLOCKED, fail closed.

Positive, negative and mixed-matrix controls for capt_runtime.security_classification,
plus the workflow wiring that carries each python leg's classification into the
checklist gate.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from capt_runtime import security_classification as sc

REPO = Path(__file__).resolve().parents[2]
SHA = "d4ad48917927c3fe8e4ac624acb23c199adfc36c"
OTHER_SHA = "3f96a5e331379d2e1e297973935e2032e96510e2"
RUN, ATTEMPT = "49641745772", "1"
LEGS = ("3.10", "3.12")
GATE_PASS = {"decision": "PASS", "sourceSha": SHA, "results": []}


def rec(leg_name, full=True, **over):
    r = sc.build_record(
        leg=leg_name, source_sha=SHA, run_id=RUN, run_attempt=ATTEMPT,
        install_outcome="success" if full else "failure",
        provenance_outcome="success" if full else "skipped",
    )
    r.update(over)
    return r


def q(records, gate=GATE_PASS, **kw):
    args = dict(records=records, expected_legs=LEGS, gate_result=gate,
                source_sha=SHA, run_id=RUN, run_attempt=ATTEMPT)
    args.update(kw)
    return sc.qualify(**args)


# ---- leg classification is derived from step outcomes -----------------------

@pytest.mark.parametrize(
    "install, prov, expected",
    [
        ("success", "success", sc.FULL),
        ("failure", "skipped", sc.DEGRADED),
        ("success", "failure", sc.DEGRADED),   # installed but provenance mismatch
        ("success", "skipped", sc.DEGRADED),
        ("cancelled", "skipped", sc.DEGRADED),
    ],
)
def test_leg_classification_derived_from_outcomes(install, prov, expected):
    r = sc.build_record(leg="3.12", source_sha=SHA, run_id=RUN, run_attempt=ATTEMPT,
                        install_outcome=install, provenance_outcome=prov)
    assert r["classification"] == expected


@pytest.mark.parametrize("field, value", [
    ("leg", "3.12; rm"), ("source_sha", "abc"), ("run_id", "0"), ("run_attempt", ""),
    ("install_outcome", ""), ("provenance_outcome", "maybe"),
])
def test_record_rejects_malformed_inputs(field, value):
    kw = dict(leg="3.12", source_sha=SHA, run_id=RUN, run_attempt=ATTEMPT,
              install_outcome="success", provenance_outcome="success")
    kw[field] = value
    with pytest.raises(ValueError):
        sc.build_record(**kw)


# ---- positive controls ------------------------------------------------------

def test_all_full_legs_and_gate_pass_is_full():
    out = q({"3.10": rec("3.10"), "3.12": rec("3.12")})
    assert out["qualification"] == sc.FULL and out["fullSecurityGate"] is True and out["reasons"] == []


def test_all_degraded_legs_is_degraded_never_full():
    out = q({"3.10": rec("3.10", False), "3.12": rec("3.12", False)})
    assert out["qualification"] == sc.DEGRADED and out["fullSecurityGate"] is False


@pytest.mark.parametrize("full_leg", LEGS)
def test_mixed_matrix_one_full_one_degraded_is_degraded(full_leg):
    records = {leg: rec(leg, leg == full_leg) for leg in LEGS}
    out = q(records)
    assert out["qualification"] == sc.DEGRADED
    assert out["fullSecurityGate"] is False
    assert sorted(out["legs"].values()) == [sc.DEGRADED, sc.FULL]


# ---- negative controls: every one is BLOCKED --------------------------------

@pytest.mark.parametrize("decision", ["BLOCKED", "FAIL", None, "pass", "UNREADABLE"])
def test_control_gate_not_pass_blocks_even_when_all_full(decision):
    out = q({l: rec(l) for l in LEGS}, gate={"decision": decision, "sourceSha": SHA})
    assert out["qualification"] == sc.BLOCKED


def test_control_gate_for_other_sha_blocks():
    out = q({l: rec(l) for l in LEGS}, gate={"decision": "PASS", "sourceSha": OTHER_SHA})
    assert out["qualification"] == sc.BLOCKED and "CONTROL_GATE_STALE_SHA" in out["reasons"]


@pytest.mark.parametrize("missing", ["", None])
def test_missing_leg_blocks(missing):
    records = {"3.10": rec("3.10")}
    if missing is not None:
        records["3.12"] = missing
    out = q(records)
    assert out["qualification"] == sc.BLOCKED and "CLASSIFICATION_MISSING:3.12" in out["reasons"]


@pytest.mark.parametrize("override, code", [
    ({"sourceSha": OTHER_SHA}, "CLASSIFICATION_STALE_SHA"),
    ({"runId": "49640109675"}, "CLASSIFICATION_STALE_RUN"),
    ({"runAttempt": "2"}, "CLASSIFICATION_STALE_ATTEMPT"),
    ({"schema": "capt.security-gate-classification/0"}, "CLASSIFICATION_SCHEMA"),
    ({"classification": "FULL"}, "CLASSIFICATION_VALUE_UNKNOWN"),
    ({"classification": sc.FULL}, "CLASSIFICATION_CONTRADICTS_OUTCOMES"),   # claims FULL, outcomes say degraded
    ({"antiTokenInstall": "yes"}, "CLASSIFICATION_OUTCOME_INVALID"),
    ({"leg": "3.10"}, "CLASSIFICATION_LEG_MISMATCH"),
])
def test_stale_forged_or_contradictory_leg_blocks(override, code):
    bad = rec("3.12", False, **override)
    out = q({"3.10": rec("3.10"), "3.12": bad})
    assert out["qualification"] == sc.BLOCKED
    assert any(r.startswith(code) for r in out["reasons"]), out["reasons"]


def test_full_label_with_degraded_outcomes_cannot_upgrade_a_run():
    forged = rec("3.10", False, classification=sc.FULL)
    out = q({"3.10": forged, "3.12": rec("3.12")})
    assert out["qualification"] == sc.BLOCKED and out["fullSecurityGate"] is False


def test_degraded_label_with_full_outcomes_is_contradictory():
    odd = rec("3.10", True, classification=sc.DEGRADED)
    assert q({"3.10": odd, "3.12": rec("3.12")})["qualification"] == sc.BLOCKED


def test_unexpected_leg_blocks():
    records = {l: rec(l) for l in LEGS}
    records["3.13"] = rec("3.13")
    assert q(records)["qualification"] == sc.BLOCKED


def test_non_object_record_blocks():
    assert q({"3.10": rec("3.10"), "3.12": "<malformed>"})["qualification"] == sc.BLOCKED


@pytest.mark.parametrize("kw", [
    {"expected_legs": ()}, {"expected_legs": ("3.10", "3.10")},
    {"source_sha": "short"}, {"run_id": "x"}, {"run_attempt": "0"},
])
def test_qualify_rejects_bad_binding(kw):
    with pytest.raises(ValueError):
        q({l: rec(l) for l in LEGS}, **kw)


def test_result_is_bound_to_sha_run_attempt_and_control_gate_digest():
    out = q({l: rec(l) for l in LEGS})
    assert (out["sourceSha"], out["runId"], out["runAttempt"]) == (SHA, RUN, ATTEMPT)
    assert len(out["controlGateResultSha256"]) == 64


# ---- CLI: exit codes, duplicate legs, annotation of the gate result ----------

def _cli(tmp_path, legs, gate=GATE_PASS, extra=()):
    gate_path = tmp_path / "security-gate-result.json"
    if gate is not None:
        gate_path.write_text(json.dumps(gate))
    out = tmp_path / "q.json"
    cmd = [sys.executable, "-m", "capt_runtime.security_classification", "qualify",
           "--gate-result", str(gate_path), "--expect-leg", "3.10", "--expect-leg", "3.12",
           "--source-sha", SHA, "--run-id", RUN, "--run-attempt", ATTEMPT, "--output", str(out)]
    for leg, value in legs:
        cmd += ["--leg", "%s=%s" % (leg, value)]
    cmd += list(extra)
    p = subprocess.run(cmd, cwd=REPO, capture_output=True, text=True, check=False)
    return p, json.loads(out.read_text()), gate_path


def _j(r):
    return json.dumps(r, separators=(",", ":"))


def test_cli_full_exit0_and_annotates_gate_result(tmp_path):
    p, out, gate_path = _cli(tmp_path, [(l, _j(rec(l))) for l in LEGS])
    assert p.returncode == 0 and out["qualification"] == sc.FULL
    annotated = json.loads(gate_path.read_text())
    assert annotated["decision"] == "PASS" and annotated["releaseQualification"] == sc.FULL
    assert annotated["fullSecurityGate"] is True


def test_cli_degraded_exit0_but_gate_result_says_degraded(tmp_path):
    p, out, gate_path = _cli(tmp_path, [("3.10", _j(rec("3.10"))), ("3.12", _j(rec("3.12", False)))])
    assert p.returncode == 0 and out["qualification"] == sc.DEGRADED
    annotated = json.loads(gate_path.read_text())
    assert annotated["releaseQualification"] == sc.DEGRADED and annotated["fullSecurityGate"] is False


def test_cli_missing_leg_output_blocks_exit2(tmp_path):
    p, out, _ = _cli(tmp_path, [("3.10", _j(rec("3.10"))), ("3.12", "")])
    assert p.returncode == 2 and out["qualification"] == sc.BLOCKED


def test_cli_malformed_json_blocks(tmp_path):
    p, out, _ = _cli(tmp_path, [("3.10", _j(rec("3.10"))), ("3.12", "{not json")])
    assert p.returncode == 2 and out["qualification"] == sc.BLOCKED


def test_cli_duplicate_leg_blocks(tmp_path):
    p, out, _ = _cli(tmp_path, [("3.10", _j(rec("3.10"))), ("3.12", _j(rec("3.12"))), ("3.12", _j(rec("3.12")))])
    assert p.returncode == 2 and out["qualification"] == sc.BLOCKED
    assert "CLASSIFICATION_DUPLICATE:3.12" in out["reasons"]


def test_cli_unreadable_gate_result_blocks(tmp_path):
    p, out, _ = _cli(tmp_path, [(l, _j(rec(l))) for l in LEGS], gate=None)
    assert p.returncode == 2 and out["qualification"] == sc.BLOCKED


def test_cli_record_round_trip():
    p = subprocess.run([sys.executable, "-m", "capt_runtime.security_classification", "record",
                        "--leg", "3.12", "--source-sha", SHA, "--run-id", RUN, "--run-attempt", ATTEMPT,
                        "--install-outcome", "failure", "--provenance-outcome", "skipped"],
                       cwd=REPO, capture_output=True, text=True, check=True)
    r = json.loads(p.stdout)
    assert "\n" not in p.stdout.strip() and r["classification"] == sc.DEGRADED


# ---- workflow wiring ----------------------------------------------------------

def _wf():
    return (REPO / ".github/workflows/release-security.yml").read_text()


def test_workflow_matrix_matches_expected_legs():
    import yaml
    wf = yaml.safe_load(_wf())
    assert wf["jobs"]["python"]["strategy"]["matrix"]["python-version"] == list(LEGS)
    outs = wf["jobs"]["python"]["outputs"]
    assert set(outs) == {"classification_py310", "classification_py312"}
    assert "matrix.python-version == '3.10'" in outs["classification_py310"]
    assert "matrix.python-version == '3.12'" in outs["classification_py312"]


def test_workflow_records_each_leg_bound_to_sha_run_and_attempt():
    text = _wf()
    for needle in (
        "id: classification_record",
        "RUN_ID: ${{ github.run_id }}",
        "RUN_ATTEMPT: ${{ github.run_attempt }}",
        "INSTALL_OUTCOME: ${{ steps.anti_token.outcome }}",
        "PROVENANCE_OUTCOME: ${{ steps.anti_token_provenance.outcome }}",
        "id: anti_token_provenance",
    ):
        assert needle in text, needle


def test_workflow_gate_qualifies_every_leg_and_fails_closed():
    text = _wf()
    assert "--expect-leg 3.10 --expect-leg 3.12" in text
    assert 'LEG_310: ${{ needs.python.outputs.classification_py310 }}' in text
    assert 'LEG_312: ${{ needs.python.outputs.classification_py312 }}' in text
    assert "security-qualification.json" in text
    assert "steps.qualification.outputs.qualification == 'BLOCKED'" in text
    assert "steps.qualification.outputs.qualification == ''" in text
    assert "This green run is NOT a FULL_SECURITY_GATE" in text
