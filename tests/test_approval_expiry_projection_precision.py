"""Regression tests: 9-digit fractional-second precision in the projections.

The producer/consumer pair for the approval ``expired`` boolean --
``RuntimeQueryService._derive_expiry`` (desktop/capt_runtime_service.py)
and ``_derive_approval_expiry`` (desktop/desktop_runtime_client.py) --
parsed with ``datetime.fromisoformat``, which truncates to microseconds:
a deadline 100ns in the future read as expired, disagreeing with the
authority layer after the nanosecond-exact fix (``capt_runtime.timestamps``).
The section-18 record claims projection/authority agreement; these tests
pin it at 9-digit precision with the clock frozen at the boundary instant.
"""
import pytest
from datetime import datetime as _real_dt
from datetime import timezone as _real_tz

import desktop.desktop_runtime_client as runtime_client
import desktop.capt_runtime_service as runtime_service

FROZEN_NOW = "2026-11-28T03:00:00Z"
NANO_100 = "2026-11-28T03:00:00.0000001Z"  # 100ns past the frozen instant
NANO_200 = "2026-11-28T03:00:00.0000002Z"  # 200ns past the frozen instant


class _Frozen(_real_dt):
    @classmethod
    def now(cls, tz=None):
        return _real_dt(2026, 11, 28, 3, 0, 0, tzinfo=_real_tz.utc)


@pytest.fixture(autouse=True)
def _frozen_clock(monkeypatch):
    monkeypatch.setattr(runtime_service, "datetime", _Frozen)
    monkeypatch.setattr(runtime_client, "datetime", _Frozen)
    yield


def _service():
    return runtime_service.RuntimeQueryService.__new__(
        runtime_service.RuntimeQueryService)


def test_derive_expiry_nine_digit_future_not_expired():
    d = _service()._derive_expiry(NANO_100)
    assert d["expired"] is False
    assert d["expiresInSeconds"] == 0  # display stays int-truncated


def test_derive_expiry_nine_digit_past_expired():
    d = _service()._derive_expiry("2026-11-28T02:59:59.9999999Z")
    assert d["expired"] is True


def test_derive_expiry_nine_digit_equal_expired():
    d = _service()._derive_expiry(FROZEN_NOW)
    assert d["expired"] is True


def test_derive_expiry_over_nine_digits_unparseable():
    d = _service()._derive_expiry("2026-11-28T03:00:00.0000000001Z")
    assert d["expired"] is None
    assert d["expiryUnparseable"] is True


def _row(expires_at):
    return {"requestId": "precision-req-1", "state": "requested",
            "expiresAt": expires_at}


def test_client_derive_nine_digit_future_actionable():
    out = runtime_client._annotate_approval(_row(NANO_100))
    assert out["expired"] is False
    assert out["actionable"] is True
    assert out["awaitingDecision"] is True
    assert out["derivedStale"] is False


def test_client_derive_nine_digit_past_not_actionable():
    out = runtime_client._annotate_approval(
        _row("2026-11-28T02:59:59.9999999Z"))
    assert out["expired"] is True
    assert out["actionable"] is False
    assert out["derivedStale"] is True


def test_client_derive_nine_digit_equal_not_actionable():
    out = runtime_client._annotate_approval(_row(FROZEN_NOW))
    assert out["expired"] is True
    assert out["actionable"] is False
    assert out["derivedStale"] is True


def test_client_derive_over_nine_digits_unknown():
    out = runtime_client._annotate_approval(
        _row("2026-11-28T03:00:00.0000000001Z"))
    assert out["expired"] is None
    assert out["actionable"] is False
    assert out["derivedStale"] is False


# ---- malformed-offset regression tests (Syn mesh 02:33:19 CST 2026-11-28) ----
# A malformed offset fails closed in the parser, so the projections read
# unknown (expired None, expiryUnparseable True) -- never actionable, never
# stale. Valid offsets order exactly.

MALFORMED_EXPIRY = "2026-11-28T03:00:00-99:00"


def test_derive_expiry_malformed_offset_unknown():
    d = _service()._derive_expiry(MALFORMED_EXPIRY)
    assert d["expired"] is None
    assert d["expiryUnparseable"] is True


def test_derive_expiry_plus_24_unknown():
    d = _service()._derive_expiry("2026-11-28T03:00:00+24:00")
    assert d["expired"] is None
    assert d["expiryUnparseable"] is True


def test_client_derive_malformed_offset_not_actionable():
    out = runtime_client._annotate_approval(_row(MALFORMED_EXPIRY))
    assert out["expired"] is None
    assert out["actionable"] is False
    assert out["derivedStale"] is False


def test_derive_expiry_valid_offset_orders():
    d = _service()._derive_expiry("2026-11-28T05:00:01+02:00")
    assert d["expired"] is False
    assert d["expiresInSeconds"] == 1
    d = _service()._derive_expiry("2026-11-28T04:59:59+02:00")
    assert d["expired"] is True
