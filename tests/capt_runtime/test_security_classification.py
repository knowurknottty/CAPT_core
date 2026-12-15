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
GATE_PASS = {
    "decision": "PASS", "sourceSha": SHA, "runId": RUN, "runAttempt": ATTEMPT,
    "counts": {"pass": 2, "fail": 0, "not_verified": 0, "not_applicable": 1},
    "blockingControls": [],
    "results": [{"control_id": "A", "status": "pass"}, {"control_id": "B", "status": "pass"},
                {"control_id": "C", "status": "not_applicable"}],
}


def gate(**over):
    g = json.loads(json.dumps(GATE_PASS))
    g.update(over)
    return g


def rec(leg_name, full=True, **over):
    r = sc.build_record(
        leg=leg_name, source_sha=SHA, run_id=RUN, run_attempt=ATTEMPT,
        install_outcome="success" if full else "failure",
        provenance_outcome="success" if full else "skipped",
        credential_available="true" if full else "false",
    )
    r.update(over)
    return r


def q(records, gate=GATE_PASS, **kw):
    args = dict(records=records, expected_legs=LEGS, gate_result=gate,
                source_sha=SHA, run_id=RUN, run_attempt=ATTEMPT)
    args.update(kw)
    return sc.qualify(**args)


# ---- leg classification is derived from step outcomes -----------------------

# The complete Cartesian product: 4 install x 4 provenance x 2 credential = 32.
# Exactly two cells are not BLOCKED.
_LEGIT = {
    ("success", "success", "true"): (sc.FULL, "INSTALLED_AND_PROVENANCE_VERIFIED"),
    ("failure", "skipped", "false"): (sc.DEGRADED, "CREDENTIAL_UNAVAILABLE"),
}
_EXPECTED_BLOCKED_REASON = {
    ("success", "success", "false"): "FULL_WITHOUT_CREDENTIAL",
    ("failure", "skipped", "true"): "INSTALL_FAILED_WITH_CREDENTIAL",
    ("success", "failure"): "PINNED_PROVENANCE_FAILED",
    ("success", "skipped"): "UNREACHABLE_UNDER_WORKFLOW",
    ("failure", "success"): "UNREACHABLE_UNDER_WORKFLOW",   # Syn's finding
    ("failure", "failure"): "UNREACHABLE_UNDER_WORKFLOW",
    ("skipped", "success"): "INSTALL_NEVER_RAN",
    ("skipped", "failure"): "INSTALL_NEVER_RAN",
    ("skipped", "skipped"): "INSTALL_NEVER_RAN",
}
_ALL = [(i, p, c) for i in sc._STEP_OUTCOMES for p in sc._STEP_OUTCOMES for c in ("true", "false")]


def _expected(i, p, c):
    if (i, p, c) in _LEGIT:
        return _LEGIT[(i, p, c)]
    if "cancelled" in (i, p):
        return sc.BLOCKED, "INTERRUPTED"
    return sc.BLOCKED, _EXPECTED_BLOCKED_REASON.get((i, p, c)) or _EXPECTED_BLOCKED_REASON[(i, p)]


def test_outcome_table_is_exhaustive():
    assert len(_ALL) == 32
    assert set(sc.OUTCOME_TABLE) == {(i, p) for i in sc._STEP_OUTCOMES for p in sc._STEP_OUTCOMES}
    not_blocked = [k for k in _ALL if sc.classify_outcomes(*k)[0] != sc.BLOCKED]
    assert sorted(not_blocked) == sorted(_LEGIT)


@pytest.mark.parametrize("install, prov, cred", _ALL)
def test_every_outcome_combination(install, prov, cred):
    want = _expected(install, prov, cred)
    assert sc.classify_outcomes(install, prov, cred) == want
    r = sc.build_record(leg="3.12", source_sha=SHA, run_id=RUN, run_attempt=ATTEMPT,
                        install_outcome=install, provenance_outcome=prov, credential_available=cred)
    assert (r["classification"], r["reason"]) == want
    # Put that leg next to a genuine FULL leg: only the two legitimate cells
    # can avoid BLOCKED, and only (success, success, true) can reach FULL.
    out = q({"3.10": rec("3.10"), "3.12": r})
    if want[0] == sc.BLOCKED:
        assert out["qualification"] == sc.BLOCKED and out["legs"]["3.12"] == sc.BLOCKED
        assert "CLASSIFICATION_LEG_BLOCKED:3.12:%s" % want[1] in out["reasons"]
    else:
        assert out["qualification"] == want[0] and out["reasons"] == []
    assert out["fullSecurityGate"] is ((install, prov, cred) == ("success", "success", "true"))


