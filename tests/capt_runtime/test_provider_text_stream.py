"""Approved narrow streaming, encrypted partial evidence and offline crash tests."""
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys

import pytest

from capt_runtime import http_client
from capt_runtime.cohort_contract import normalize_cohort_spec
from capt_runtime.composition import create_runtime
from capt_runtime.drivers.provider import ProviderDriverFailure
from capt_runtime.errors import IntegrityViolation
from capt_runtime.provider_text_stream import TRANSPORT, TextStream, StreamInvalid
from desktop.capt_runtime_service import RuntimeQueryService
from test_vault_attempt_observations import driver, Response
from test_durable_provider_ceiling import _meta
from test_prompt_approval_binding import meta
from capt_runtime.prompt_approval import request_model_prompt_approval


def spec():
    return {"cohortId": "stream-test", "configurationId": "test", "vesselsPerCohort": 2,
            "maxPhysicalProviderRequests": 1, "responseTransport": TRANSPORT}


def dstream(rt, tmp, rid):
    d = driver(rt, tmp, rid)
    d.base_url = "https://openrouter.ai/api/v1"
    d.cohort_spec = spec()
    d._text_capture_writer = rt.store.append_provider_text_capture
    return d


def frame(content=None, *, finish=None, usage=None, gen="gen-v1", extra=None):
    delta = {"content": content}
    delta.update(extra or {})
    data = {"id": gen, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
    if usage is not None:
        data["usage"] = usage
    return b"data: " + json.dumps(data, ensure_ascii=False).encode() + b"\r\n\r\n"


def response(parts, gen="gen-v1"):
    r = Response(parts, generation=gen)
    r.headers["Content-Type"] = "text/event-stream; charset=utf-8"
    return r


def post(d, rid):
    return d._post_json(rid, d.base_url + "/chat/completions",
                        {"messages": [{"role": "user", "content": "fixture"}], "stream": False},
                        {}, allow_text_stream=True)


def test_real_store_stream_exact_text_and_usage(tmp_path, monkeypatch):
    rt = create_runtime(str(tmp_path / "ledger.db"))
    rid = "dr-stream-ok"
    try:
        d = dstream(rt, tmp_path, rid)
        wire = b": KEEPALIVE\r\n\r\n" + frame("α", extra={"reasoning":"PRIVATE_THOUGHT"}) + frame(" beta\n") + frame(finish="stop") + frame("", finish="stop", usage={"prompt_tokens": 4, "completion_tokens": 3, "cost": .001}) + b"data: [DONE]\n\n"
        # Split UTF-8, CRLF and SSE delimiters at every byte.
        r = response([wire[i:i+1] for i in range(len(wire))])
        seen = []
        def open_url(req, **kwargs):
            seen.append(json.loads(req.data))
            assert req.get_header("Accept") == "text/event-stream"
            return r
        monkeypatch.setattr(http_client, "open_url", open_url)
        data = post(d, rid)
        assert len(seen) == 1 and seen[0]["stream"] is True
        assert data["choices"][0]["message"]["content"] == "α beta\n"
        assert r.closed
        saved = rt.store.get_provider_text_capture(rid, 1)
        assert saved["text"] == "α beta\n"
        assert saved["textDigest"] == "sha256:" + hashlib.sha256(saved["text"].encode()).hexdigest()
        assert saved["classification"] == "quarantined_unverified" and not saved["completionProven"]
        usage = rt.store.get_provider_attempt_usage(rid)
        assert usage["reportedCostUsd"] == .001 and usage["requestsWithUnknownCost"] == 0
        assert usage["attempts"][0]["responsePrefixDigest"] == "sha256:" + hashlib.sha256(wire).hexdigest()
        assert "PRIVATE_THOUGHT" not in str(saved)
        assert "PRIVATE_THOUGHT" not in str(usage)
        # No new public raw-text retrieval operation.
        q = RuntimeQueryService(rt.store).handle({"op":"provider_text_capture", "driverRunId": rid, "attempt":1})
        assert not q["ok"]
        status = RuntimeQueryService(rt.store).handle({"op":"provider_text_capture_status", "driverRunId":rid, "attempt":1})
        assert status["ok"] and status["result"]["textDigest"] == saved["textDigest"]
        assert "text" not in status["result"] and "beta" not in str(status["result"])
        with pytest.raises(IntegrityViolation):
            rt.store.append_provider_text_capture(rid, 1, "late")
    finally:
        rt.close()


@pytest.mark.parametrize("tail", [[], [OSError("private upstream message")],
    [b'data: {"error":{"message":"RAW_ERROR_SECRET"}}\n\n'],
    [frame("bad", gen="gen-other")],
    [frame(extra={"tool_calls":[{"function":{"arguments":"SECRET_TOOL"}}]})]])
def test_interruption_keeps_only_committed_visible_content(tmp_path, monkeypatch, tail):
    db = str(tmp_path / "ledger.db")
    rt = create_runtime(db)
    rid = "dr-stream-loss"
    try:
        d = dstream(rt, tmp_path, rid)
        monkeypatch.setattr(http_client, "open_url", lambda *a, **k: response([frame("preserved visible"), *tail]))
        with pytest.raises(ProviderDriverFailure):
            post(d, rid)
        assert rt.store.require_state("driverrun-" + rid)["dispatchBoundary"] == "response_started"
        rt.service.transition_driver_run(rid, "lost", _meta(rid, 99))
    finally:
        rt.close()
    rt = create_runtime(db)
    try:
        c = rt.store.get_provider_text_capture(rid, 1)
        assert c["text"] == "preserved visible" and not c["completionProven"]
        assert rt.store.get_provider_attempt_usage(rid)["requestsWithUnknownCost"] == 1
    finally:
        rt.close()
    assert b"preserved visible" not in Path(db).read_bytes()
    assert b"RAW_ERROR_SECRET" not in Path(db).read_bytes()


def test_finish_usage_without_done_keeps_reported_cost_but_not_success(tmp_path, monkeypatch):
    rt = create_runtime(str(tmp_path / "ledger.db"))
    try:
        rid = "dr-usage-no-done"
        d = dstream(rt, tmp_path, rid)
        r = response([frame("answer"), frame(finish="stop"),
                      frame("", finish="stop", usage={"prompt_tokens": 4, "completion_tokens": 3, "cost": .02})])
        monkeypatch.setattr(http_client, "open_url", lambda *a, **k: r)
        with pytest.raises(ProviderDriverFailure):
            post(d, rid)
        assert rt.store.require_state("driverrun-" + rid)["dispatchBoundary"] == "response_started"
        assert rt.store.get_provider_attempt_usage(rid)["reportedCostUsd"] == .02
        assert d.governor.snapshot()["consumedCostUsd"] == .02
        assert rt.store.get_provider_text_capture(rid, 1)["text"] == "answer"
    finally:
        rt.close()


def test_credential_echo_cross_event_fails_before_secret_persistence(tmp_path, monkeypatch):
    rt = create_runtime(str(tmp_path / "ledger.db"))
    try:
        rid = "dr-credential"
        d = dstream(rt, tmp_path, rid)
        d.api_key = "synthetic-credential-example"
        monkeypatch.setattr(http_client, "open_url", lambda *a, **k:
            response([frame("answer synthetic-"), frame("credential-example")]))
        with pytest.raises(ProviderDriverFailure):
            post(d, rid)
        assert rt.store.get_provider_text_capture(rid, 1)["text"] == "answer "
    finally:
        rt.close()


def test_approval_transport_is_digest_bound_and_invalid_pairings_rejected(tmp_path):
    def plan(db, cohort):
        rt = create_runtime(str(tmp_path / db))
        try:
            return request_model_prompt_approval(rt.service, {
                "requestId":"stream-approval", "missionId":"m-stream", "taskId":"t-stream",
                "driverRunId":"dr-stream", "objective":"Analyze", "targetRoot":str(tmp_path),
                "provider":"openrouter", "model":"fixture", "cohortSpec":cohort,
            }, meta("stream-cmd", "human", "stream-key"))
        finally:
            rt.close()
    json_spec = {k:v for k,v in spec().items() if k != "responseTransport"}
    a = plan("a.db", json_spec)
    b = plan("b.db", spec())
    assert a["promptAssemblyDigest"] != b["promptAssemblyDigest"]
    assert b["cohortSpec"]["responseTransport"] == TRANSPORT
    with pytest.raises(ValueError):
        normalize_cohort_spec({**spec(), "maxPhysicalProviderRequests":2})
    with pytest.raises(ValueError):
        normalize_cohort_spec({**spec(), "outputModality":"image"})


@pytest.mark.parametrize("mode", ["wrong_url", "no_writer", "tool_path", "tool_payload"])
def test_stream_guard_refuses_before_request_slot(tmp_path, monkeypatch, mode):
    rt = create_runtime(str(tmp_path / "ledger.db"))
    try:
        rid = "dr-stream-refused"
        d = dstream(rt, tmp_path, rid)
        calls = []
        monkeypatch.setattr(http_client, "open_url", lambda *a, **k: calls.append(a))
        if mode == "wrong_url":
            d.base_url = "https://fixture.invalid"
        if mode == "no_writer":
            d._text_capture_writer = None
        body = {"messages":[{"role":"user", "content":"fixture"}]}
        if mode == "tool_payload":
            body["tools"] = []
        with pytest.raises(ProviderDriverFailure):
            d._post_json(rid, d.base_url + "/chat/completions", body, {}, allow_text_stream=mode != "tool_path")
        assert not calls and rt.store.require_state("driverrun-" + rid).get("providerHttpRequestAttempts", 0) == 0
    finally:
        rt.close()


def test_parser_rejects_duplicate_fields_and_done_without_finish():
    for bad in (b'data: {"id":"gen-v1","id":"gen-v1","choices":[]}\n\n', b"data: [DONE]\n\n"):
        c = TextStream(None, lambda x: None)
        with pytest.raises(StreamInvalid):
            c.feed(bad)


def test_kill_after_encrypted_visible_append(tmp_path):
    db = str(tmp_path / "ledger.db")
    code = r"""
import sys,os,signal
from pathlib import Path
sys.path.insert(0,sys.argv[1]);sys.path.insert(0,sys.argv[1]+"/tests/capt_runtime")
from test_provider_text_stream import dstream,response,frame,post
from capt_runtime.composition import create_runtime
from capt_runtime import http_client
def deny(event,args):
    if event.startswith("socket.") or event in {"subprocess.Popen","os.system","os.exec","os.posix_spawn"}:
        raise RuntimeError("offline child")
sys.addaudithook(deny)
rt=create_runtime(sys.argv[2])
rid="dr-text-kill"
d=dstream(rt,Path(sys.argv[3]),rid)
http_client.open_url=lambda *a,**k:response([frame("persisted"),frame("unread")])
def write(r,n,text):
    rt.store.append_provider_text_capture(r,n,text)
    os.kill(os.getpid(),signal.SIGKILL)
d._text_capture_writer=write
post(d,rid)
"""
    r = subprocess.run([sys.executable, "-c", code, str(Path.cwd()), db, str(tmp_path)],
                       env=dict(os.environ), timeout=15, capture_output=True)
    assert r.returncode == -signal.SIGKILL, r.stderr.decode()
    rt = create_runtime(db)
    try:
        assert rt.store.get_provider_text_capture("dr-text-kill", 1)["text"] == "persisted"
        assert rt.store.get_provider_attempt_usage("dr-text-kill")["requestsWithUnknownCost"] == 1
        rt.store.verify_chain()
    finally:
        rt.close()


def test_short_credential_prefix_is_released_on_normal_done(tmp_path, monkeypatch):
    rt = create_runtime(str(tmp_path / "ledger.db"))
    try:
        rid = "dr-credential-prefix"
        d = dstream(rt, tmp_path, rid)
        d.api_key = "abc123"
        r = response([frame("ends in ab"), frame(finish="stop"),
                      frame("", finish="stop", usage={"cost": .02}), b"data: [DONE]\n\n"])
        monkeypatch.setattr(http_client, "open_url", lambda *a, **k: r)
        assert post(d, rid)["choices"][0]["message"]["content"] == "ends in ab"
        assert rt.store.get_provider_text_capture(rid, 1)["text"] == "ends in ab"
        assert d.governor.snapshot()["consumedCostUsd"] == .02
    finally:
        rt.close()


def test_kill_after_accounting_observation_retains_known_cost(tmp_path):
    db = str(tmp_path / "ledger.db")
    code = r"""
import sys,os,signal
from pathlib import Path
sys.path.insert(0,sys.argv[1]);sys.path.insert(0,sys.argv[1]+"/tests/capt_runtime")
from test_provider_text_stream import dstream,response,frame,post
from capt_runtime.composition import create_runtime
from capt_runtime import http_client
def deny(event,args):
    if event.startswith("socket.") or event in {"subprocess.Popen","os.system","os.exec","os.posix_spawn"}:
        raise RuntimeError("offline child")
sys.addaudithook(deny)
rt=create_runtime(sys.argv[2])
rid="dr-cost-kill"
d=dstream(rt,Path(sys.argv[3]),rid)
http_client.open_url=lambda *a,**k:response([frame("persisted"),frame(finish="stop"),frame("", finish="stop", usage={"prompt_tokens":1,"completion_tokens":2,"cost":.03}),b"data: [DONE]\n\n"])
def observe(r,n,record):
    rt.store.observe_provider_attempt(r,n,record)
    if record["stage"] == "accounting":
        os.kill(os.getpid(),signal.SIGKILL)
d._attempt_observer=observe
post(d,rid)
"""
    r = subprocess.run([sys.executable, "-c", code, str(Path.cwd()), db, str(tmp_path)],
                       env=dict(os.environ), timeout=15, capture_output=True)
    assert r.returncode == -signal.SIGKILL, r.stderr.decode()
    rt = create_runtime(db)
    try:
        usage = rt.store.get_provider_attempt_usage("dr-cost-kill")
        assert usage["reportedCostUsd"] == .03
        assert usage["interruptedAccountingObservations"] == 1
        assert usage["completeUsageObservations"] == 0 and not usage["billingVerified"]
        assert rt.store.require_state("driverrun-dr-cost-kill")["dispatchBoundary"] == "response_started"
    finally:
        rt.close()


def test_quarantine_chain_detects_deleted_tail(tmp_path, monkeypatch):
    rt = create_runtime(str(tmp_path / "ledger.db"))
    try:
        rid = "dr-tamper"
        d = dstream(rt, tmp_path, rid)
        monkeypatch.setattr(http_client, "open_url", lambda *a, **k: response([frame("one"), frame("two")]))
        with pytest.raises(ProviderDriverFailure):
            post(d, rid)
        assert rt.store.get_provider_text_capture(rid, 1)["text"] == "onetwo"
        # Deliberate test-only tampering of the non-authoritative projection.
        with rt.store.transaction() as c:
            c.execute("DELETE FROM provider_text_capture_parts WHERE driver_run_id=? AND attempt=1 AND seq=2", (rid,))
        with pytest.raises(IntegrityViolation, match="HEAD"):
            rt.store.get_provider_text_capture(rid, 1)
    finally:
        rt.close()


@pytest.mark.parametrize("completed", [True, False])
def test_driver_submit_only_promotes_completed_transport_to_artifact(tmp_path, monkeypatch, completed):
    import asyncio
    rt = create_runtime(str(tmp_path / "ledger.db"))
    try:
        rid = "dr-submit"
        d = dstream(rt, tmp_path, rid)
        d.runs.pop(rid)
        d.dispatch_prompt = "approved fixture"
        # The production path makes a non-inference model preflight; replace
        # both that and the actual HTTP transport with offline fixtures.
        monkeypatch.setattr("capt_runtime.drivers.provider.verify_openrouter_model", lambda *a, **k: None)
        wire = [frame("visible answer")]
        if completed:
            wire += [frame(finish="stop"), frame("", finish="stop", usage={"cost":.02}), b"data: [DONE]\n\n"]
        seen = []
        def open_url(req, **kwargs):
            seen.append(json.loads(req.data))
            return response(wire)
        monkeypatch.setattr(http_client, "open_url", open_url)
        work = {"driverRunId":rid, "missionId":"m-budget", "taskId":"t-budget",
                "contextSlice":{"budgets":{"maxSeconds":5}}, "submittedAt":"2026-12-27T00:00:00Z"}
        if completed:
            result = asyncio.run(d.submit(work))
            assert result["dispatchBoundary"] == "result_persisted"
            assert result["diagnostics"]["responseDigest"] == "sha256:" + hashlib.sha256(b"visible answer").hexdigest()
            assert Path(result["artifactCandidate"]["artifactPath"]).exists()
        else:
            with pytest.raises(ProviderDriverFailure):
                asyncio.run(d.submit(work))
            assert not list(tmp_path.glob("provider-analysis-*"))
            assert rt.store.require_state("driverrun-" + rid)["dispatchBoundary"] == "response_started"
        assert len(seen) == 1 and seen[0]["stream"] is True
        assert rt.store.get_provider_text_capture(rid, 1)["text"] == "visible answer"
    finally:
        rt.close()


def test_deadline_after_accounting_keeps_observation_and_closes(tmp_path, monkeypatch):
    import threading
    import time
    rt = create_runtime(str(tmp_path / "ledger.db"))
    release = threading.Event()
    closed = threading.Event()
    try:
        rid = "dr-timeout-accounted"
        d = dstream(rt, tmp_path, rid)
        d._request_deadlines[rid] = time.monotonic() + .5
        r = response([frame("answer"), frame(finish="stop"), frame("", finish="stop", usage={"cost":.04})])
        read = r.read1
        def hanging_read(size):
            part = read(size)
            if part:
                return part
            release.wait(2)
            return b""
        def close():
            closed.set()
            release.set()
        r.read1 = hanging_read
        r.close = close
        monkeypatch.setattr(http_client, "open_url", lambda *a, **k: r)
        with pytest.raises(ProviderDriverFailure) as err:
            post(d, rid)
        assert err.value.diagnostic_code == "PROVIDER_TIMEOUT"
        assert closed.wait(1)
        assert rt.store.get_provider_attempt_usage(rid)["reportedCostUsd"] == .04
        assert rt.store.get_provider_attempt_usage(rid)["interruptedAccountingObservations"] == 1
        assert rt.store.get_provider_text_capture(rid, 1)["text"] == "answer"
        assert rt.store.require_state("driverrun-" + rid)["dispatchBoundary"] == "response_started"
    finally:
        release.set()
        rt.close()
