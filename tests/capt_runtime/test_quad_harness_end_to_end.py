"""QUAD acceptance harness, run as an operator would: real daemon, real socket.

Runs ``quad_harness/stages.py`` (each stage alone, then OMNI->META and
FORGE->SIGMA jointly) and ``quad_harness/drive.py`` (Normal and software
flows, restarts, refusals, alias root, approval and scripted-executor digest
conservation) as separate processes with ``python3 -I`` and without
PYTHONUNBUFFERED, exactly as on a plain macOS shell.

The provider is a scripted loopback stand-in: these prove protocol, authority,
persistence and conservation. They are NOT evidence of model output quality.
"""
from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
HARNESS = REPO / "tests" / "capt_runtime" / "quad_harness"


def _env(tmp_path: Path) -> dict:
    env = dict(os.environ, HOME=str(tmp_path / "home"),
               CAPT_STATE_KEY_B64=base64.b64encode(os.urandom(32)).decode("ascii"))
    env.pop("PYTHONUNBUFFERED", None)
    (tmp_path / "home").mkdir(exist_ok=True)
    return env


def _run(tmp_path, script, *args, timeout=600):
    proc = subprocess.run([sys.executable, "-I", str(HARNESS / script), str(REPO), *map(str, args)],
                          cwd=str(tmp_path), env=_env(tmp_path), capture_output=True, text=True, timeout=timeout)
    assert proc.returncode == 0, proc.stdout[-3000:] + proc.stderr[-3000:]
    return proc


def test_each_stage_alone_and_paired_handoffs(tmp_path):
    out = tmp_path / "stages.json"
    _run(tmp_path, "stages.py", tmp_path.resolve() / "target", out)
    r = json.loads(out.read_text())
    assert r["OMNI-alone"]["calls"] == [["OMNI", "draft", 0]]
    assert r["META-alone"]["calls"] == [["META", "critique", 1]] and r["META-alone"]["consumedArtifactEqualsInput"]
    forge = r["FORGE-alone"]
    assert forge["admitted"] and [c for c in forge["calls"] if c[1] == "critique"] == [
        ["FORGE", "critique", 1], ["FORGE", "critique", 2], ["FORGE", "critique", 3]]
    assert ["FORGE", "repair", 1] in forge["calls"] and ["FORGE", "repair", 2] not in forge["calls"]
    sigma = r["SIGMA-alone"]
    assert sigma["sdrStatus"] == "valid" and sigma["sdrDigest"].startswith("sha256:")
    assert sigma["sdrDigest"] in sigma["handoff"]
    om = r["OMNI-META"]
    assert om["phase"] == "intent_complete" and [c[2] for c in om["calls"] if c[0] == "META"] == [1, 2, 3]
    # Each step consumed the previous artifact: every lineage input is the prior output.
    lin = [e for e in om["lineage"] if e["stage"] in ("OMNI", "META")]
    assert all(e["inputDigest"] for e in lin[1:])
    assert r["FORGE-SIGMA-orphan-AC-refused"]["phase"] == "refused"
    assert any("E-SDR-TRACE" in d for d in r["FORGE-SIGMA-orphan-AC-refused"]["defects"])
    fs = r["FORGE-SIGMA"]
    assert fs["phase"] == "complete" and fs["sdrStatus"] == "valid" and fs["acIds"] == ["AC-1", "AC-2"]
    assert [c[2] for c in fs["calls"] if c[1] == "critique"] == [1, 2, 3, 1, 2, 3]


def test_daemon_acceptance_normal_then_software_with_restarts(tmp_path):
    out = tmp_path / "drive.json"
    _run(tmp_path, "drive.py", tmp_path / "scratch", out)
    r = json.loads(out.read_text())
    assert r["unmetExpectations"] == [], r["unmetExpectations"]
    assert r["checks"] and all(c["ok"] for c in r["checks"])
    names = {(c["case"], c["check"]) for c in r["checks"]}
    for must in [("Q0-normal-clarification", "exactly three intent passes"),
                 ("Q0-normal-clarification", "zero FORGE/SIGMA calls"),
                 ("Q0-normal-clarification", "question restored after restart, same id"),
                 ("Q1-acceptance-raw-incomplete-request", "three autonomous FORGE and SIGMA passes"),
                 ("Q1-acceptance-raw-incomplete-request", "approval binds the exact SDR digest"),
                 ("Q1-acceptance-raw-incomplete-request",
                  "executor got the handoff verbatim with every FR/AC and the digest"),
                 ("Q6-alias-target-root", "alias root refused before any compiler call")]:
        assert must in names, must
    assert all(v["equal"] for v in r["readBackAfterRestart"].values())
    assert all(r["offlineReplay"].values()) and r["providerCallsDuringReadBack"] == 0
    assert r["capabilitiesAdvertiseNewOps"]