@pytest.mark.parametrize("install, prov, cred", [k for k in _ALL if k not in _LEGIT])
def test_relabelling_a_blocked_cell_is_a_contradiction(install, prov, cred):
    r = sc.build_record(leg="3.12", source_sha=SHA, run_id=RUN, run_attempt=ATTEMPT,
                        install_outcome=install, provenance_outcome=prov, credential_available=cred)
    for label, reason in ((sc.FULL, "INSTALLED_AND_PROVENANCE_VERIFIED"), (sc.DEGRADED, "CREDENTIAL_UNAVAILABLE")):
        forged = dict(r, classification=label, reason=reason)
        out = q({"3.10": rec("3.10"), "3.12": forged})
        assert out["qualification"] == sc.BLOCKED
        assert "CLASSIFICATION_CONTRADICTS_OUTCOMES:3.12" in out["reasons"]


@pytest.mark.parametrize("field, value", [
    ("leg", "3.12; rm"), ("source_sha", "abc"), ("run_id", "0"), ("run_attempt", ""),
    ("install_outcome", ""), ("provenance_outcome", "maybe"),
    ("credential_available", ""), ("credential_available", "True"), ("credential_available", "1"),
])
def test_record_rejects_malformed_inputs(field, value):
    kw = dict(leg="3.12", source_sha=SHA, run_id=RUN, run_attempt=ATTEMPT,
              install_outcome="success", provenance_outcome="success", credential_available="true")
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
    out = q({l: rec(l) for l in LEGS}, gate=gate(decision=decision))
    assert out["qualification"] == sc.BLOCKED


def test_control_gate_for_other_sha_blocks():
    out = q({l: rec(l) for l in LEGS}, gate=gate(sourceSha=OTHER_SHA))
    assert out["qualification"] == sc.BLOCKED and "CONTROL_GATE_STALE_SHA" in out["reasons"]


# ---- stale or fabricated control-level PASS -----------------------------------

@pytest.mark.parametrize("over, code", [
    ({"runAttempt": "2"}, "CONTROL_GATE_STALE_ATTEMPT"),       # same commit, other attempt
    ({"runId": "49640109675"}, "CONTROL_GATE_STALE_RUN"),      # same commit, other run
    ({"runId": None, "runAttempt": None}, "CONTROL_GATE_STALE_RUN"),   # pre-binding result
])
def test_control_pass_from_another_attempt_or_run_blocks(over, code):
    g = gate(**over)
    out = q({l: rec(l) for l in LEGS}, gate=g)
    assert out["qualification"] == sc.BLOCKED and code in out["reasons"]
    assert out["fullSecurityGate"] is False


def test_bare_fabricated_pass_blocks():
    out = q({l: rec(l) for l in LEGS},
            gate={"decision": "PASS", "sourceSha": SHA, "runId": RUN, "runAttempt": ATTEMPT})
    assert out["qualification"] == sc.BLOCKED
    assert "CONTROL_GATE_PASS_WITHOUT_RESULTS" in out["reasons"]


