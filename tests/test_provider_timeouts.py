"""Pins the measured provider timeouts and the llama.cpp preset port.

The values come from a 2026-12-18 run on the operator's Mac (see the comments beside
PREWARM_TIMEOUT_S and MODEL_LIST_TIMEOUT_S). These tests check that the calls use the
named values, so a change to either has to change the constant and its evidence together.
"""
from __future__ import annotations

import io
import json
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from capt_runtime import http_client
from capt_ui.operator import adapters, providers
from capt_ui.operator.contract import ProviderKind
from capt_ui.operator.providers import DEFAULT_PROVIDERS, Provider, ProviderManager


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


def _capture(monkeypatch: pytest.MonkeyPatch, payload: dict) -> list:
    seen: list = []

    def fake_open(req, *, timeout):
        url = req if isinstance(req, str) else req.full_url
        seen.append((url, timeout))
        return _Resp(json.dumps(payload).encode())

    monkeypatch.setattr(http_client, "open_url", fake_open)
    return seen


def test_llamacpp_preset_targets_capt_llamacpp_service() -> None:
    preset = next(p for p in DEFAULT_PROVIDERS if p["id"] == "llamacpp")
    url = urlsplit(preset["base_url"])
    assert url.hostname == "localhost"
    assert url.port == 18084
    assert url.path == "/v1"


def test_timeouts_are_bounded() -> None:
    assert 0 < adapters.MODEL_LIST_TIMEOUT_S <= 10
    assert 0 < providers.PREWARM_TIMEOUT_S <= 300


def test_openai_model_list_uses_named_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _capture(monkeypatch, {"data": [{"id": "m1"}]})
    p = Provider(id="x", name="X", kind=ProviderKind.LOCAL, transport="openai_compatible",
                 base_url="http://127.0.0.1:18084/v1", enabled=True)
    assert adapters.adapter_for("openai_compatible").list_models(p) == ["m1"]
    assert seen == [("http://127.0.0.1:18084/v1/models", adapters.MODEL_LIST_TIMEOUT_S)]


def test_ollama_model_list_uses_named_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _capture(monkeypatch, {"models": [{"name": "q"}]})
    p = Provider(id="o", name="O", kind=ProviderKind.LOCAL, transport="ollama",
                 base_url="http://127.0.0.1:11434/v1", enabled=True)
    assert adapters.adapter_for("ollama").list_models(p) == ["q"]
    assert seen == [("http://127.0.0.1:11434/api/tags", adapters.MODEL_LIST_TIMEOUT_S)]


def test_prewarm_uses_named_timeout(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    seen = _capture(monkeypatch, {"choices": [{"message": {"content": "OK"}}]})
    pm = ProviderManager(tmp_path)
    pm.add(Provider(id="loc", name="Loc", kind=ProviderKind.LOCAL, transport="openai_compatible",
                    base_url="http://127.0.0.1:18084/v1", enabled=True, selected=True, models=["m"]))
    assert pm.prewarm("loc", "m")["status"] == "warm"
    assert seen == [("http://127.0.0.1:18084/v1/chat/completions", providers.PREWARM_TIMEOUT_S)]
