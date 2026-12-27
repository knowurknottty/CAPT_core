"""Offline real ledger + provider driver attempt accounting witnesses."""
import hashlib
import json
import time

import pytest

from capt_runtime import provider_attempts as pa
from capt_runtime.composition import create_runtime
from capt_runtime.drivers.provider import ProviderDriver, ProviderDriverFailure
from capt_runtime.errors import IntegrityViolation
from capt_runtime.resource_governor import TokenCostGovernor
from desktop.capt_runtime_service import RuntimeQueryService
from test_durable_provider_ceiling import _meta, _run


class Response:
    def __init__(self, pieces, *, generation="gen-123-fixture"):
        self.pieces = iter(pieces)
        self.headers = {"X-Generation-Id": generation}
        self.closed = False

    def read1(self, size):
        x = next(self.pieces, b"")
        if isinstance(x, Exception):
            raise x
        return x

    def close(self):
        self.closed = True


def driver(runtime, tmp_path, rid, governor=None):
    svc = runtime.service
    svc.create_driver_run(_run(rid, 2), _meta(rid, 0))
    svc.transition_driver_run(rid, "submitted", _meta(rid, 1))
    svc.transition_driver_run(rid, "running", _meta(rid, 2))
    seq = 2

    def boundary(r, name):
        nonlocal seq
        seq += 1
        return svc.record_driver_dispatch_boundary(r, name, _meta(r, seq))

    d = ProviderDriver(str(tmp_path), provider_id="openrouter", model="fixture",
                       base_url="https://fixture.invalid/v1",
                       boundary_recorder=boundary,
                       attempt_observer=runtime.store.observe_provider_attempt,
                       governor=governor)
    d.runs[rid] = {"state": "running", "dispatchBoundary": "prepared"}
    d._request_deadlines[rid] = time.monotonic() + 10
    return d


def test_partial_transport_progress_survives_restart_and_unknown_cost(tmp_path, monkeypatch):
    db = str(tmp_path / "ledger.db")
    runtime = create_runtime(db)
    rid = "dr-vault-partial"
    partial = b'{"choices":[{"message":{"content":"partial fixture'
    response = Response([partial, OSError("secret upstream text")])
    monkeypatch.setattr("capt_runtime.http_client.open_url", lambda *a, **k: response)
    try:
        d = driver(runtime, tmp_path, rid)
        with pytest.raises(ProviderDriverFailure):
            d._post_json(rid, d.base_url + "/chat/completions", {}, {})
        assert response.closed
        assert d.governor.snapshot()["physicalRequestsWithoutUsage"] == 1
        runtime.service.transition_driver_run(rid, "lost", _meta(rid, 99))
    finally:
        runtime.close()
    reopened = create_runtime(db)
    try:
        query = RuntimeQueryService(reopened.store).handle({"op": "provider_attempt_usage", "driverRunId": rid})
        assert query["ok"]
        usage = query["result"]
        assert usage["physicalRequestsReserved"] == usage["requestsWithUnknownCost"] == 1
        assert usage["reportedCostUsd"] is None and not usage["billingVerified"]
        assert usage["attempts"][0]["generationId"] == "gen-123-fixture"
        assert usage["attempts"][0]["responseBytesObserved"] == len(partial)
        assert usage["attempts"][0]["responsePrefixDigest"] == "sha256:" + hashlib.sha256(partial).hexdigest()
        assert usage["attempts"][0]["stage"] == "body"
        assert "partial fixture" not in str(usage)
        assert "secret upstream text" not in str(usage)
        with pytest.raises(IntegrityViolation):
            reopened.store.observe_provider_attempt(rid, 1, pa.snapshot("reserved"))
    finally:
        reopened.close()


def test_per_run_usage_is_not_shared_session_delta(tmp_path, monkeypatch):
    rt = create_runtime(str(tmp_path / "ledger.db"))
    gov = TokenCostGovernor()
    try:
        a = driver(rt, tmp_path, "dr-a", gov)
        b = driver(rt, tmp_path, "dr-b", gov)
        payloads = iter([
            {"id": "gen-a", "usage": {"prompt_tokens": 4, "completion_tokens": 6, "cost": 0.03}},
            {"id": "gen-b", "usage": {"prompt_tokens": 1, "completion_tokens": 2, "cost": 0.12}},
            {"id": "gen-c", "usage": {"prompt_tokens": 7, "completion_tokens": 0}},
        ])
        def open_url(*a, **k):
            p = next(payloads)
            return Response([json.dumps(p).encode()], generation=p["id"])
        monkeypatch.setattr("capt_runtime.http_client.open_url", open_url)
        for d, rid in [(a, "dr-a"), (b, "dr-b"), (a, "dr-a")]:
            d._post_json(rid, d.base_url + "/chat/completions", {}, {})
        a_usage = rt.store.get_provider_attempt_usage("dr-a")
        b_usage = rt.store.get_provider_attempt_usage("dr-b")
        assert a_usage == a._run_usage("dr-a")
        assert b_usage == b._run_usage("dr-b")
        assert a_usage["reportedCostUsd"] == .03 and a_usage["requestsWithUnknownCost"] == 1
        assert a_usage["reportedPromptTokens"] == 11 and a_usage["reportedCompletionTokens"] == 6
        assert b_usage["reportedCostUsd"] == .12
        assert gov.snapshot()["consumedCostUsd"] == pytest.approx(.15)
        assert gov.snapshot()["physicalRequestsWithoutUsage"] == 0
        with pytest.raises(IntegrityViolation):
            rt.store.observe_provider_attempt("dr-a", 2, pa.snapshot("reserved"))
    finally:
        rt.close()


