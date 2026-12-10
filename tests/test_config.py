import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from alpaca.data.enums import DataFeed
from alpaca.trading.enums import OrderSide
from money_mintter.config import Settings
from money_mintter.core.killswitch import KillSwitch
from money_mintter.core.live_bot import LiveMarketBot, LivePortfolioManager, MarketScanner, next_bar_boundary, normalize_symbol
from money_mintter.domain import Side, TradeSignal
from money_mintter.strategy import LiquiditySweepReversalStrategy, StrategyConfig


def test_settings_keep_existing_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "INITIAL_CAPITAL",
        "BASE_CURRENCY",
        "MAX_DEEP_CANDIDATES",
        "MIN_CANDIDATE_SCORE",
        "MIN_ICT_SIGNAL_SCORE",
        "RISK_PER_TRADE_PCT",
        "MAX_POSITION_PCT",
        "MAX_PORTFOLIO_RISK_PCT",
        "PAPER_SLIPPAGE_BPS",
        "PAPER_COMMISSION_BPS",
        "ALPACA_DATA_FEED",
        "ALPACA_HISTORICAL_FEED",
        "ALPACA_REALTIME_FEED",
        "ALPACA_ALLOW_HISTORICAL_FEED_FALLBACK",
    ):
        monkeypatch.delenv(key, raising=False)

    settings = Settings()
    assert settings.initial_capital == 10_000.0
    assert settings.risk_per_trade_pct == 0.005
    assert settings.max_position_pct == 0.20
    assert settings.max_portfolio_risk_pct == 0.02
    assert settings.max_open_positions == 5
    assert settings.min_ict_signal_score == 4
    assert settings.quote_max_age_seconds == 10.0
    assert settings.quote_max_future_skew_seconds == 2.0
    assert settings.max_execution_price_deviation_pct == 0.01
    assert settings.alpaca_data_feed.lower() == "sip"
    assert settings.alpaca_historical_feed.lower() == "sip"
    assert settings.alpaca_realtime_feed.lower() == "sip"
    assert settings.alpaca_allow_historical_feed_fallback is False


def test_settings_read_percent_values_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RISK_PER_TRADE_PCT", "0.4")
    monkeypatch.setenv("MAX_POSITION_PCT", "25")
    monkeypatch.setenv("MAX_PORTFOLIO_RISK_PCT", "3")

    settings = Settings()

    assert settings.risk_per_trade_pct == 0.004
    assert settings.max_position_pct == 0.25
    assert settings.max_portfolio_risk_pct == 0.03


def test_settings_reject_invalid_numeric_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INITIAL_CAPITAL", "not-a-number")
    with pytest.raises(ValueError, match="INITIAL_CAPITAL"):
        Settings()


