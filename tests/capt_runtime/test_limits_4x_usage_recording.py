"""Raised limits (2026-12-27) and the per-run record of use against them.

No network: a local HTTP fixture stands in for the provider, and the
OpenRouter catalog read is replaced by a stub.
"""
from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from capt_runtime import provider_model_preflight as preflight
from capt_runtime.drivers import provider as provider_module
from capt_runtime.drivers.provider import (
    DEFAULT_REQUEST_TIMEOUT_SECONDS,
    MAX_REQUEST_TIMEOUT_SECONDS,
    ProviderDriver,
    ProviderDriverFailure,
)
from capt_runtime.resource_governor import TokenCostGovernor


class _Usage(BaseHTTPRequestHandler):
    seen: dict = {}

    def do_POST(self):  # noqa: N802
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        self.__class__.seen = {"body": json.loads(raw)}
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({
            "choices": [{"message": {"content": "CAPT TEST"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 7, "cost": 0.0},
        }).encode())

    def log_message(self, format, *args):  # noqa: N802,A002
        return


def _serve():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Usage)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _work_order(rid: str, max_seconds=None) -> dict:
    slice_ = {"budgets": {"maxSeconds": max_seconds}} if max_seconds else {}
    return {"driverRunId": rid, "missionId": "m", "taskId": "t",
            "contextSlice": slice_, "submittedAt": "2026-12-27T00:00:00Z"}


def test_raised_governor_defaults():
    governor = TokenCostGovernor()
    assert governor.max_tokens_per_session == 4_000_000
    assert governor.max_output_tokens_per_request == 196_608
    # Spend and request ceilings are unchanged by this release.
    assert governor.max_cost_usd_per_session == 10.0
    assert governor.max_requests_per_session == 100


def test_raised_time_bounds():
    assert DEFAULT_REQUEST_TIMEOUT_SECONDS == 480.0
    assert MAX_REQUEST_TIMEOUT_SECONDS == 14_400.0
    assert ProviderDriver._work_order_timeout_seconds(
        {"contextSlice": {"budgets": {"maxSeconds": 20_000}}}
    ) == 14_400.0
    assert ProviderDriver._work_order_timeout_seconds(
        {"contextSlice": {"budgets": {"maxSeconds": 2_400}}}
    ) == 2_400.0
    assert preflight.PREFLIGHT_TIMEOUT_SECONDS == 24.0


def test_output_cap_uses_smaller_model_limit(tmp_path: Path):
    driver = ProviderDriver(str(tmp_path), provider_id="openrouter", model="a/b",
                            base_url="http://127.0.0.1:9/v1")
    driver.runs["dr-small"] = {"modelMaxCompletionTokens": 65_536}
    driver.runs["dr-big"] = {"modelMaxCompletionTokens": 943_718}
    driver.runs["dr-none"] = {}
    driver.runs["dr-bad"] = {"modelMaxCompletionTokens": True}
    assert driver._output_token_cap("dr-small") == 65_536
    assert driver._output_token_cap("dr-big") == 196_608
    assert driver._output_token_cap("dr-none") == 196_608
    assert driver._output_token_cap("dr-bad") == 196_608
    assert driver._output_token_cap() == 196_608


def test_completed_run_records_use_against_limits(tmp_path: Path):
    server = _serve()
    try:
        driver = ProviderDriver(str(tmp_path), provider_id="openrouter",
                                model="deepseek/deepseek-v4-flash-0731",
                                base_url=f"http://127.0.0.1:{server.server_port}/v1",
                                dispatch_prompt="minimal prompt")
        out = asyncio.run(driver.submit(_work_order("dr-usage", 2_400)))
    finally:
        server.shutdown()
    record = out["diagnostics"]["usageVsLimits"]
    assert record["promptTokens"] == 11
    assert record["completionTokens"] == 7
    assert record["outputTokenCapSent"] == 196_608
    assert record["governorMaxOutputTokens"] == 196_608
    assert record["sessionTokenCeiling"] == 4_000_000
    assert record["requestTimeoutBudgetSeconds"] == 2_400.0
    assert 0 <= record["elapsedSeconds"] < 60
    assert record["preflightTimeoutSeconds"] == 24.0
    # A non-catalog endpoint never runs the OpenRouter preflight.
    assert record["preflightSeconds"] is None
    assert record["modelMaxCompletionTokens"] is None
    assert _Usage.seen["body"]["max_tokens"] == 196_608