@pytest.mark.parametrize("over, code", [
    ({"results": [{"control_id": "A", "status": "not_verified"}]}, "CONTROL_GATE_PASS_INCONSISTENT_RESULTS"),
    ({"results": [{"control_id": "A", "status": "fail"}]}, "CONTROL_GATE_PASS_INCONSISTENT_RESULTS"),
    ({"results": [{"control_id": "A", "status": "not_applicable"}]}, "CONTROL_GATE_PASS_WITHOUT_ANY_PASSING_CONTROL"),
    ({"results": ["pass"]}, "CONTROL_GATE_PASS_INCONSISTENT_RESULTS"),
    ({"blockingControls": ["VIBE1-02"]}, "CONTROL_GATE_PASS_WITH_BLOCKING"),
    ({"counts": {"pass": 2, "not_verified": 1}}, "CONTROL_GATE_PASS_WITH_BLOCKING"),
])
def test_internally_inconsistent_pass_blocks(over, code):
    out = q({l: rec(l) for l in LEGS}, gate=gate(**over))
    assert out["qualification"] == sc.BLOCKED and code in out["reasons"]


def test_non_object_gate_blocks():
    out = q({l: rec(l) for l in LEGS}, gate=["PASS"])
    assert out["qualification"] == sc.BLOCKED and "CONTROL_GATE_NOT_OBJECT" in out["reasons"]


def test_control_pass_and_release_full_stay_distinct():
    out = q({"3.10": rec("3.10"), "3.12": rec("3.12", False)})
    assert out["controlDecision"] == "PASS" and out["qualification"] == sc.DEGRADED
    assert out["fullSecurityGate"] is False


def test_real_gate_evaluate_output_binds_run_and_attempt(tmp_path):
    ev = tmp_path / "e.json"
    subprocess.run([sys.executable, "-m", "capt_runtime.security_evidence", "--source-sha", SHA,
                    "--verifier", "t", "--output", str(ev)], cwd=REPO, check=True, capture_output=True)
    out = tmp_path / "g.json"
    subprocess.run([sys.executable, "-m", "capt_runtime.security_gate", "evaluate",
                    "--profile", "security/profiles/capt-core.json", "--evidence", str(ev),
                    "--source-sha", SHA, "--run-id", RUN, "--run-attempt", ATTEMPT, "--output", str(out)],
                   cwd=REPO, capture_output=True, check=False)
    g = json.loads(out.read_text())
    assert (g["sourceSha"], g["runId"], g["runAttempt"]) == (SHA, RUN, ATTEMPT)
    # No evidence supplied: the real gate is BLOCKED, and so is the qualification.
    assert g["decision"] == "BLOCKED"
    assert q({l: rec(l) for l in LEGS}, gate=g)["qualification"] == sc.BLOCKED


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
    ({"reason": "INSTALLED_AND_PROVENANCE_VERIFIED"}, "CLASSIFICATION_CONTRADICTS_OUTCOMES"),
    ({"credentialAvailable": "true"}, "CLASSIFICATION_CONTRADICTS_OUTCOMES"),   # flips the derived reason
    ({"credentialAvailable": "yes"}, "CLASSIFICATION_OUTCOME_INVALID"),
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
                        "--install-outcome", "failure", "--provenance-outcome", "skipped",
                        "--credential-available", "false"],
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
        "CREDENTIAL_AVAILABLE: ${{ steps.ate_credential.outputs.available || 'false' }}",
        '--credential-available "$CREDENTIAL_AVAILABLE"',
        "id: anti_token_provenance",
        "if: steps.anti_token.outcome == 'success'",
        '--run-id "${{ github.run_id }}" --run-attempt "${{ github.run_attempt }}"',
        "rm -f security-gate-result.json security-evidence.json security-qualification.json",
    ):
        assert needle in text, needle


# ---- private dependency credential wiring --------------------------------------

_SAME_REPO = "(github.event_name != 'pull_request' || github.event.pull_request.head.repo.full_name == github.repository)"
_PIN = "b68adac7311b2315d992592b479e6761aa9dc856"
# Published fingerprints (github/docs data/reusables/ssh/fingerprints.md).
_GITHUB_FINGERPRINTS = {
    "ssh-ed25519": "SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU",
    "ecdsa-sha2-nistp256": "SHA256:p2QAMXNIC1TJYWeIOttrVc98/R1BUFWu3/LiyKgUfQM",
    "ssh-rsa": "SHA256:uNiVztksCsDhcc0u9e8BujQXVUpKZIDTMczCvj3tD2s",
}


def _python_steps():
    import yaml
    return yaml.safe_load(_wf())["jobs"]["python"]["steps"]


