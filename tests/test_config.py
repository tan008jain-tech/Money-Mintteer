import logging
from datetime import datetime, timezone

import pytest

from money_mintter.config import Settings
from money_mintter.core.killswitch import KillSwitch
from money_mintter.core.live_bot import LiveMarketBot, LivePortfolioManager, next_bar_boundary, normalize_symbol


def test_settings_keep_existing_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "INITIAL_CAPITAL",
        "BASE_CURRENCY",
        "MIN_CANDIDATE_SCORE",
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


def test_next_bar_boundary() -> None:
    t1 = datetime(2026, 10, 18, 10, 3, 20, tzinfo=timezone.utc)
    assert next_bar_boundary(t1) == datetime(2026, 10, 18, 10, 5, 20, tzinfo=timezone.utc)

    t2 = datetime(2026, 10, 18, 10, 5, 21, tzinfo=timezone.utc)
    assert next_bar_boundary(t2) == datetime(2026, 10, 18, 10, 10, 20, tzinfo=timezone.utc)

    t3 = datetime(2026, 10, 18, 10, 59, 59, tzinfo=timezone.utc)
    assert next_bar_boundary(t3) == datetime(2026, 10, 18, 11, 0, 20, tzinfo=timezone.utc)


def test_normalize_symbol_brk() -> None:
    assert normalize_symbol("BRK-B") == normalize_symbol("BRKB")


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
    monkeypatch.setattr("money_mintter.core.live_bot.MorningSession.start", fake_scan)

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
        return None
    monkeypatch.setattr("money_mintter.core.live_bot.MorningSession.start", fake_scan2)
    res2 = bot2.run_cycle(now_utc, monitor_only=True)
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

    monkeypatch.setattr("money_mintter.core.live_bot.MorningSession.start", fake_scan)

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