def test_catalog_limit_is_sent_and_recorded(monkeypatch, tmp_path: Path):
    calls = []

    def fake_verify(model, *, api_key, modality):
        calls.append(model)
        return {"model": model, "modality": "text", "available": True,
                "maxCompletionTokens": 65_536, "contextLength": 1_048_576}

    monkeypatch.setattr(provider_module, "verify_openrouter_model", fake_verify)
    driver = ProviderDriver(str(tmp_path), provider_id="openrouter",
                            model="tencent/hy4.1-flash",
                            base_url="https://openrouter.ai/api/v1",
                            api_key="fixture", dispatch_prompt="minimal prompt")
    sent = {}

    def fake_post(rid, url, body, headers, **_kw):
        sent.update(body)
        return {"choices": [{"message": {"content": "CAPT TEST"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 3, "cost": 0.0}}

    monkeypatch.setattr(driver, "_post_json", fake_post)
    out = asyncio.run(driver.submit(_work_order("dr-catalog")))
    assert calls == ["tencent/hy4.1-flash"]
    assert sent["max_tokens"] == 65_536
    record = out["diagnostics"]["usageVsLimits"]
    assert record["outputTokenCapSent"] == 65_536
    assert record["governorMaxOutputTokens"] == 196_608
    assert record["modelMaxCompletionTokens"] == 65_536
    assert record["modelContextLength"] == 1_048_576
    assert record["preflightSeconds"] is not None


def test_strict_charter_rejected_when_model_limit_too_small(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(provider_module, "verify_openrouter_model",
                        lambda model, **_kw: {"model": model, "modality": "text",
                                              "available": True, "maxCompletionTokens": 1_000})
    driver = ProviderDriver(str(tmp_path), provider_id="openrouter", model="a/b",
                            base_url="https://openrouter.ai/api/v1", api_key="fixture",
                            dispatch_prompt="minimal prompt")
    monkeypatch.setattr(driver, "_charter_minimum_output_tokens", lambda: 5_000)
    monkeypatch.setattr(driver, "_post_json",
                        lambda *a, **kw: pytest.fail("no inference past a failed budget"))
    with pytest.raises(ProviderDriverFailure) as failure:
        asyncio.run(driver.submit(_work_order("dr-charter")))
    assert failure.value.diagnostic_code == "PROVIDER_BUDGET_EXCEEDED"
    assert driver.runs["dr-charter"]["dispatchBoundary"] == "budget_rejected"


def test_preflight_receipt_carries_catalog_limits(monkeypatch):
    class _Resp:
        def __init__(self, payload):
            self.payload = json.dumps(payload).encode()

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return None

        def read(self, n=-1):
            return self.payload[:n]

    seen = []

    def fake(req, *, timeout):
        seen.append(timeout)
        if req.get_full_url().endswith("/endpoints"):
            return _Resp({"data": {"id": "a/b", "endpoints": [{"provider_name": "P"}]}})
        return _Resp({"data": {"id": "a/b", "context_length": 262_144,
                               "top_provider": {"max_completion_tokens": 235_929}}})

    monkeypatch.setattr(preflight.http_client, "open_url", fake)
    receipt = preflight.verify_openrouter_model("a/b", api_key="fixture")
    assert receipt == {"model": "a/b", "modality": "text", "available": True,
                       "maxCompletionTokens": 235_929, "contextLength": 262_144}
    assert seen == [24.0, 24.0]


def test_preflight_ignores_malformed_catalog_limits(monkeypatch):
    class _Resp:
        def __init__(self, payload):
            self.payload = json.dumps(payload).encode()

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return None

        def read(self, n=-1):
            return self.payload[:n]

    def fake(req, *, timeout):
        if req.get_full_url().endswith("/endpoints"):
            return _Resp({"data": {"id": "a/b", "endpoints": [{"provider_name": "P"}]}})
        return _Resp({"data": {"id": "a/b", "context_length": "big",
                               "top_provider": {"max_completion_tokens": -5}}})

    monkeypatch.setattr(preflight.http_client, "open_url", fake)
    receipt = preflight.verify_openrouter_model("a/b", api_key="fixture")
    assert receipt == {"model": "a/b", "modality": "text", "available": True}