def _step(steps, sid):
    return next(s for s in steps if s.get("id") == sid)


def test_deploy_key_only_reaches_the_install_step_and_only_same_repo():
    import yaml
    wf = yaml.safe_load(_wf())
    assert list(wf.get(True, wf.get("on"))) == ["pull_request", "push"]   # never pull_request_target
    assert wf["permissions"] == {"contents": "read"}
    users = []
    for job, spec in wf["jobs"].items():
        for s in spec.get("steps", []):
            blob = json.dumps(s)
            if "ANTI_TOKEN_EXTRACTION_DEPLOY_KEY" in blob:
                users.append((job, s.get("id")))
                for v in s.get("env", {}).values():
                    if "ANTI_TOKEN_EXTRACTION_DEPLOY_KEY" in str(v):
                        assert str(v).startswith("${{ " + _SAME_REPO), v
                assert "ANTI_TOKEN_EXTRACTION_DEPLOY_KEY" not in str(s.get("run", ""))
    assert sorted(users) == [("python", "anti_token"), ("python", "ate_credential")]


def test_install_step_pins_commit_and_host_and_never_echoes_key():
    run = _step(_python_steps(), "anti_token")["run"]
    assert "git+ssh://git@github.com/knowurknottty/anti-token-extraction.git@%s" % _PIN in run
    assert "git+https://" not in run
    for needle in ("StrictHostKeyChecking=yes", "UserKnownHostsFile=$ate_dir/known_hosts",
                   "GlobalKnownHostsFile=/dev/null", "IdentitiesOnly=yes", "BatchMode=yes",
                   "cp security/ci/github_known_hosts", "umask 077", "trap 'rm -rf \"$ate_dir\"' EXIT",
                   "--no-cache-dir", "set -euo pipefail", "unset ATE_DEPLOY_KEY"):
        assert needle in run, needle
    assert "StrictHostKeyChecking=no" not in run and "accept-new" not in run and "ssh-keyscan" not in run
    for line in run.splitlines():
        if "ATE_DEPLOY_KEY" in line:
            assert "echo" not in line and "::" not in line, line
    assert _step(_python_steps(), "anti_token").get("continue-on-error") is True


def test_missing_credential_fails_install_step_so_leg_is_degraded_not_full():
    run = _step(_python_steps(), "anti_token")["run"]
    head = run.split("ate_dir=", 1)[0]
    assert 'if [ "$ATE_CREDENTIAL" != "true" ] || [ -z "$ATE_DEPLOY_KEY" ]' in head and "exit 1" in head
    # failure + skipped provenance + credential false is the one DEGRADED cell.
    assert sc.classify_outcomes("failure", "skipped", "false") == (sc.DEGRADED, "CREDENTIAL_UNAVAILABLE")


def test_legacy_indicator_requires_provenance_too():
    run = _step(_python_steps(), "security_gate")["run"]
    assert 'steps.anti_token_provenance.outcome }}" = "success"' in run


def test_pinned_known_hosts_match_published_fingerprints():
    import base64
    import hashlib
    lines = (REPO / "security/ci/github_known_hosts").read_text().split("\n")
    seen = {}
    for line in filter(None, lines):
        host, kind, key = line.split()
        assert host == "github.com"
        digest = base64.b64encode(hashlib.sha256(base64.b64decode(key)).digest()).decode().rstrip("=")
        seen[kind] = "SHA256:" + digest
    assert seen == _GITHUB_FINGERPRINTS


def test_workflow_gate_qualifies_every_leg_and_fails_closed():
    text = _wf()
    assert "--expect-leg 3.10 --expect-leg 3.12" in text
    assert 'LEG_310: ${{ needs.python.outputs.classification_py310 }}' in text
    assert 'LEG_312: ${{ needs.python.outputs.classification_py312 }}' in text
    assert "security-qualification.json" in text
    assert "steps.qualification.outputs.qualification == 'BLOCKED'" in text
    assert "steps.qualification.outputs.qualification == ''" in text
    assert "This green run is NOT a FULL_SECURITY_GATE" in text
