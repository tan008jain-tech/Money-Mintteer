from __future__ import annotations

import os
import pytest
from unittest.mock import MagicMock


from money_mintter.config import Settings
from money_mintter.core.killswitch import KillSwitch
from money_mintter.core.live_bot import LiveMarketBot, apply_default_timeout


class FakeSession:
    def __init__(self):
        self.last_kwargs = None

    def request(self, method, url, **kwargs):
        self.last_kwargs = kwargs
        return MagicMock(status_code=200)


class FakeClientWithSession:
    def __init__(self):
        self._session = FakeSession()


class FakeClientWithoutSession:
    pass


def test_kill_switch_trip():
    # e. KillSwitch.trip: tripped, reason stored, stays tripped after record_success.
    ks = KillSwitch()
    assert not ks.tripped
    ks.trip("manual alert")
    assert ks.tripped
    assert ks.reason == "manual alert"
    ks.record_success()
    assert ks.tripped
    assert ks.reason == "manual alert"


def test_apply_default_timeout():
    # g. apply_default_timeout on a fake client with a recording _session.request: timeout (5, 20) added; explicit timeout not overridden; client without _session raises RuntimeError.
    client = FakeClientWithSession()
    apply_default_timeout(client, 5.0, 20.0)
    assert getattr(client._session.request, "_mm_timeout_applied", True)

    client._session.request("GET", "https://api.example.com")
    assert client._session.last_kwargs.get("timeout") == (5.0, 20.0)

    # Explicit timeout not overridden
    client._session.request("GET", "https://api.example.com", timeout=(2.0, 10.0))
    assert client._session.last_kwargs.get("timeout") == (2.0, 10.0)

    # Client without session raises RuntimeError
    bad_client = FakeClientWithoutSession()
    with pytest.raises(RuntimeError, match="cannot apply HTTP timeout"):
        apply_default_timeout(bad_client, 5.0, 20.0)


def test_settings_timeouts():
    # h. Settings: ALPACA_HTTP_READ_TIMEOUT=0 raises ValueError; defaults are 5 and 20.
    settings_default = Settings()
    assert settings_default.http_connect_timeout_seconds == 5.0
    assert settings_default.http_read_timeout_seconds == 20.0

    os.environ["ALPACA_HTTP_READ_TIMEOUT"] = "0"
    try:
        with pytest.raises(ValueError, match="http_read_timeout_seconds"):
            Settings()
    finally:
        os.environ.pop("ALPACA_HTTP_READ_TIMEOUT", None)


def test_live_market_bot_timeout_applied(monkeypatch):
    # i. A LiveMarketBot() built normally has the wrapper on both clients (check _mm_timeout_applied).
    monkeypatch.setenv("APCA_API_KEY_ID", "mock")
    monkeypatch.setenv("APCA_API_SECRET_KEY", "mock")
    bot = LiveMarketBot()
    assert getattr(bot.trading_client._session.request, "_mm_timeout_applied", False) is True
    assert getattr(bot.stock_client._session.request, "_mm_timeout_applied", False) is True