def test_no_headers_is_unknown_not_free(tmp_path, monkeypatch):
    rt = create_runtime(str(tmp_path / "ledger.db"))
    try:
        d = driver(rt, tmp_path, "dr-preheaders")
        def fail(*a, **k):
            raise TimeoutError("fixture")
        monkeypatch.setattr("capt_runtime.http_client.open_url", fail)
        with pytest.raises(ProviderDriverFailure):
            d._post_json("dr-preheaders", d.base_url + "/chat/completions", {}, {})
        u = rt.store.get_provider_attempt_usage("dr-preheaders")
        assert u["attempts"][0]["stage"] == "reserved"
        assert u["reportedCostUsd"] is None and u["requestsWithUnknownCost"] == 1
    finally:
        rt.close()


def test_generation_conflict_preserves_reported_cost_but_fails_call(tmp_path, monkeypatch):
    rt = create_runtime(str(tmp_path / "ledger.db"))
    try:
        rid = "dr-conflict"
        d = driver(rt, tmp_path, rid)
        response = Response([b'{"id":"gen-wrong","usage":{"prompt_tokens":2,"completion_tokens":3,"cost":0.01}}'])
        monkeypatch.setattr("capt_runtime.http_client.open_url", lambda *a, **k: response)
        with pytest.raises(ProviderDriverFailure, match="generation identity conflict"):
            d._post_json(rid, d.base_url + "/chat/completions", {}, {})
        u = rt.store.get_provider_attempt_usage(rid)
        assert u["attempts"][0]["identityConflict"] is True
        assert u["reportedCostUsd"] == .01
        assert d.governor.snapshot()["consumedCostUsd"] == .01
    finally:
        rt.close()


def test_usage_and_id_validation_does_not_turn_missing_or_invalid_values_into_zero():
    r = pa.snapshot("usage", generation="sk-secret-not-a-generation", prompt=True, completion=-1, cost=float("nan"))
    assert r["generationId"] is None
    assert r["reportedPromptTokens"] is None
    assert r["reportedCompletionTokens"] is None
    assert r["reportedCostUsd"] is None


def test_driver_transition_records_service_clock_not_stale_approval(tmp_path, monkeypatch):
    rt = create_runtime(str(tmp_path / "ledger.db"))
    try:
        rid = "dr-clock"
        d = driver(rt, tmp_path, rid)
        response = Response([b'{"usage":{"prompt_tokens":2,"completion_tokens":3,"cost":0.01}}'])
        monkeypatch.setattr("capt_runtime.http_client.open_url", lambda *a, **k: response)
        monkeypatch.setattr("capt_runtime.services._now_rfc3339", lambda: "2026-12-27T10:00:00Z")
        d._post_json(rid, d.base_url + "/chat/completions", {}, {})
        monkeypatch.setattr("capt_runtime.services._now_rfc3339", lambda: "2026-12-27T10:01:00Z")
        rt.service.transition_driver_run(rid, "completed", _meta(rid, 99))
        events = rt.store.read_stream("driverrun-" + rid)
        event = events[-1]
        assert event["eventType"] == "DriverRunStateChanged"
        assert event["occurredAt"] == "2026-12-27T10:01:00Z"
        assert events[-2]["payload"]["recordedAt"] == "2026-12-27T10:00:00Z"
    finally:
        rt.close()


def test_process_death_after_first_chunk_leaves_restart_witness(tmp_path):
    import os
    from pathlib import Path
    import signal
    import subprocess
    import sys

    db = str(tmp_path / "ledger.db")
    code = r"""
import os,sys,signal
from pathlib import Path
sys.path.insert(0,sys.argv[1])
sys.path.insert(0,sys.argv[1]+"/tests/capt_runtime")
from test_vault_attempt_observations import driver,Response
from capt_runtime.composition import create_runtime
from capt_runtime import http_client
def deny(event,args):
    if event.startswith("socket.") or event in {"subprocess.Popen","os.system","os.exec","os.posix_spawn"}:
        raise RuntimeError("offline child")
sys.addaudithook(deny)
rt=create_runtime(sys.argv[2])
rid="dr-killed"
d=driver(rt,Path(sys.argv[3]),rid)
http_client.open_url=lambda *a,**k:Response([b"first received bytes",b"never observed"])
def observe(r,n,record):
    rt.store.observe_provider_attempt(r,n,record)
    if record["stage"]=="body":
        os.kill(os.getpid(),signal.SIGKILL)
d._attempt_observer=observe
d._post_json(rid,d.base_url+"/chat/completions",{}, {})
"""
    run = subprocess.run([sys.executable, "-c", code, str(Path.cwd()), db, str(tmp_path)],
                         env=dict(os.environ), timeout=15, capture_output=True)
    assert run.returncode == -signal.SIGKILL, run.stderr.decode()
    rt = create_runtime(db)
    try:
        state = rt.store.require_state("driverrun-dr-killed")
        assert state["dispatchBoundary"] == "response_started"
        usage = rt.store.get_provider_attempt_usage("dr-killed")
        assert usage["physicalRequestsReserved"] == usage["requestsWithUnknownCost"] == 1
        assert usage["attempts"][0]["responseBytesObserved"] == len(b"first received bytes")
        assert usage["attempts"][0]["responsePrefixDigest"] == "sha256:" + hashlib.sha256(b"first received bytes").hexdigest()
        assert usage["reportedCostUsd"] is None
        rt.store.verify_chain()
    finally:
        rt.close()