def test_max_position_pct_20_conversion(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAX_POSITION_PCT", "20")
    settings = Settings()
    assert settings.max_position_pct == 0.20


def test_live_portfolio_manager_bracket_order_allocation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RISK_PER_TRADE_PCT", "0.5")
    monkeypatch.setenv("MAX_POSITION_PCT", "20")
    monkeypatch.setenv("MAX_SINGLE_POSITION_PCT", "20")
    monkeypatch.setenv("MAX_PORTFOLIO_RISK_PCT", "2")
    settings = Settings()

    class FakeTradingClient:
        def __init__(self) -> None:
            self.submitted_orders: list[Any] = []

        def submit_order(self, order_req: Any) -> Any:
            self.submitted_orders.append(order_req)
            return object()

    fake_client = FakeTradingClient()
    manager = LivePortfolioManager(fake_client, logging.getLogger("test"))

    top_new = [("TEST", 0.9, Side.BUY, "r", 100.0, 99.0, 103.0)]
    manager.submit_bracket_orders(top_new, set(), 100_000.0, settings)

    assert len(fake_client.submitted_orders) == 1
    assert fake_client.submitted_orders[0].qty == 200


def test_live_portfolio_manager_sell_bracket_order_allocation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RISK_PER_TRADE_PCT", "0.5")
    monkeypatch.setenv("MAX_POSITION_PCT", "20")
    monkeypatch.setenv("MAX_SINGLE_POSITION_PCT", "20")
    monkeypatch.setenv("MAX_PORTFOLIO_RISK_PCT", "2")
    settings = Settings()

    class FakeTradingClient:
        def __init__(self) -> None:
            self.submitted_orders: list[Any] = []

        def submit_order(self, order_req: Any) -> Any:
            self.submitted_orders.append(order_req)
            return object()

    fake_client = FakeTradingClient()
    manager = LivePortfolioManager(fake_client, logging.getLogger("test"))

    top_new = [("TEST", 0.9, Side.SELL, "r", 100.0, 101.0, 97.0)]
    manager.submit_bracket_orders(top_new, set(), 100_000.0, settings)

    assert len(fake_client.submitted_orders) == 1
    assert fake_client.submitted_orders[0].qty == 200
    assert fake_client.submitted_orders[0].side == OrderSide.SELL


def test_fetch_account_and_positions_raises_on_failure() -> None:
    class FailingTradingClient:
        def get_account(self):
            raise RuntimeError("API failure")

    client = FailingTradingClient()
    manager = LivePortfolioManager(client, logging.getLogger("test"))
    with pytest.raises(RuntimeError, match="API failure"):
        manager.fetch_account_and_positions()


def test_fetch_positions_raises_on_failure() -> None:
    class FailingPositionsClient:
        def get_account(self):
            class Acc:
                cash = "100000"
                equity = "100000"
                buying_power = "200000"
            return Acc()

        def get_all_positions(self):
            raise RuntimeError("positions failure")

    client = FailingPositionsClient()
    manager = LivePortfolioManager(client, logging.getLogger("test"))
    with pytest.raises(RuntimeError, match="positions failure"):
        manager.fetch_account_and_positions()


def test_market_scanner_with_fake_strategy_signal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RISK_PER_TRADE_PCT", "0.5")
    monkeypatch.setenv("MAX_POSITION_PCT", "20")
    monkeypatch.setenv("MAX_PORTFOLIO_RISK_PCT", "2")
    settings = Settings()

    class FakeBar:
        def __init__(self, ts, o, h, l, c, v):
            self.timestamp = ts
            self.open = o
            self.high = h
            self.low = l
            self.close = c
            self.volume = v

    class FakeBarsResponse:
        def __init__(self, data):
            self.data = data

    class FakeStockClient:
        def get_stock_bars(self, req):
            end_dt = getattr(req, 'end', datetime.now(timezone.utc))
            if end_dt.tzinfo is None:
                end_dt = end_dt.replace(tzinfo=timezone.utc)
            expected_last_1m_bar_start = (
                end_dt.replace(second=0, microsecond=0) - timedelta(minutes=1)
            ).replace(tzinfo=timezone.utc)
            bars = [
                FakeBar(
                    (expected_last_1m_bar_start - timedelta(minutes=i)).replace(tzinfo=timezone.utc),
                    100, 101, 99, 100, 1000,
                )
                for i in range(50, 0, -1)
            ]
            bars.append(
                FakeBar(expected_last_1m_bar_start, 100, 150, 50, 100, 1000)
            )
            symbols = (
                req.symbol_or_symbols
                if isinstance(req.symbol_or_symbols, (list, tuple))
                else [req.symbol_or_symbols]
            )
            return FakeBarsResponse({symbol: bars for symbol in symbols})

    class FakeStrategyWithSignal:
        def analyze(self, snapshot):
            class Analysis:
                passed = True
                reason = "ok"
            return Analysis()

        def signal(self, snapshot):
            return TradeSignal(
                symbol="AAPL",
                side=Side.BUY,
                entry_price=100.0,
                stop_price=98.0,
                target_price=101.0,
                confidence=0.85,
                timestamp=snapshot.as_of,
                reason="test signal",
            )

    class FakeTradingClient:
        def __init__(self) -> None:
            self.submitted_orders: list[Any] = []

        def submit_order(self, order_req: Any) -> Any:
            self.submitted_orders.append(order_req)
            return object()

    monkeypatch.setattr(MarketScanner, "is_session_open", lambda sym, now: (True, "Open"))
    scanner = MarketScanner(["AAPL"], FakeStockClient(), logging.getLogger("test"))
    now_utc = datetime(2026, 10, 19, 14, 10, 0, tzinfo=timezone.utc)
    analyzed, _ = scanner.scan_universe(now_utc, set(), FakeStrategyWithSignal())

    assert len(analyzed) == 1
    assert analyzed[0][5] == 98.0  # stop_price
    assert analyzed[0][6] == 101.0 # target_price

    fake_client = FakeTradingClient()
    portfolio_manager = LivePortfolioManager(fake_client, logging.getLogger("test"))
    portfolio_manager.submit_bracket_orders(analyzed, set(), 100_000.0, settings)

    assert len(fake_client.submitted_orders) == 1
    assert fake_client.submitted_orders[0].stop_loss.stop_price == 98.0
    assert fake_client.submitted_orders[0].take_profit.limit_price == 101.0


def test_market_scanner_with_no_signal(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings()

    class FakeBar:
        def __init__(self, ts, o, h, l, c, v):
            self.timestamp = ts
            self.open = o
            self.high = h
            self.low = l
            self.close = c
            self.volume = v

    class FakeBarsResponse:
        def __init__(self, data):
            self.data = data

    class FakeStockClient:
        def get_stock_bars(self, req):
            end_dt = getattr(req, 'end', datetime.now(timezone.utc))
            if end_dt.tzinfo is None:
                end_dt = end_dt.replace(tzinfo=timezone.utc)
            expected_last_1m_bar_start = (
                end_dt.replace(second=0, microsecond=0) - timedelta(minutes=1)
            ).replace(tzinfo=timezone.utc)
            bars = [
                FakeBar(
                    (expected_last_1m_bar_start - timedelta(minutes=i)).replace(tzinfo=timezone.utc),
                    100, 101, 99, 100, 1000,
                )
                for i in range(50, 0, -1)
            ]
            bars.append(
                FakeBar(expected_last_1m_bar_start, 100, 150, 50, 100, 1000)
            )
            symbols = (
                req.symbol_or_symbols
                if isinstance(req.symbol_or_symbols, (list, tuple))
                else [req.symbol_or_symbols]
            )
            return FakeBarsResponse({symbol: bars for symbol in symbols})

    class FakeStrategyNoSignal:
        def analyze(self, snapshot):
            class Analysis:
                passed = False
                reason = "no setup"
            return Analysis()

        def signal(self, snapshot):
            return None

    class FakeTradingClient:
        def __init__(self) -> None:
            self.submitted_orders: list[Any] = []

        def submit_order(self, order_req: Any) -> Any:
            self.submitted_orders.append(order_req)
            return object()

    monkeypatch.setattr(MarketScanner, "is_session_open", lambda sym, now: (True, "Open"))
    scanner = MarketScanner(["AAPL"], FakeStockClient(), logging.getLogger("test"))
    now_utc = datetime(2026, 10, 18, 10, 10, 0, tzinfo=timezone.utc)
    analyzed, _ = scanner.scan_universe(now_utc, set(), FakeStrategyNoSignal())

    assert len(analyzed) == 0

    fake_client = FakeTradingClient()
    portfolio_manager = LivePortfolioManager(fake_client, logging.getLogger("test"))
    portfolio_manager.submit_bracket_orders(analyzed, set(), 100_000.0, settings)

    assert len(fake_client.submitted_orders) == 0


def test_next_bar_boundary() -> None:
    t1 = datetime(2026, 10, 18, 10, 3, 20, tzinfo=timezone.utc)
    assert next_bar_boundary(t1) == datetime(2026, 10, 18, 10, 5, 20, tzinfo=timezone.utc)

    t2 = datetime(2026, 10, 18, 10, 5, 21, tzinfo=timezone.utc)
    assert next_bar_boundary(t2) == datetime(2026, 10, 18, 10, 10, 20, tzinfo=timezone.utc)

    t3 = datetime(2026, 10, 18, 10, 59, 59, tzinfo=timezone.utc)
    assert next_bar_boundary(t3) == datetime(2026, 10, 18, 11, 0, 20, tzinfo=timezone.utc)


def test_scan_universe_rejects_stale_bars(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    class FakeBar:
        def __init__(self, ts, o, h, l, c, v):
            self.timestamp = ts
            self.open = o
            self.high = h
            self.low = l
            self.close = c
            self.volume = v

    class FakeBarsResponse:
        def __init__(self, data):
            self.data = data

    class FakeStockClient:
        def get_stock_bars(self, req):
            end_dt = getattr(req, 'end', datetime.now(timezone.utc))
            minute = (end_dt.minute // 5) * 5
            bar_time = end_dt.replace(minute=minute, second=0, microsecond=0)
            expected_last_bar_start = bar_time - timedelta(minutes=5)
            stale_bar_time = expected_last_bar_start - timedelta(minutes=15)
            bars = [FakeBar(stale_bar_time - timedelta(minutes=i), 100, 101, 99, 100, 1000) for i in range(50, 0, -1)]
            bars.append(FakeBar(stale_bar_time, 100, 150, 50, 100, 1000))
            symbols = (
                req.symbol_or_symbols
                if isinstance(req.symbol_or_symbols, (list, tuple))
                else [req.symbol_or_symbols]
            )
            return FakeBarsResponse({symbol: bars for symbol in symbols})

    class FakeStrategy:
        def analyze(self, snapshot):
            class Analysis:
                passed = True
                reason = "ok"
            return Analysis()

        def signal(self, snapshot):
            return TradeSignal(
                symbol="AAPL",
                side=Side.BUY,
                entry_price=100.0,
                stop_price=99.0,
                target_price=103.0,
                confidence=0.9,
                timestamp=snapshot.as_of,
                reason="signal",
            )

    monkeypatch.setattr(MarketScanner, "is_session_open", lambda sym, now: (True, "Open"))
    scanner = MarketScanner(["AAPL"], FakeStockClient(), logging.getLogger("test"))
    now_utc = datetime(2026, 10, 18, 10, 10, 0, tzinfo=timezone.utc)

    with caplog.at_level(logging.WARNING):
        analyzed, dashboard = scanner.scan_universe(now_utc, set(), FakeStrategy())

    assert len(analyzed) == 0
    assert any("stale bars" in record.message for record in caplog.records)


def test_run_cycle_counts_and_single_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RISK_PER_TRADE_PCT", "0.5")
    monkeypatch.setenv("MAX_POSITION_PCT", "20")
    monkeypatch.setenv("MAX_PORTFOLIO_RISK_PCT", "2")

    class FakeAccount:
        cash = "100000"
        equity = "100000"
        buying_power = "200000"

    class FakeTradingClient:
        def __init__(self) -> None:
            self.submitted_orders: list[Any] = []

        def get_account(self):
            return FakeAccount()

        def get_all_positions(self):
            return []

        def get_orders(self, req):
            return []

        def submit_order(self, order_req: Any) -> Any:
            self.submitted_orders.append(order_req)
            return object()

    class FakeBar:
        def __init__(self, ts, o, h, l, c, v):
            self.timestamp = ts
            self.open = o
            self.high = h
            self.low = l
            self.close = c
            self.volume = v

    class FakeBarsResponse:
        def __init__(self, data):
            self.data = data

    class FakeStockClient:
        def get_stock_bars(self, req):
            end_dt = getattr(req, 'end', datetime.now(timezone.utc))
            if end_dt.tzinfo is None:
                end_dt = end_dt.replace(tzinfo=timezone.utc)
            expected_last_1m_bar_start = (
                end_dt.replace(second=0, microsecond=0) - timedelta(minutes=1)
            ).replace(tzinfo=timezone.utc)
            bars = [
                FakeBar(
                    (expected_last_1m_bar_start - timedelta(minutes=i)).replace(tzinfo=timezone.utc),
                    100, 101, 99, 100, 1000,
                )
                for i in range(50, 0, -1)
            ]
            bars.append(
                FakeBar(expected_last_1m_bar_start, 100, 150, 50, 100, 1000)
            )
            symbols = (
                req.symbol_or_symbols
                if isinstance(req.symbol_or_symbols, (list, tuple))
                else [req.symbol_or_symbols]
            )
            return FakeBarsResponse({symbol: bars for symbol in symbols})

    class FakeStrategy:
        def analyze(self, snapshot):
            class Analysis:
                passed = True
                reason = "ok"
            return Analysis()

        def signal(self, snapshot):
            return TradeSignal(
                symbol="AAPL",
                side=Side.BUY,
                entry_price=100.0,
                stop_price=99.0,
                target_price=103.0,
                confidence=0.9,
                timestamp=snapshot.as_of,
                reason="signal",
            )

    bot = LiveMarketBot()
    bot.global_universe = ["AAPL"]
    bot.trading_client = FakeTradingClient()
    bot.portfolio_manager = LivePortfolioManager(bot.trading_client, bot.logger)
    bot.scanner = MarketScanner(bot.global_universe, FakeStockClient(), bot.logger)
    bot.strategy = FakeStrategy()
    bot.use_legacy = True

    scan_calls = 0
    original_scan = bot.scanner.scan_universe
    def tracked_scan(now_utc, locked_symbols, strategy):
        nonlocal scan_calls
        scan_calls += 1
        return original_scan(now_utc, locked_symbols, strategy)
    monkeypatch.setattr(bot.scanner, "scan_universe", tracked_scan)
    monkeypatch.setattr(MarketScanner, "is_session_open", lambda sym, now: (True, "Open"))

    now_utc = datetime(2026, 10, 19, 14, 10, 0, tzinfo=timezone.utc)
    metrics = bot.run_cycle(now_utc)

    assert scan_calls == 1
    assert metrics["evaluated"] == 1
    assert metrics["signals"] == 1
    assert metrics["orders_sent"] == 1

    metrics2 = bot.run_cycle(now_utc)
    assert scan_calls == 2
    assert metrics2["orders_sent"] == 0


def test_symbol_with_open_order_does_not_produce_order(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RISK_PER_TRADE_PCT", "0.5")
    monkeypatch.setenv("MAX_POSITION_PCT", "20")
    monkeypatch.setenv("MAX_PORTFOLIO_RISK_PCT", "2")

    class FakeAccount:
        cash = "100000"
        equity = "100000"
        buying_power = "200000"

    class FakeOrder:
        symbol = "AAPL"

    class FakeTradingClient:
        def __init__(self) -> None:
            self.submitted_orders: list[Any] = []

        def get_account(self):
            return FakeAccount()

        def get_all_positions(self):
            return []

        def get_orders(self, req):
            return [FakeOrder()]

        def submit_order(self, order_req: Any) -> Any:
            self.submitted_orders.append(order_req)
            return object()

    class FakeBar:
        def __init__(self, ts, o, h, l, c, v):
            self.timestamp = ts
            self.open = o
            self.high = h
            self.low = l
            self.close = c
            self.volume = v

    class FakeBarsResponse:
        def __init__(self, data):
            self.data = data

    class FakeStockClient:
        def get_stock_bars(self, req):
            end_dt = getattr(req, 'end', datetime.now(timezone.utc))
            if end_dt.tzinfo is None:
                end_dt = end_dt.replace(tzinfo=timezone.utc)
            expected_last_1m_bar_start = (
                end_dt.replace(second=0, microsecond=0) - timedelta(minutes=1)
            ).replace(tzinfo=timezone.utc)
            bars = [
                FakeBar(
                    (expected_last_1m_bar_start - timedelta(minutes=i)).replace(tzinfo=timezone.utc),
                    100, 101, 99, 100, 1000,
                )
                for i in range(50, 0, -1)
            ]
            bars.append(
                FakeBar(expected_last_1m_bar_start, 100, 150, 50, 100, 1000)
            )
            symbols = (
                req.symbol_or_symbols
                if isinstance(req.symbol_or_symbols, (list, tuple))
                else [req.symbol_or_symbols]
            )
            return FakeBarsResponse({symbol: bars for symbol in symbols})

    class FakeStrategy:
        def analyze(self, snapshot):
            class Analysis:
                passed = True
                reason = "ok"
            return Analysis()

        def signal(self, snapshot):
            return TradeSignal(
                symbol="AAPL",
                side=Side.BUY,
                entry_price=100.0,
                stop_price=99.0,
                target_price=103.0,
                confidence=0.9,
                timestamp=snapshot.as_of,
                reason="signal",
            )

    bot = LiveMarketBot()
    bot.global_universe = ["AAPL"]
    bot.trading_client = FakeTradingClient()
    bot.portfolio_manager = LivePortfolioManager(bot.trading_client, bot.logger)
    bot.scanner = MarketScanner(bot.global_universe, FakeStockClient(), bot.logger)
    bot.strategy = FakeStrategy()
    bot.use_legacy = True

    monkeypatch.setattr(MarketScanner, "is_session_open", lambda sym, now: (True, "Open"))
    now_utc = datetime(2026, 10, 18, 10, 10, 0, tzinfo=timezone.utc)
    metrics = bot.run_cycle(now_utc)

    assert metrics["orders_sent"] == 0
    assert len(bot.trading_client.submitted_orders) == 0


def test_equity_position_blocks_signal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RISK_PER_TRADE_PCT", "0.5")
    monkeypatch.setenv("MAX_POSITION_PCT", "20")
    monkeypatch.setenv("MAX_PORTFOLIO_RISK_PCT", "2")

    class FakeAccount:
        cash = "100000"
        equity = "100000"
        buying_power = "200000"

    class FakePosition:
        symbol = "AAPL"
        qty = "10"
        avg_entry_price = "150"
        current_price = "155"
        unrealized_pl = "50"

    class FakeTradingClient:
        def __init__(self) -> None:
            self.submitted_orders: list[Any] = []

        def get_account(self):
            return FakeAccount()

        def get_all_positions(self):
            return [FakePosition()]

        def get_orders(self, req):
            return []

        def submit_order(self, order_req: Any) -> Any:
            self.submitted_orders.append(order_req)
            return object()

    class FakeBar:
        def __init__(self, ts, o, h, l, c, v):
            self.timestamp = ts
            self.open = o
            self.high = h
            self.low = l
            self.close = c
            self.volume = v

    class FakeBarsResponse:
        def __init__(self, data):
            self.data = data

    class FakeStockClient:
        def get_stock_bars(self, req):
            end_dt = getattr(req, 'end', datetime.now(timezone.utc))
            expected_last_1m_bar_start = (
                end_dt.replace(second=0, microsecond=0) - timedelta(minutes=1)
            )
            bars = [
                FakeBar(
                    expected_last_1m_bar_start - timedelta(minutes=i),
                    150, 155, 149, 150, 1000,
                )
                for i in range(50, 0, -1)
            ]
            bars.append(
                FakeBar(expected_last_1m_bar_start, 150, 155, 149, 150, 1000)
            )
            symbols = (
                req.symbol_or_symbols
                if isinstance(req.symbol_or_symbols, (list, tuple))
                else [req.symbol_or_symbols]
            )
            return FakeBarsResponse({symbol: bars for symbol in symbols})

    class FakeStrategy:
        def analyze(self, snapshot):
            class Analysis:
                passed = True
                reason = "ok"
            return Analysis()

        def signal(self, snapshot):
            return TradeSignal(
                symbol="AAPL",
                side=Side.BUY,
                entry_price=150.0,
                stop_price=145.0,
                target_price=160.0,
                confidence=0.9,
                timestamp=snapshot.as_of,
                reason="signal",
            )

    bot = LiveMarketBot()
    bot.global_universe = ["AAPL"]
    bot.trading_client = FakeTradingClient()
    bot.portfolio_manager = LivePortfolioManager(bot.trading_client, bot.logger)
    bot.scanner = MarketScanner(bot.global_universe, FakeStockClient(), bot.logger)
    bot.strategy = FakeStrategy()
    bot.use_legacy = True

    monkeypatch.setattr(MarketScanner, "is_session_open", lambda sym, now: (True, "Open"))
    now_utc = datetime(2026, 10, 18, 10, 10, 0, tzinfo=timezone.utc)
    metrics = bot.run_cycle(now_utc)

    assert metrics["orders_sent"] == 0
    assert len(bot.trading_client.submitted_orders) == 0


def test_normalize_symbol_brk() -> None:
    assert normalize_symbol("BRK-B") == normalize_symbol("BRKB")


def test_session_open_rules() -> None:
    # 2026-10-16 is Friday (EDT, UTC-4)
    dt_1325_oct16 = datetime(2026, 10, 16, 13, 25, tzinfo=timezone.utc)  # 09:25 EDT
    dt_1345_oct16 = datetime(2026, 10, 16, 13, 45, tzinfo=timezone.utc)  # 09:45 EDT
    dt_1959_oct16 = datetime(2026, 10, 16, 19, 59, tzinfo=timezone.utc)  # 15:59 EDT
    dt_2010_oct16 = datetime(2026, 10, 16, 20, 10, tzinfo=timezone.utc)  # 16:10 EDT

    assert MarketScanner.is_session_open("AAPL", dt_1325_oct16)[0] is False
    assert MarketScanner.is_session_open("AAPL", dt_1345_oct16)[0] is True
    assert MarketScanner.is_session_open("AAPL", dt_1959_oct16)[0] is True
    assert MarketScanner.is_session_open("AAPL", dt_2010_oct16)[0] is False

    # 2026-12-15 is Tuesday (EST, UTC-5)
    dt_1425_dec15 = datetime(2026, 12, 15, 14, 25, tzinfo=timezone.utc)  # 09:25 EST
    dt_1445_dec15 = datetime(2026, 12, 15, 14, 45, tzinfo=timezone.utc)  # 09:45 EST
    dt_2059_dec15 = datetime(2026, 12, 15, 20, 59, tzinfo=timezone.utc)  # 15:59 EST
    dt_2110_dec15 = datetime(2026, 12, 15, 21, 10, tzinfo=timezone.utc)  # 16:10 EST

    assert MarketScanner.is_session_open("AAPL", dt_1425_dec15)[0] is False
    assert MarketScanner.is_session_open("AAPL", dt_1445_dec15)[0] is True
    assert MarketScanner.is_session_open("AAPL", dt_2059_dec15)[0] is True
    assert MarketScanner.is_session_open("AAPL", dt_2110_dec15)[0] is False

    # Saturday 2026-10-17 15:00 UTC
    dt_sat = datetime(2026, 10, 17, 15, 0, tzinfo=timezone.utc)
    assert MarketScanner.is_session_open("AAPL", dt_sat)[0] is False
    assert MarketScanner.is_session_open("SOLV", dt_sat)[0] is False
    assert MarketScanner.is_session_open("BTC/USD", dt_sat) == (False, "Unsupported symbol")

    # GLD, SLV, USO, UNG equity hours
    dt_gld_closed = datetime(2026, 10, 16, 8, 0, tzinfo=timezone.utc)
    dt_gld_open = datetime(2026, 10, 16, 15, 0, tzinfo=timezone.utc)
    assert MarketScanner.is_session_open("GLD", dt_gld_closed)[0] is False
    assert MarketScanner.is_session_open("GLD", dt_gld_open)[0] is True


def test_enable_crypto_setting_and_bot_universe(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ENABLE_CRYPTO", raising=False)
    assert not hasattr(Settings(), "enable_crypto")

    monkeypatch.setenv("ENABLE_CRYPTO", "true")
    bot = LiveMarketBot()
    assert not any("/" in sym for sym in bot.global_universe)


def test_submit_bracket_orders_crypto_short_vs_long(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RISK_PER_TRADE_PCT", "0.5")
    monkeypatch.setenv("MAX_POSITION_PCT", "20")
    monkeypatch.setenv("MAX_PORTFOLIO_RISK_PCT", "2")
    settings = Settings()

    class FakeTradingClient:
        def __init__(self) -> None:
            self.submitted_orders: list[Any] = []

        def submit_order(self, order_req: Any) -> Any:
            self.submitted_orders.append(order_req)
            return object()

    fake_client = FakeTradingClient()
    manager = LivePortfolioManager(fake_client, logging.getLogger("test"))

    # Crypto SELL should produce no order and last_submit_failures stays 0
    top_sell = [("BTC/USD", 0.9, Side.SELL, "r", 50000.0, 51000.0, 45000.0)]
    manager.submit_bracket_orders(top_sell, set(), 100_000.0, settings)
    assert len(fake_client.submitted_orders) == 0
    assert manager.last_submit_failures == 0

    # Crypto BUY should produce no order and last_submit_failures stays 0
    top_buy = [("BTC/USD", 0.9, Side.BUY, "r", 50000.0, 49000.0, 55000.0)]
    manager.submit_bracket_orders(top_buy, set(), 100_000.0, settings)
    assert len(fake_client.submitted_orders) == 0
    assert manager.last_submit_failures == 0


def test_bot_run_normal_sleep_scheduling(monkeypatch: pytest.MonkeyPatch) -> None:
    bot = LiveMarketBot()
    monkeypatch.setattr(bot, "run_cycle", lambda now: {"evaluated": 0, "signals": 0, "orders_sent": 0})
    
    sleep_calls = []
    def fake_sleep(secs: float) -> None:
        sleep_calls.append(secs)
        raise KeyboardInterrupt

    monkeypatch.setattr("money_mintter.core.live_bot.time.sleep", fake_sleep)

    try:
        bot.run()
    except KeyboardInterrupt:
        pass

    assert len(sleep_calls) == 1
    assert 0 <= sleep_calls[0] <= 300


def test_bot_run_error_sleep_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    bot = LiveMarketBot()
    def failing_cycle(now):
        raise RuntimeError("boom")

    monkeypatch.setattr(bot, "run_cycle", failing_cycle)
    
    sleep_calls = []
    def fake_sleep(secs: float) -> None:
        sleep_calls.append(secs)
        raise KeyboardInterrupt

    monkeypatch.setattr("money_mintter.core.live_bot.time.sleep", fake_sleep)

    try:
        bot.run()
    except KeyboardInterrupt:
        pass

    assert len(sleep_calls) == 1
    assert sleep_calls[0] == 10


def test_history_window_and_data_feed_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    class RecordedStockClient:
        def __init__(self) -> None:
            self.requests: list[Any] = []

        def get_stock_bars(self, req):
            self.requests.append(req)
            return type("Resp", (), {"data": {}})()

    stock_client = RecordedStockClient()
    scanner = MarketScanner(["AAPL"], stock_client, logging.getLogger("test"), data_feed=DataFeed.IEX)
    now_utc = datetime(2026, 10, 18, 10, 10, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(MarketScanner, "is_session_open", lambda sym, now: (True, "Open"))
    scanner.scan_universe(now_utc, set(), LiquiditySweepReversalStrategy(StrategyConfig()))

    assert len(stock_client.requests) == 1
    req = stock_client.requests[0]
    assert req.end - req.start == timedelta(days=30)
    assert req.feed is DataFeed.IEX

    stock_client_sip = RecordedStockClient()
    scanner_sip = MarketScanner(["AAPL"], stock_client_sip, logging.getLogger("test"), data_feed=DataFeed.SIP)
    scanner_sip.scan_universe(now_utc, set(), LiquiditySweepReversalStrategy(StrategyConfig()))
    assert stock_client_sip.requests[0].feed is DataFeed.SIP


def test_alpaca_data_feed_settings_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ALPACA_REALTIME_FEED", raising=False)
    monkeypatch.setenv("ALPACA_DATA_FEED", "SIP")
    s1 = Settings()
    assert s1.alpaca_data_feed == "SIP"

    monkeypatch.setenv("ALPACA_DATA_FEED", "iex")
    s2 = Settings()
    assert s2.alpaca_data_feed == "iex"
    assert s2.alpaca_realtime_feed == "sip"  # legacy IEX cannot downgrade production realtime data

    monkeypatch.setenv("ALPACA_DATA_FEED", "invalid_feed")
    with pytest.raises(ValueError, match="ALPACA_DATA_FEED"):
        Settings()


def test_sip_startup_policy_selects_sip_without_iex_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("ALPACA_HISTORICAL_FEED", "sip")
    monkeypatch.setenv("ALPACA_REALTIME_FEED", "sip")
    monkeypatch.setenv("ALPACA_ALLOW_HISTORICAL_FEED_FALLBACK", "false")
    with caplog.at_level(logging.WARNING):
        bot = LiveMarketBot()
    assert bot.scanner.data_feed is DataFeed.SIP
    assert not any("IEX feed carries only a fraction" in record.message for record in caplog.records)


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("ALPACA_REALTIME_FEED", "iex"),
        ("ALPACA_HISTORICAL_FEED", "iex"),
        ("ALPACA_ALLOW_HISTORICAL_FEED_FALLBACK", "true"),
    ],
)
def test_live_market_bot_rejects_non_sip_production_feed_policy(
    monkeypatch: pytest.MonkeyPatch, setting: str, value: str
) -> None:
    monkeypatch.setenv("ALPACA_HISTORICAL_FEED", "sip")
    monkeypatch.setenv("ALPACA_REALTIME_FEED", "sip")
    monkeypatch.setenv("ALPACA_ALLOW_HISTORICAL_FEED_FALLBACK", "false")
    monkeypatch.setenv(setting, value)
    with pytest.raises(ValueError, match="SIP-only production data policy"):
        LiveMarketBot()


def test_mm_log_dir_isolation(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv("MM_LOG_DIR", str(tmp_path))
    LiveMarketBot()
    log_files = list(tmp_path.glob("*.log"))
    assert len(log_files) > 0


def test_still_forming_bar_missing_previous_skipped_stale(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    class FakeBar:
        def __init__(self, ts, o, h, l, c, v):
            self.timestamp = ts
            self.open = o
            self.high = h
            self.low = l
            self.close = c
            self.volume = v

    class FakeBarsResponse:
        def __init__(self, data):
            self.data = data

    class FakeStockClient:
        def get_stock_bars(self, req):
            now_utc = getattr(req, 'end', datetime(2026, 10, 19, 14, 11, 0, tzinfo=timezone.utc))
            minute = 10
            bar_time = datetime(2026, 10, 19, 14, 10, 0, tzinfo=timezone.utc)
            end_historical = bar_time - timedelta(minutes=10)
            bars = [FakeBar((end_historical - timedelta(minutes=i)).replace(tzinfo=timezone.utc), 100, 101, 99, 100, 1000) for i in range(59, -1, -1)]
            # NO bar at bar_time - 5 minutes (14:05)
            # Add completed bar at bar_time (14:10)
            bars.append(FakeBar(bar_time.replace(tzinfo=timezone.utc), 100, 150, 50, 100, 1000))
            symbols = (
                req.symbol_or_symbols
                if isinstance(req.symbol_or_symbols, (list, tuple))
                else [req.symbol_or_symbols]
            )
            return FakeBarsResponse({symbol: bars for symbol in symbols})

    monkeypatch.setattr(MarketScanner, "is_session_open", lambda sym, now: (True, "Open"))
    scanner = MarketScanner(["AAPL"], FakeStockClient(), logging.getLogger("test"))
    # This test isolates the downstream 5-minute snapshot freshness guard.
    # The intentionally gappy 1-minute history is not suitable for the new
    # 15-minute relative-strength selector, so inject one selected symbol.
    monkeypatch.setattr(
        "money_mintter.core.live_bot.select_layer4_candidates",
        lambda pool, bars, max_candidates=8, **kwargs: [type("Candidate", (), {"symbol": "AAPL"})()],
    )
    now_utc = datetime(2026, 10, 19, 14, 11, 0, tzinfo=timezone.utc)

    with caplog.at_level(logging.WARNING):
        analyzed, dashboard = scanner.scan_universe(now_utc, set(), LiquiditySweepReversalStrategy(StrategyConfig()))

    assert len(analyzed) == 0
    assert any("stale bars" in record.message and "latest=" in record.message for record in caplog.records)


def test_fresh_bar_with_previous_bar_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeBar:
        def __init__(self, ts, o, h, l, c, v):
            self.timestamp = ts
            self.open = o
            self.high = h
            self.low = l
            self.close = c
            self.volume = v

    class FakeBarsResponse:
        def __init__(self, data):
            self.data = data

    class FakeStockClient:
        def get_stock_bars(self, req):
            now_utc = getattr(req, 'end', datetime(2026, 10, 19, 14, 11, 0, tzinfo=timezone.utc))
            if now_utc.tzinfo is None:
                now_utc = now_utc.replace(tzinfo=timezone.utc)
            bar_time = datetime(2026, 10, 19, 14, 10, 0, tzinfo=timezone.utc)
            # Supply a continuous, aligned one-minute history through the
            # latest completed bar so the benchmark-relative selector can
            # calculate its 15-minute comparison window.
            bars = [
                FakeBar((bar_time - timedelta(minutes=i)).replace(tzinfo=timezone.utc), 100, 101, 99, 100, 1000)
                for i in range(60, 0, -1)
            ]
            # Includes the previous five-minute boundary at 14:05.
            # Completed bar at bar_time (14:10)
            bars.append(FakeBar(bar_time.replace(tzinfo=timezone.utc), 100, 150, 50, 100, 1000))
            symbols = (
                req.symbol_or_symbols
                if isinstance(req.symbol_or_symbols, (list, tuple))
                else [req.symbol_or_symbols]
            )
            return FakeBarsResponse({symbol: bars for symbol in symbols})

    class FakeStrategyWithSignal:
        def analyze(self, snapshot):
            class Analysis:
                passed = True
                reason = "ok"
            return Analysis()

        def signal(self, snapshot):
            return TradeSignal(
                symbol="AAPL",
                side=Side.BUY,
                entry_price=100.0,
                stop_price=98.0,
                target_price=101.0,
                confidence=0.85,
                timestamp=snapshot.as_of,
                reason="test signal",
            )

    monkeypatch.setattr(MarketScanner, "is_session_open", lambda sym, now: (True, "Open"))
    scanner = MarketScanner(["AAPL"], FakeStockClient(), logging.getLogger("test"))
    now_utc = datetime(2026, 10, 19, 14, 11, 0, tzinfo=timezone.utc)

    analyzed, dashboard = scanner.scan_universe(now_utc, set(), FakeStrategyWithSignal())
    assert len(analyzed) == 1


def test_max_daily_loss_pct_zero_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAX_DAILY_LOSS_PCT", "0")
    with pytest.raises(ValueError, match="max daily loss"):
        Settings()


def test_run_cycle_daily_loss_halt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAX_DAILY_LOSS_PCT", "2")
    bot = LiveMarketBot()

    class FakeAccount:
        cash = "97000"
        equity = "97000"
        buying_power = "194000"
        last_equity = "100000"

    class FakeTradingClient:
        def __init__(self):
            self.get_account_calls = 0
        def get_account(self):
            self.get_account_calls += 1
            return FakeAccount()
        def get_all_positions(self):
            return []
        def get_orders(self, req):
            return []

    bot.trading_client = FakeTradingClient()
    bot.portfolio_manager = LivePortfolioManager(bot.trading_client, bot.logger)

    scan_called = False
    def fake_scan(*args, **kwargs):
        nonlocal scan_called
        scan_called = True
        return [], []
    monkeypatch.setattr(bot.scanner, "scan_universe", fake_scan)

    now_utc = datetime(2026, 10, 18, 10, 10, 0, tzinfo=timezone.utc)
    res = bot.run_cycle(now_utc)
    assert res["halted"] is True
    assert not scan_called

    # Equity 99,000 (1% loss < 2%) -> not halted
    class FakeAccount99k:
        cash = "99000"
        equity = "99000"
        buying_power = "198000"
        last_equity = "100000"

    bot2 = LiveMarketBot()
    bot2.trading_client = type("TC", (), {"get_account": lambda self: FakeAccount99k(), "get_all_positions": lambda self: [], "get_orders": lambda self, req: []})()
    bot2.portfolio_manager = LivePortfolioManager(bot2.trading_client, bot2.logger)
    scan_called2 = False
    def fake_scan2(*args, **kwargs):
        nonlocal scan_called2
        scan_called2 = True
        return [], []
    monkeypatch.setattr(bot2.scanner, "scan_universe", fake_scan2)
    res2 = bot2.run_cycle(now_utc)
    assert not res2.get("halted", False)


def test_run_once_consecutive_account_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAX_CONSECUTIVE_ERRORS", "5")
    bot = LiveMarketBot()

    class FailingClient:
        def __init__(self):
            self.calls = 0
        def get_account(self):
            self.calls += 1
            raise RuntimeError("account error")
        def get_all_positions(self):
            return []
        def get_orders(self, req):
            return []

    bot.trading_client = FailingClient()
    bot.portfolio_manager = LivePortfolioManager(bot.trading_client, bot.logger)

    now_utc = datetime(2026, 10, 18, 10, 10, 0, tzinfo=timezone.utc)

    for i in range(4):
        res = bot.run_once(now_utc)
        assert res.get("error")
        assert not bot.kill_switch.tripped

    res5 = bot.run_once(now_utc)
    assert res5.get("error")
    assert bot.kill_switch.tripped

    calls_before = bot.trading_client.calls
    res6 = bot.run_once(now_utc)
    assert res6.get("halted")
    assert bot.trading_client.calls == calls_before


def test_run_once_consecutive_scan_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAX_CONSECUTIVE_ERRORS", "5")
    bot = LiveMarketBot()
    bot.global_universe = ["AAPL", "MSFT"]

    class FakeAccount:
        cash = "100000"
        equity = "100000"
        buying_power = "200000"
        last_equity = "100000"

    class FakeTradingClient:
        def __init__(self):
            self.get_account_calls = 0
        def get_account(self):
            self.get_account_calls += 1
            return FakeAccount()
        def get_all_positions(self):
            return []
        def get_orders(self, req):
            return []

    trading_client = FakeTradingClient()
    bot.trading_client = trading_client
    bot.portfolio_manager = LivePortfolioManager(bot.trading_client, bot.logger)

    class RaisingStockClient:
        def get_stock_bars(self, req):
            raise RuntimeError("bar request failed")

    bot.stock_client = RaisingStockClient()
    scanner = MarketScanner(bot.global_universe, bot.stock_client, bot.logger)
    bot.scanner = scanner

    monkeypatch.setattr(MarketScanner, "is_session_open", lambda sym, now: (True, "Open"))
    now_utc = datetime(2026, 10, 18, 10, 10, 0, tzinfo=timezone.utc)

    for i in range(1, 5):
        res = bot.run_once(now_utc)
        assert res.get("error")
        assert not bot.kill_switch.tripped
        assert scanner.last_scan_attempts == 2
        assert scanner.last_scan_errors == 2

    res5 = bot.run_once(now_utc)
    assert res5.get("error")
    assert bot.kill_switch.tripped
    assert scanner.last_scan_attempts == 2
    assert scanner.last_scan_errors == 2

    calls_before = trading_client.get_account_calls
    res6 = bot.run_once(now_utc)
    assert res6.get("halted")
    assert trading_client.get_account_calls == calls_before


def test_scan_failure_detection_survives_earlier_success(monkeypatch: pytest.MonkeyPatch) -> None:
    bot = LiveMarketBot()
    bot.global_universe = ["AAPL", "MSFT"]

    class FakeAccount:
        cash = "100000"
        equity = "100000"
        buying_power = "200000"
        last_equity = "100000"

    class FakeTradingClient:
        def get_account(self):
            return FakeAccount()
        def get_all_positions(self):
            return []
        def get_orders(self, req):
            return []

    bot.trading_client = FakeTradingClient()
    bot.portfolio_manager = LivePortfolioManager(bot.trading_client, bot.logger)

    class RaisingStockClient:
        def get_stock_bars(self, req):
            raise RuntimeError("bar request failed")

    class FakeBar:
        def __init__(self, ts, o, h, l, c, v):
            self.timestamp = ts
            self.open = o
            self.high = h
            self.low = l
            self.close = c
            self.volume = v
    class FakeBarsResponse:
        def __init__(self, data):
            self.data = data

    class HealthyStockClient:
        def get_stock_bars(self, req):
            sym = req.symbol_or_symbols
            now_utc = getattr(req, 'end', datetime(2026, 10, 18, 10, 10, 0, tzinfo=timezone.utc))
            if now_utc.tzinfo is None:
                now_utc = now_utc.replace(tzinfo=timezone.utc)
            minute = (now_utc.minute // 5) * 5
            bar_time = now_utc.replace(minute=minute, second=0, microsecond=0)
            expected_last_bar_start = (bar_time - timedelta(minutes=5)).replace(tzinfo=timezone.utc)
            bars = [FakeBar((expected_last_bar_start - timedelta(minutes=5 * i)).replace(tzinfo=timezone.utc), 100, 101, 99, 100, 1000) for i in range(50, 0, -1)]
            bars.append(FakeBar(expected_last_bar_start.replace(tzinfo=timezone.utc), 100, 150, 50, 100, 1000))
            return FakeBarsResponse({sym: bars})

    class FakeStrategyNoSignal:
        def analyze(self, snapshot):
            class Analysis:
                passed = False
                reason = "no signal"
            return Analysis()
        def signal(self, snapshot):
            return None

    bot.stock_client = RaisingStockClient()
    scanner = MarketScanner(bot.global_universe, bot.stock_client, bot.logger)
    bot.scanner = scanner
    bot.strategy = FakeStrategyNoSignal()
    bot.use_legacy = True

    monkeypatch.setattr(MarketScanner, "is_session_open", lambda sym, now: (True, "Open"))
    now_utc = datetime(2026, 10, 18, 10, 10, 0, tzinfo=timezone.utc)

    # Cycle 1: failing client
    res1 = bot.run_once(now_utc)
    assert res1.get("error")

    # Cycle 2: healthy client
    bot.stock_client = HealthyStockClient()
    scanner.stock_client = bot.stock_client

    res2 = bot.run_once(now_utc)
    assert "error" not in res2
    assert scanner.last_scan_attempts == 2
    assert scanner.last_scan_errors == 0

    # Cycle 3: failing client back in
    bot.stock_client = RaisingStockClient()
    scanner.stock_client = bot.stock_client

    res3 = bot.run_once(now_utc)
    assert res3.get("error")
    assert scanner.last_scan_attempts == 2
    assert scanner.last_scan_errors == 2
    assert not bot.kill_switch.tripped


def test_run_once_partial_scan_failure_no_error_six_cycles(monkeypatch: pytest.MonkeyPatch) -> None:
    bot = LiveMarketBot()
    bot.global_universe = ["AAPL", "MSFT"]

    class FakeAccount:
        cash = "100000"
        equity = "100000"
        buying_power = "200000"
        last_equity = "100000"

    class FakeTradingClient:
        def get_account(self):
            return FakeAccount()
        def get_all_positions(self):
            return []
        def get_orders(self, req):
            return []

    bot.trading_client = FakeTradingClient()
    bot.portfolio_manager = LivePortfolioManager(bot.trading_client, bot.logger)

    class FakeBar:
        def __init__(self, ts, o, h, l, c, v):
            self.timestamp = ts
            self.open = o
            self.high = h
            self.low = l
            self.close = c
            self.volume = v
    class FakeBarsResponse:
        def __init__(self, data):
            self.data = data

    class MixedStockClient:
        def get_stock_bars(self, req):
            sym = req.symbol_or_symbols
            if sym == "AAPL":
                raise RuntimeError("AAPL failed")
            now_utc = getattr(req, 'end', datetime(2026, 10, 18, 10, 10, 0, tzinfo=timezone.utc))
            if now_utc.tzinfo is None:
                now_utc = now_utc.replace(tzinfo=timezone.utc)
            minute = (now_utc.minute // 5) * 5
            bar_time = now_utc.replace(minute=minute, second=0, microsecond=0)
            expected_last_bar_start = (bar_time - timedelta(minutes=5)).replace(tzinfo=timezone.utc)
            bars = [FakeBar((expected_last_bar_start - timedelta(minutes=5 * i)).replace(tzinfo=timezone.utc), 100, 101, 99, 100, 1000) for i in range(50, 0, -1)]
            bars.append(FakeBar(expected_last_bar_start.replace(tzinfo=timezone.utc), 100, 150, 50, 100, 1000))
            return FakeBarsResponse({sym: bars})

    bot.stock_client = MixedStockClient()
    bot.scanner = MarketScanner(bot.global_universe, bot.stock_client, bot.logger)

    class FakeStrategyNoSignal:
        def analyze(self, snapshot):
            class Analysis:
                passed = False
                reason = "no signal"
            return Analysis()
        def signal(self, snapshot):
            return None

    bot.strategy = FakeStrategyNoSignal()
    bot.use_legacy = True

    monkeypatch.setattr(MarketScanner, "is_session_open", lambda sym, now: (True, "Open"))
    now_utc = datetime(2026, 10, 18, 10, 10, 0, tzinfo=timezone.utc)

    for _ in range(6):
        res = bot.run_once(now_utc)
        assert "error" not in res
        assert res.get("orders_sent") == 0
        assert not bot.kill_switch.tripped


def test_run_once_partial_scan_failure_not_cycle_error(monkeypatch: pytest.MonkeyPatch) -> None:
    bot = LiveMarketBot()
    bot.global_universe = ["AAPL", "MSFT"]

    class FakeAccount:
        cash = "100000"
        equity = "100000"
        buying_power = "200000"
        last_equity = "100000"

    class FakeTradingClient:
        def get_account(self):
            return FakeAccount()
        def get_all_positions(self):
            return []
        def get_orders(self, req):
            return []

    bot.trading_client = FakeTradingClient()
    bot.portfolio_manager = LivePortfolioManager(bot.trading_client, bot.logger)

    class FakeBar:
        def __init__(self, ts, o, h, l, c, v):
            self.timestamp = ts
            self.open = o
            self.high = h
            self.low = l
            self.close = c
            self.volume = v
    class FakeBarsResponse:
        def __init__(self, data):
            self.data = data

    class MixedStockClient:
        def get_stock_bars(self, req):
            sym = req.symbol_or_symbols
            if sym == "AAPL":
                raise RuntimeError("AAPL failed")
            now_utc = getattr(req, 'end', datetime(2026, 10, 18, 10, 10, 0, tzinfo=timezone.utc))
            if now_utc.tzinfo is None:
                now_utc = now_utc.replace(tzinfo=timezone.utc)
            minute = (now_utc.minute // 5) * 5
            bar_time = now_utc.replace(minute=minute, second=0, microsecond=0)
            expected_last_bar_start = (bar_time - timedelta(minutes=5)).replace(tzinfo=timezone.utc)
            bars = [FakeBar((expected_last_bar_start - timedelta(minutes=5 * i)).replace(tzinfo=timezone.utc), 100, 101, 99, 100, 1000) for i in range(50, 0, -1)]
            bars.append(FakeBar(expected_last_bar_start.replace(tzinfo=timezone.utc), 100, 150, 50, 100, 1000))
            return FakeBarsResponse({sym: bars})

    bot.stock_client = MixedStockClient()
    bot.scanner = MarketScanner(bot.global_universe, bot.stock_client, bot.logger)

    class FakeStrategyNoSignal:
        def analyze(self, snapshot):
            class Analysis:
                passed = False
                reason = "no signal"
            return Analysis()
        def signal(self, snapshot):
            return None

    bot.strategy = FakeStrategyNoSignal()
    bot.use_legacy = True

    monkeypatch.setattr(MarketScanner, "is_session_open", lambda sym, now: (True, "Open"))
    now_utc = datetime(2026, 10, 18, 10, 10, 0, tzinfo=timezone.utc)

    res = bot.run_once(now_utc)
    assert not res.get("error")


def test_failures_success_reset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAX_CONSECUTIVE_ERRORS", "5")
    bot = LiveMarketBot()

    class FlakyClient:
        def __init__(self):
            self.fail = True
        def get_account(self):
            if self.fail:
                raise RuntimeError("error")
            class Acc:
                cash = "100000"
                equity = "100000"
                buying_power = "200000"
                last_equity = "100000"
            return Acc()
        def get_all_positions(self):
            return []
        def get_orders(self, req):
            return []

    client = FlakyClient()
    bot.trading_client = client
    bot.portfolio_manager = LivePortfolioManager(bot.trading_client, bot.logger)

    now_utc = datetime(2026, 10, 18, 10, 10, 0, tzinfo=timezone.utc)

    for _ in range(4):
        bot.run_once(now_utc)

    client.fail = False
    monkeypatch.setattr(MarketScanner, "is_session_open", lambda sym, now: (False, "Closed"))
    bot.run_once(now_utc)
    assert not bot.kill_switch.tripped

    client.fail = True
    for _ in range(4):
        bot.run_once(now_utc)
        assert not bot.kill_switch.tripped


def test_consecutive_submission_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAX_CONSECUTIVE_ERRORS", "5")
    monkeypatch.setenv("MAX_POSITION_PCT", "20")
    bot = LiveMarketBot()

    class FakeAccount:
        cash = "100000"
        equity = "100000"
        buying_power = "200000"
        last_equity = "100000"

    class FailingTradingClient:
        def get_account(self):
            return FakeAccount()
        def get_all_positions(self):
            return []
        def get_orders(self, req):
            return []
        def submit_order(self, req):
            raise RuntimeError("submit error")

    bot.trading_client = FailingTradingClient()
    bot.portfolio_manager = LivePortfolioManager(bot.trading_client, bot.logger)
    bot.global_universe = ["AAPL"]
    bot.scanner = MarketScanner(bot.global_universe, bot.stock_client, bot.logger)

    class FakeStrategy:
        def analyze(self, snapshot):
            class Analysis:
                passed = True
                reason = "ok"
            return Analysis()
        def signal(self, snapshot):
            return TradeSignal(
                symbol="AAPL",
                side=Side.BUY,
                entry_price=100.0,
                stop_price=99.0,
                target_price=103.0,
                confidence=0.9,
                timestamp=snapshot.as_of,
                reason="signal",
            )

    bot.strategy = FakeStrategy()
    bot.use_legacy = True
    monkeypatch.setattr(MarketScanner, "is_session_open", lambda sym, now: (True, "Open"))

    class FakeBar:
        def __init__(self, ts, o, h, l, c, v):
            self.timestamp = ts
            self.open = o
            self.high = h
            self.low = l
            self.close = c
            self.volume = v
    class FakeBarsResponse:
        def __init__(self, data):
            self.data = data
    class FakeStockClient:
        def get_stock_bars(self, req):
            end_dt = getattr(req, 'end', datetime(2026, 10, 19, 14, 10, 0, tzinfo=timezone.utc))
            if end_dt.tzinfo is None:
                end_dt = end_dt.replace(tzinfo=timezone.utc)
            expected_last_1m_bar_start = (
                end_dt.replace(second=0, microsecond=0) - timedelta(minutes=1)
            ).replace(tzinfo=timezone.utc)
            bars = [
                FakeBar(
                    (expected_last_1m_bar_start - timedelta(minutes=i)).replace(tzinfo=timezone.utc),
                    100, 101, 99, 100, 1000,
                )
                for i in range(50, 0, -1)
            ]
            bars.append(
                FakeBar(expected_last_1m_bar_start, 100, 150, 50, 100, 1000)
            )
            symbols = (
                req.symbol_or_symbols
                if isinstance(req.symbol_or_symbols, (list, tuple))
                else [req.symbol_or_symbols]
            )
            return FakeBarsResponse({symbol: bars for symbol in symbols})

    bot.stock_client = FakeStockClient()
    bot.scanner = MarketScanner(bot.global_universe, bot.stock_client, bot.logger)

    now_utc = datetime(2026, 10, 19, 14, 10, 0, tzinfo=timezone.utc)

    for _ in range(4):
        res = bot.run_once(now_utc)
        assert res.get("error")
        assert not bot.kill_switch.tripped

    res5 = bot.run_once(now_utc)
    assert res5.get("error")
    assert bot.kill_switch.tripped


def test_kill_switch_settings_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAX_DAILY_LOSS_PCT", "3")
    monkeypatch.setenv("MAX_CONSECUTIVE_ERRORS", "4")
    s = Settings()
    assert s.max_daily_loss_pct == 0.03
    assert s.max_consecutive_errors == 4


def test_kill_switch_consecutive_errors() -> None:
    ks = KillSwitch(max_consecutive_errors=5, max_daily_loss_pct=0.02)
    assert not ks.tripped
    for _ in range(4):
        ks.record_error()
        assert not ks.tripped

    ks.record_error()
    assert ks.tripped
    assert "consecutive errors" in ks.reason


def test_submit_bracket_orders_sub_minimum(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RISK_PER_TRADE_PCT", "0.5")
    monkeypatch.setenv("MAX_POSITION_PCT", "20")
    monkeypatch.setenv("MAX_PORTFOLIO_RISK_PCT", "2")
    settings = Settings()

    class FakeTradingClient:
        def __init__(self) -> None:
            self.submitted_orders: list[Any] = []

        def submit_order(self, order_req: Any) -> Any:
            self.submitted_orders.append(order_req)
            return object()

    fake_client = FakeTradingClient()
    manager = LivePortfolioManager(fake_client, logging.getLogger("test"))

    top_skip = [("AAPL", 0.9, Side.BUY, "r", 500.0, 400.0, 600.0)]
    manager.submit_bracket_orders(top_skip, set(), 10_000.0, settings)
    assert len(fake_client.submitted_orders) == 0
    assert manager.last_submit_failures == 0


def test_submit_bracket_orders_position_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RISK_PER_TRADE_PCT", "0.5")
    monkeypatch.setenv("MAX_POSITION_PCT", "20")
    monkeypatch.setenv("MAX_SINGLE_POSITION_PCT", "20")
    monkeypatch.setenv("MAX_PORTFOLIO_RISK_PCT", "2")
    settings = Settings()

    class FakeTradingClient:
        def __init__(self) -> None:
            self.submitted_orders: list[Any] = []

        def submit_order(self, order_req: Any) -> Any:
            self.submitted_orders.append(order_req)
            return object()

    fake_client = FakeTradingClient()
    manager = LivePortfolioManager(fake_client, logging.getLogger("test"))

    top_cap = [("AAPL", 0.9, Side.BUY, "r", 500.0, 495.0, 520.0)]
    manager.submit_bracket_orders(top_cap, set(), 10_000.0, settings)
    assert len(fake_client.submitted_orders) == 1
    assert fake_client.submitted_orders[0].qty == 4


def test_kill_switch_daily_loss() -> None:
    ks = KillSwitch(max_consecutive_errors=5, max_daily_loss_pct=0.02)
    assert not ks.tripped

    # 1% loss (99,000 vs 100,000) does not trip
    ks.check_daily_loss(100_000.0, 99_000.0)
    assert not ks.tripped

    # 3% loss (97,000 vs 100,000) trips (>= 2%)
    ks.check_daily_loss(100_000.0, 97_000.0)
    assert ks.tripped
    assert "max daily loss" in ks.reason


def test_tripped_bot_halts_and_skips_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    bot = LiveMarketBot()
    bot.kill_switch._tripped = True
    bot.kill_switch._reason = "forced trip"

    scan_called = False
    def fake_scan(*args, **kwargs):
        nonlocal scan_called
        scan_called = True
        return [], []

    monkeypatch.setattr(bot.scanner, "scan_universe", fake_scan)

    class FakeTradingClient:
        def __init__(self):
            self.orders = []
        def get_account(self):
            class Acc:
                cash = "100000"
                equity = "100000"
                buying_power = "200000"
            return Acc()
        def get_all_positions(self):
            return []
        def get_orders(self, req):
            return []
        def submit_order(self, req):
            self.orders.append(req)
            return object()

    bot.trading_client = FakeTradingClient()
    bot.portfolio_manager = LivePortfolioManager(bot.trading_client, bot.logger)

    now_utc = datetime(2026, 10, 18, 10, 10, 0, tzinfo=timezone.utc)
    metrics = bot.run_cycle(now_utc)

    assert metrics["halted"] is True
    assert metrics["orders_sent"] == 0
    assert not scan_called


def test_trading_mode_selects_matching_alpaca_endpoint(monkeypatch):
    monkeypatch.delenv("APCA_API_BASE_URL", raising=False)
    monkeypatch.setenv("MM_TRADING_MODE", "paper")
    paper = Settings()
    assert paper.trading_mode == "paper"
    assert paper.alpaca_base_url == "https://paper-api.alpaca.markets"

    monkeypatch.setenv("MM_TRADING_MODE", "live")
    live = Settings()
    assert live.trading_mode == "live"
    assert live.alpaca_base_url == "https://api.alpaca.markets"


def test_trading_mode_rejects_invalid_or_mismatched_environment(monkeypatch):
    monkeypatch.setenv("MM_TRADING_MODE", "production")
    with pytest.raises(ValueError, match="MM_TRADING_MODE"):
        Settings()

    monkeypatch.setenv("MM_TRADING_MODE", "live")
    monkeypatch.setenv("APCA_API_BASE_URL", "https://paper-api.alpaca.markets")
    with pytest.raises(ValueError, match="must match MM_TRADING_MODE"):
        Settings()


def test_trading_client_uses_selected_paper_or_live_mode(monkeypatch):
    from money_mintter.core.live_bot import _create_trading_client

    calls = []

    class FakeTradingClient:
        def __init__(self, **kwargs):
            calls.append(kwargs)

    monkeypatch.setattr("money_mintter.core.live_bot.TradingClient", FakeTradingClient)
    monkeypatch.delenv("APCA_API_BASE_URL", raising=False)
    monkeypatch.setenv("MM_TRADING_MODE", "paper")
    _create_trading_client(Settings(), "paper-key", "paper-secret")
    monkeypatch.setenv("MM_TRADING_MODE", "live")
    _create_trading_client(Settings(), "live-key", "live-secret")

    assert calls[0]["paper"] is True
    assert calls[0]["url_override"] == "https://paper-api.alpaca.markets"
    assert calls[1]["paper"] is False
    assert calls[1]["url_override"] == "https://api.alpaca.markets"



def test_ict_signal_score_floor_is_configurable_and_validated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MIN_ICT_SIGNAL_SCORE", "5")
    assert Settings().min_ict_signal_score == 5

    for invalid in ("0", "9", "4.5"):
        monkeypatch.setenv("MIN_ICT_SIGNAL_SCORE", invalid)
        with pytest.raises(ValueError, match="MIN_ICT_SIGNAL_SCORE"):
            Settings()
