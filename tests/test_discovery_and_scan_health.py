"""Regression checks for the daily screen, benchmark and opening-data failure paths."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import requests
from alpaca.data.requests import StockBarsRequest
from alpaca.data.timeframe import TimeFrame

from money_mintter.core import live_bot, suitability
from money_mintter.strategy.candles import Candle
from money_mintter.strategy.ict.integration import InsufficientBarHistory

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


def bars(symbol, price, now=NOW):
    return [Candle(symbol, now - timedelta(minutes=i), price, price + 1,
                   price - 1, price, 10_000) for i in range(20, 0, -1)]


@pytest.mark.parametrize("substitute,expected", [(100, ["BBB"]), (600, []), (None, [])])
def test_reserve_respects_screen_locks_and_current_price(monkeypatch, substitute, expected):
    def metric(symbol, source="SIP", status="eligible"):
        return suitability.SymbolSuitabilityMetrics(
            symbol, 100, 100, 100_000_000, 20, 2, .02, source, status, ""
        )

    result = SimpleNamespace(
        pool=["AAA"], quarantined=["QUAR"],
        metrics={m.symbol: m for m in [metric("AAA"), metric("BBB"), metric("LOCK"),
                                       metric("QUAR"), metric("OUT"), metric("BAD", "IEX"),
                                       metric("BLOCK", status="excluded")]},
    )
    pool = suitability.DailyPool(result, [s for s in result.metrics if s != "OUT"])
    assert pool.reserve == (("BBB", 100), ("LOCK", 100))
    seen = []

    def fetch(request):
        symbols = request.symbol_or_symbols
        if isinstance(symbols, str):
            symbols = [symbols]
        seen.extend(symbols)
        data = {"AAA": bars("AAA", 600), "SPY": bars("SPY", 500)}
        if substitute:
            data["BBB"] = bars("BBB", substitute)
        return SimpleNamespace(data={s: data[s] for s in symbols if s in data})

    selected = []

    def capture(pool, fresh, **kwargs):
        assert len(pool) <= 1
        selected.extend(fresh)
        return []

    monkeypatch.setattr(live_bot, "select_layer4_candidates", capture)
    scanner = live_bot.MarketScanner(pool, SimpleNamespace(get_stock_bars=fetch), LOG)
    scanner.affordable_price = 480
    scanner.scan_universe(NOW, {"LOCK"})
    assert selected == expected
    assert seen[:2] == ["AAA", "BBB"]
    assert "LOCK" not in seen
    assert pool == ["AAA"]


@pytest.fixture
def flat_bot(monkeypatch, tmp_path):
    monkeypatch.setenv("MM_LOG_DIR", str(tmp_path))
    monkeypatch.setenv("MM_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(live_bot, "TradingClient", MagicMock())
    monkeypatch.setattr(live_bot, "StockHistoricalDataClient", MagicMock())
    bot = live_bot.LiveMarketBot(defer_discovery=True)
    manager = bot.portfolio_manager
    manager.last_equity = 2400
    manager.fetch_account_and_positions = MagicMock(return_value=(2400, 2400, 2400, [], [], set()))
    manager.fetch_open_order_symbols = MagicMock(return_value=set())
    manager.reconcile_order_journal = MagicMock()
    manager.submit_ict_instructions = MagicMock(return_value=0)
    return bot


def test_defer_daily_discovery_while_orders_need_supervision(flat_bot):
    bot = flat_bot
    bot._get_or_refresh_universe = MagicMock()
    bot.portfolio_manager.fetch_open_order_symbols.return_value = {"ABC"}
    assert bot.run_cycle(NOW)["orders_sent"] == 0
    bot._get_or_refresh_universe.assert_not_called()
    bot.portfolio_manager.reconcile_order_journal.assert_called_once()


def test_do_not_trade_on_cycle_that_expired_during_discovery(flat_bot, monkeypatch):
    bot = flat_bot
    bot.scanner.scan_universe = MagicMock()
    clock = SimpleNamespace(monotonic=lambda: 0)
    monkeypatch.setattr(live_bot, "time", clock)
    bot._get_or_refresh_universe = lambda now: setattr(clock, "monotonic", lambda: 61)
    assert bot.run_cycle(NOW)["orders_sent"] == 0
    bot.scanner.scan_universe.assert_not_called()


@pytest.mark.parametrize("mode", ["timeout", "missing", "stale", "gap"])
def test_unusable_spy_is_counted_as_an_outage(flat_bot, mode):
    bot = flat_bot
    bot.global_universe = bot.scanner.global_universe = ["ABC"]
    bot._universe_last_fetched = NOW

    def fetch(request):
        if "SPY" not in request.symbol_or_symbols:
            return SimpleNamespace(data={"ABC": bars("ABC", 100)})
        if mode == "timeout":
            raise requests.Timeout("SPY timeout")
        spy = bars("SPY", 500)
        if mode == "gap":
            spy.pop(-4)
        elif mode == "stale":
            spy.pop()
        else:
            spy.clear()
        return SimpleNamespace(data={"SPY": spy})

    bot.scanner.stock_client.get_stock_bars.side_effect = fetch
    result = bot.run_once(NOW)
    assert result.get("outage") and result.get("error")
    assert bot.scanner.benchmark_unavailable
    assert bot.scanner.ict_attempts == 0
    bot.portfolio_manager.submit_ict_instructions.assert_not_called()


@pytest.mark.parametrize("minute,deferred", [(44, True), (45, False)])
def test_insufficient_intraday_history_has_a_bounded_warmup(monkeypatch, minute, deferred):
    now = NOW.replace(hour=15, minute=minute)
    client = MagicMock()
    client.get_stock_bars.return_value = SimpleNamespace(
        data={"ABC": bars("ABC", 100, now), "SPY": bars("SPY", 500, now)}
    )
    scanner = live_bot.MarketScanner(["ABC"], client, LOG)
    acquisition = SimpleNamespace(b1_success=True, b5_success=True, higher_timeframes_success=True)
    monkeypatch.setattr(live_bot, "refresh_ict_market_data", lambda *a: acquisition)
    monkeypatch.setattr(live_bot, "generate_production_ict_signals",
                        MagicMock(side_effect=InsufficientBarHistory("short 5m history")))
    assert scanner.scan_universe(now, set())[0] == ()
    assert scanner.ict_deferred == int(deferred)
    assert scanner.ict_errors == scanner.ict_attempts == int(not deferred)
    assert scanner.ict_evaluation_successes == 0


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
