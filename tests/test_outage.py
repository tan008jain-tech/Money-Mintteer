from __future__ import annotations

import logging
import pytest
import requests
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock
from types import SimpleNamespace

from money_mintter.config import Settings
from money_mintter.core.live_bot import (
    ConnectivityError,
    is_connectivity_error,
    LivePortfolioManager,
    LiveMarketBot,
)


@pytest.fixture(autouse=True)
def _small_l1_health_floor_for_single_symbol_tests(monkeypatch, tmp_path):
    monkeypatch.setenv("MIN_UNIVERSE_HEALTH", "1")
    monkeypatch.setenv("MAX_UNIVERSE_CACHE_AGE_HOURS", "24")
    monkeypatch.setenv("ALPACA_HISTORICAL_FEED", "sip")
    monkeypatch.setenv("ALPACA_REALTIME_FEED", "sip")
    monkeypatch.setenv("ALPACA_ALLOW_HISTORICAL_FEED_FALLBACK", "false")
    monkeypatch.setenv("MM_CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("MONEY_MINTTER_TEMP_DIR", str(tmp_path))


def test_is_connectivity_error_cases():
    # Breaks if is_connectivity_error or ConnectivityError is removed/altered
    assert is_connectivity_error(ConnectivityError("test")) is True
    assert is_connectivity_error(requests.exceptions.ConnectionError("conn")) is True
    assert is_connectivity_error(requests.exceptions.Timeout("timeout")) is True
    assert is_connectivity_error(requests.exceptions.ReadTimeout("read")) is True
    assert is_connectivity_error(requests.exceptions.ConnectTimeout("connect")) is True

    cause_exc = RuntimeError("wrapper")
    cause_exc.__cause__ = requests.exceptions.ConnectionError("inner")
    assert is_connectivity_error(cause_exc) is True

    assert is_connectivity_error(ValueError("invalid")) is False
    assert is_connectivity_error(RuntimeError("plain")) is False


def test_run_once_outage_recovery_and_kill_switch(monkeypatch):
    # Breaks if outage handling or record_error logic in run_once is removed
    monkeypatch.setattr("money_mintter.core.live_bot.TradingClient", MagicMock())
    monkeypatch.setattr("money_mintter.core.live_bot.StockHistoricalDataClient", MagicMock())
    bot = LiveMarketBot()
    bot.logger.setLevel(logging.INFO)
    bot.trading_client = MagicMock()
    bot.stock_client = MagicMock()
    bot.portfolio_manager.trading_client = bot.trading_client
    bot.portfolio_manager.fetch_open_order_symbols = MagicMock(return_value=set())

    bot.portfolio_manager.fetch_account_and_positions = MagicMock(
        side_effect=requests.exceptions.ConnectionError("network down")
    )

    now = datetime(2026, 10, 22, 10, 0, tzinfo=timezone.utc)
    for i in range(10):
        res = bot.run_once(now + timedelta(seconds=i * 10))
        assert res.get("error") is True
        assert res.get("outage") is True
        assert bot.kill_switch.tripped is False

    bot.portfolio_manager.last_equity = 100000.0
    bot.portfolio_manager.fetch_account_and_positions = MagicMock(
        return_value=(100000.0, 100000.0, 200000.0, [], [], set())
    )
    bot.morning = MagicMock()
    bot.morning.window.opening = now
    bot.morning.cycle.return_value = {"orders_sent":0}

    res_success = bot.run_once(now + timedelta(seconds=120))
    assert res_success.get("error") is None or res_success.get("error") is False

    bot.portfolio_manager.fetch_account_and_positions = MagicMock(
        side_effect=ValueError("logic error")
    )
    for i in range(5):
        bot.run_once(now + timedelta(seconds=150 + i * 10))

    assert bot.kill_switch.tripped is True


def test_outage_exceeds_max_outage_minutes():
    # Breaks if max_outage_minutes check or kill_switch.trip is removed
    bot = LiveMarketBot()
    bot.trading_client = MagicMock()
    bot.stock_client = MagicMock()
    bot.portfolio_manager.trading_client = bot.trading_client
    bot.portfolio_manager.fetch_open_order_symbols = MagicMock(return_value=set())
    bot.settings = Settings(max_outage_minutes=1)

    now = datetime(2026, 10, 22, 10, 0, tzinfo=timezone.utc)
    bot.portfolio_manager.fetch_account_and_positions = MagicMock(
        side_effect=requests.exceptions.ConnectionError("down")
    )

    bot.run_once(now)
    assert bot.kill_switch.tripped is False

    bot.run_once(now + timedelta(seconds=65))
    assert bot.kill_switch.tripped is True
    assert "outage" in bot.kill_switch.reason.lower()


def test_flatten_without_journal_closes_all_broker_positions_and_cancels_gtc_orders():
    client = MagicMock()
    positions = {
        "AAPL": SimpleNamespace(symbol="AAPL", qty="20", avg_entry_price="150.0", current_price="150.0", unrealized_pl="0.0"),
        "MSFT": SimpleNamespace(symbol="MSFT", qty="10", avg_entry_price="300.0", current_price="300.0", unrealized_pl="0.0"),
    }
    manual_gtc = SimpleNamespace(
        id="manual-msft-gtc", symbol="MSFT", time_in_force="gtc", status="new"
    )
    open_orders = [manual_gtc]
    close_orders = {}

    client.get_all_positions.side_effect = lambda: list(positions.values())
    client.get_orders.side_effect = lambda request: list(open_orders)
    client.get_order_by_id.side_effect = lambda order_id: close_orders[str(order_id)]

    def close_all_positions(cancel_orders=None):
        assert cancel_orders is True
        for order in open_orders:
            order.status = "canceled"
        open_orders.clear()
        results = []
        for symbol, position in list(positions.items()):
            order_id = f"close-{symbol.lower()}"
            close_order = SimpleNamespace(
                id=order_id,
                symbol=symbol,
                status="filled",
                qty=str(abs(float(position.qty))),
                filled_qty=str(abs(float(position.qty))),
            )
            close_orders[order_id] = close_order
            results.append(SimpleNamespace(
                order_id=order_id,
                status=200,
                symbol=symbol,
                body=close_order,
            ))
        positions.clear()
        return results

    client.close_all_positions.side_effect = close_all_positions

    pm = LivePortfolioManager(client, logging.getLogger("no_journal_manual_holdings"))
    result = pm.flatten_all(sleep_fn=lambda _: None, max_wait_seconds=60, retry_delay=15)

    assert result == []
    client.close_all_positions.assert_called_once_with(cancel_orders=True)
    assert manual_gtc.status == "canceled"
    assert positions == {}
    assert open_orders == []


def test_flatten_without_journal_cancels_open_orders_even_without_positions():
    client = MagicMock()
    open_order = SimpleNamespace(
        id="manual-aapl-gtc", symbol="AAPL", time_in_force="gtc", status="new"
    )
    open_orders = [open_order]
    client.get_all_positions.return_value = []
    client.get_orders.side_effect = lambda request: list(open_orders)

    def close_all_positions(cancel_orders=None):
        assert cancel_orders is True
        open_order.status = "canceled"
        open_orders.clear()
        return []

    client.close_all_positions.side_effect = close_all_positions

    pm = LivePortfolioManager(client, logging.getLogger("no_journal_open_order"))
    result = pm.flatten_all(sleep_fn=lambda _: None, max_wait_seconds=2, retry_delay=1)

    assert result == []
    client.close_all_positions.assert_called_once_with(cancel_orders=True)
    assert open_order.status == "canceled"
    assert open_orders == []


def test_flatten_without_journal_fails_closed_when_position_snapshot_is_unavailable():
    client = MagicMock()
    client.get_all_positions.side_effect = RuntimeError("positions endpoint down")

    pm = LivePortfolioManager(client, logging.getLogger("no_journal_positions_down"))
    result = pm.flatten_all(sleep_fn=lambda _: None, max_wait_seconds=2, retry_delay=1)

    assert result == ["UNKNOWN"]
    client.close_all_positions.assert_not_called()


def test_flatten_without_journal_fails_closed_when_open_order_has_no_symbol():
    client = MagicMock()
    client.get_account.return_value = SimpleNamespace(
        cash="100000.0", equity="100000.0", buying_power="100000.0", last_equity="100000.0"
    )
    client.get_all_positions.return_value = []
    client.get_orders.return_value = [SimpleNamespace(id="unidentified-order")]

    pm = LivePortfolioManager(client, logging.getLogger("unidentified_manual_order"))
    result = pm.flatten_all(sleep_fn=lambda _: None, max_wait_seconds=2, retry_delay=1)

    assert result == ["UNKNOWN"]
    client.close_all_positions.assert_not_called()
    client.cancel_orders.assert_not_called()


def test_flatten_without_journal_requires_successful_open_order_verification():
    client = MagicMock()
    client.get_account.return_value = SimpleNamespace(
        cash="100000.0", equity="100000.0", buying_power="100000.0", last_equity="100000.0"
    )
    client.get_all_positions.return_value = []
    client.get_orders.side_effect = RuntimeError("orders endpoint unavailable")

    pm = LivePortfolioManager(client, logging.getLogger("test_flatten_unknown_orders"))
    result = pm.flatten_all(sleep_fn=lambda _: None, max_wait_seconds=2, retry_delay=1)

    assert result == ["UNKNOWN"]
    client.close_all_positions.assert_not_called()
    client.cancel_orders.assert_not_called()


def test_run_session_safe_flatten_logging(caplog):
    # Breaks if _safe_flatten logging CRITICAL "POSITIONS MAY STILL BE OPEN" for non-empty or UNKNOWN is removed
    bot = LiveMarketBot()
    clock = MagicMock(is_open=True, next_open=datetime.now(timezone.utc), next_close=datetime.now(timezone.utc) + timedelta(hours=1))
    bot.trading_client.get_clock = MagicMock(return_value=clock)
    bot.trading_client.get_account = MagicMock(return_value=MagicMock(cash="100000", equity="100000", buying_power="100000", last_equity="100000"))

    # Case 1: flatten_all returns ["AAPL"]
    bot.portfolio_manager.flatten_all = MagicMock(return_value=["AAPL"])
    with caplog.at_level(logging.CRITICAL):
        caplog.clear()
        res1 = bot.run_session(now_fn=lambda: datetime.now(timezone.utc) + timedelta(hours=2), sleep_fn=lambda s: None)
    assert res1["status"] == "flatten_incomplete"
    assert "POSITIONS MAY STILL BE OPEN" in caplog.text

    # Case 2: flatten_all returns ["UNKNOWN"]
    bot.portfolio_manager.flatten_all = MagicMock(return_value=["UNKNOWN"])
    with caplog.at_level(logging.CRITICAL):
        caplog.clear()
        res2 = bot.run_session(now_fn=lambda: datetime.now(timezone.utc) + timedelta(hours=2), sleep_fn=lambda s: None)
    assert res2["status"] == "flatten_incomplete"
    assert "POSITIONS MAY STILL BE OPEN" in caplog.text
    assert "position state could not be verified" in caplog.text


def test_main_banner_positions_open_symbol(capsys, monkeypatch):
    # Breaks if main() printing banner containing the symbol when remaining is ["AAPL"] is removed
    from money_mintter.core import live_bot

    class MockLock:
        def acquire(self):
            return True
        def release(self):
            pass

    monkeypatch.setattr(live_bot, "SessionLock", lambda path: MockLock())

    class MockBot:
        quote_stream = MagicMock()
        def run_session(self):
            return {"status": "flatten_incomplete", "cycles": 5, "orders_sent": 2, "errors": 0, "remaining": ["AAPL"]}

    monkeypatch.setattr(live_bot, "LiveMarketBot", lambda **kw: MockBot())

    code = live_bot.main()
    captured = capsys.readouterr()
    assert "AAPL" in captured.out
    assert "POSITIONS MAY STILL BE OPEN" in captured.out


def test_account_snapshot_rejects_non_finite_equity():
    client = MagicMock()
    client.get_account.return_value = SimpleNamespace(
        cash="100.0", equity="nan", buying_power="100.0", last_equity="100.0"
    )
    pm = LivePortfolioManager(client, logging.getLogger("non_finite_account"))

    with pytest.raises(RuntimeError, match="non-finite cash, equity, or buying power"):
        pm.fetch_account_and_positions()


def test_position_snapshot_rejects_non_finite_quantity():
    client = MagicMock()
    client.get_account.return_value = SimpleNamespace(
        cash="100.0", equity="100.0", buying_power="100.0", last_equity="100.0"
    )
    client.get_all_positions.return_value = [
        SimpleNamespace(
            symbol="AAPL",
            qty="nan",
            avg_entry_price="10.0",
            current_price="10.0",
            unrealized_pl="0.0",
        )
    ]
    pm = LivePortfolioManager(client, logging.getLogger("non_finite_position"))

    with pytest.raises(RuntimeError, match="non-finite values for AAPL"):
        pm.fetch_account_and_positions()


def test_settings_reject_non_finite_numeric_values():
    with pytest.raises(ValueError, match="quote_max_age_seconds must be finite"):
        Settings(quote_max_age_seconds=float("nan"))

    with pytest.raises(ValueError, match="min_gross_to_cost_multiple must be finite"):
        Settings(min_gross_to_cost_multiple=float("inf"))

    with pytest.raises(ValueError, match="commission_per_order_usd must be finite"):
        Settings(commission_per_order_usd=float("-inf"))


def test_settings_validation_outage_and_flatten():
    # Breaks if max_outage_minutes or flatten_max_wait_seconds validation in Settings is removed
    s = Settings()
    assert s.max_outage_minutes == 15
    assert s.flatten_max_wait_seconds == 600

    with pytest.raises(ValueError, match="max_outage_minutes"):
        Settings(max_outage_minutes=0)

    with pytest.raises(ValueError, match="flatten_max_wait_seconds"):
        Settings(flatten_max_wait_seconds=-1)


def test_main_banner_positions_open(capsys, monkeypatch):
    # Breaks if main banner printing for remaining positions is removed
    from money_mintter.core import live_bot

    class MockLock:
        def acquire(self):
            return True
        def release(self):
            pass

    monkeypatch.setattr(live_bot, "SessionLock", lambda path: MockLock())

    class MockBot:
        quote_stream = MagicMock()
        def run_session(self):
            return {"status": "flatten_incomplete", "cycles": 5, "orders_sent": 2, "errors": 0, "remaining": ["AAPL"]}

    monkeypatch.setattr(live_bot, "LiveMarketBot", lambda **kw: MockBot())

    code = live_bot.main()
    captured = capsys.readouterr()
    assert "POSITIONS MAY STILL BE OPEN" in captured.out or "CHECK ALPACA" in captured.out


def test_mid_session_outage_continuation_and_flatten():
    # Breaks if run_session outage handling or final flatten execution is removed
    bot = LiveMarketBot()
    bot.portfolio_manager.last_equity = 100000.0
    bot.trading_client.get_all_positions = MagicMock(return_value=[])
    bot.trading_client.get = MagicMock(return_value=[])
    
    clock = MagicMock()
    clock.is_open = True
    now_val = datetime(2026, 10, 22, 10, 0, tzinfo=timezone.utc)
    clock.next_close = now_val + timedelta(minutes=10)
    bot.trading_client.get_clock = MagicMock(return_value=clock)

    call_count = [0]
    def mock_run_once(now):
        call_count[0] += 1
        if call_count[0] == 1:
            raise requests.exceptions.ConnectionError("outage")
        return {"evaluated": 1, "signals": 0, "orders_sent": 0}

    bot.run_once = mock_run_once
    bot.portfolio_manager.flatten_all = MagicMock(return_value=[])
    bot.portfolio_manager.fetch_account_and_positions = MagicMock(
        return_value=(100000.0, 100000.0, 100000.0, [], [], set())
    )
    bot.portfolio_manager.fetch_open_order_symbols = MagicMock(return_value=set())

    current_time = now_val
    def mock_now():
        return current_time

    def mock_sleep(secs):
        nonlocal current_time
        current_time += timedelta(seconds=secs)

    res = bot.run_session(now_fn=mock_now, sleep_fn=mock_sleep)
    assert res["status"] == "completed"
    bot.portfolio_manager.flatten_all.assert_called_once()
