"""Regression checks for the daily screen, benchmark and opening-data failure paths."""
from dataclasses import replace
from datetime import datetime, timezone
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import requests
from alpaca.data.requests import StockBarsRequest
from alpaca.data.timeframe import TimeFrame

from money_mintter.core import suitability

NOW = datetime(2026, 11, 23, 16, 0, tzinfo=timezone.utc)
LOG = logging.getLogger(__name__)


def test_daily_client_enforces_configured_timeout_at_transport(monkeypatch):
    monkeypatch.setenv("ALPACA_HTTP_CONNECT_TIMEOUT", "3")
    monkeypatch.setenv("ALPACA_HTTP_READ_TIMEOUT", "12")
    seen = []

    def intercept(self, request, **kwargs):
        seen.append(kwargs.get("timeout"))
        raise RuntimeError("offline")

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", intercept)
    client = suitability.DailySuitabilityEngine()._get_stock_client()
    with pytest.raises(RuntimeError, match="offline"):
        client.get_stock_bars(StockBarsRequest(symbol_or_symbols="ABC", timeframe=TimeFrame.Day))
    assert seen == [(3, 12)]


def test_expired_batch_must_not_publish_partial_screen(monkeypatch, tmp_path):
    client = MagicMock()
    client.get_stock_bars.return_value = SimpleNamespace(data={"ABC": []})
    engine = suitability.DailySuitabilityEngine(stock_client=client, cache_dir=str(tmp_path))
    ticks = iter([0, 1, 60 * engine.settings.max_outage_minutes + 1])
    monkeypatch.setattr(suitability, "monotonic", lambda: next(ticks))
    with pytest.raises(RuntimeError, match="historical bar fetch failed"):
        engine.evaluate_universe(["ABC"] + [f"S{i}" for i in range(50)], NOW, force_refresh=True)
    assert client.get_stock_bars.call_count == 1
    assert engine.load_persisted_pool() is None


@pytest.mark.parametrize("field,value", [
    ("latest_close", "bad"), ("atr_pct", float("nan")),
    ("data_source", None), ("median_dollar_volume_20", -1),
])
def test_corrupt_persisted_reserve_does_not_break_main_pool(field, value):
    metric = suitability.SymbolSuitabilityMetrics(
        "BBB", 100, 100, 100_000_000, 20, 2, .02, "SIP", "eligible", ""
    )
    result = SimpleNamespace(
        pool=["AAA"], quarantined=[],
        metrics={"BBB": replace(metric, **{field: value})},
    )
    pool = suitability.DailyPool(result, ["AAA", "BBB"])
    assert pool == ["AAA"]
    assert pool.reserve == ()
