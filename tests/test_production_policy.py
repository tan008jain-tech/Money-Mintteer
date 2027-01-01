from __future__ import annotations

import logging

import pytest

from money_mintter.core.live_bot import LiveMarketBot


def test_live_bot_rejects_iex_realtime_feed_before_client_creation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ALPACA_HISTORICAL_FEED", "sip")
    monkeypatch.setenv("ALPACA_REALTIME_FEED", "iex")
    monkeypatch.setenv("ALPACA_ALLOW_HISTORICAL_FEED_FALLBACK", "false")
    monkeypatch.setattr(LiveMarketBot, "setup_logging", lambda self: logging.getLogger("feed_policy_test"))

    with pytest.raises(ValueError, match="SIP-only production data policy"):
        LiveMarketBot()
