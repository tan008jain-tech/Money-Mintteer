from __future__ import annotations

import os
import time
import logging
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
import pytest

from money_mintter.config import Settings
from money_mintter.core.session_lock import SessionLock
from money_mintter.core.live_bot import LiveMarketBot, LivePortfolioManager, main


class FakeClock:
    def __init__(self, is_open: bool, next_open: datetime, next_close: datetime) -> None:
        self.is_open = is_open
        self.next_open = next_open
        self.next_close = next_close


class FakeTradingClient:
    def __init__(self, clock: FakeClock, positions: list[dict] = None) -> None:
        self.clock = clock
        self._positions = positions or []
        self.cancel_orders_calls = 0
        self.close_all_positions_calls = 0
        self.cancel_orders_raises = False
        self.close_all_positions_raises = False
        self.call_order = []

    def get_clock(self):
        return self.clock

    def cancel_orders(self):
        self.call_order.append("cancel_orders")
        self.cancel_orders_calls += 1
        if self.cancel_orders_raises:
            raise RuntimeError("Cancel orders failed")
        return []

    def close_all_positions(self, cancel_orders: bool | None = None):
        # Alpaca performs this cancellation inside the close-all request when
        # cancel_orders=True; model that atomic API contract in this fake.
        if cancel_orders:
            self.call_order.append("cancel_orders")
            self.cancel_orders_calls += 1
        self.call_order.append("close_all_positions")
        self.close_all_positions_calls += 1
        if self.close_all_positions_raises:
            raise RuntimeError("Close all positions failed")
        return []

    def get_all_positions(self):
        class Pos:
            def __init__(self, sym):
                self.symbol = sym
                self.qty = "10"
                self.avg_entry_price = "100.0"
                self.current_price = "100.0"
                self.unrealized_pl = "0.0"
        return [Pos(p["symbol"]) for p in self._positions]

    def get_account(self):
        class Acc:
            cash = "50000.0"
            equity = "100000.0"
            buying_power = "100000.0"
            last_equity = "100000.0"
        return Acc()

    def get_orders(self, req):
        return []


def test_settings_defaults_and_validation():
    settings = Settings()
    assert settings.flatten_minutes_before_close == 5
    assert settings.no_new_entries_minutes_before_close == 30
    assert settings.max_wait_for_open_minutes == 45

    with pytest.raises(ValueError, match="flatten_minutes_before_close"):
        Settings(flatten_minutes_before_close=0)

    with pytest.raises(ValueError, match="no_new_entries_minutes_before_close"):
        Settings(flatten_minutes_before_close=10, no_new_entries_minutes_before_close=10)

    with pytest.raises(ValueError, match="max_wait_for_open_minutes"):
        Settings(max_wait_for_open_minutes=-1)


def test_session_lock(tmp_path):
    lock_path = str(tmp_path / "test_session.lock")
    lock1 = SessionLock(lock_path, stale_hours=12)
    assert lock1.acquire() is True

    lock2 = SessionLock(lock_path, stale_hours=12)
    assert lock2.acquire() is False

    lock1.release()
    assert lock2.acquire() is True
    lock2.release()

    lock3 = SessionLock(lock_path, stale_hours=12)
    assert lock3.acquire() is True
    old_time = time.time() - 13 * 3600
    os.utime(lock_path, (old_time, old_time))

    lock4 = SessionLock(lock_path, stale_hours=12)
    assert lock4.acquire() is False  # A live owner cannot time out.
    lock3.release()
    assert lock4.acquire() is True
    lock4.release()


def test_market_closed_skipped(monkeypatch):
    bot = LiveMarketBot()
    t0 = datetime(2026, 10, 21, 10, 0, tzinfo=timezone.utc)
    clock = FakeClock(is_open=False, next_open=t0 + timedelta(hours=3), next_close=t0 + timedelta(hours=9))
    client = FakeTradingClient(clock)
    bot.trading_client = client
    bot.portfolio_manager = LivePortfolioManager(client, bot.logger)

    run_once_called = [False]
    monkeypatch.setattr(bot, "run_once", lambda now: run_once_called.__setitem__(0, True) or {"orders_sent": 0})

    res = bot.run_session(now_fn=lambda: t0, sleep_fn=lambda s: None)
    assert res["status"] == "skipped_market_closed"
    assert not run_once_called[0]
    assert client.cancel_orders_calls == 0
    assert client.close_all_positions_calls == 0


def test_market_closed_waits_then_runs(monkeypatch):
    bot = LiveMarketBot()
    t0 = datetime(2026, 10, 21, 9, 20, tzinfo=timezone.utc)
    t_open = datetime(2026, 10, 21, 9, 30, tzinfo=timezone.utc)
    t_close = datetime(2026, 10, 21, 16, 0, tzinfo=timezone.utc)

    clock_closed = FakeClock(is_open=False, next_open=t_open, next_close=t_close)
    clock_open = FakeClock(is_open=True, next_open=t_open, next_close=t_close)

    client = FakeTradingClient(clock_closed)
    bot.trading_client = client
    bot.portfolio_manager = LivePortfolioManager(client, bot.logger)

    current_time = t0
    sleep_calls = []
    def fake_sleep(secs):
        nonlocal current_time, client
        sleep_calls.append(secs)
        current_time += timedelta(seconds=secs)
        if current_time >= t_open:
            client.clock = clock_open

    monkeypatch.setattr(bot, "run_once", lambda now: {"orders_sent": 1})

    flatten_at = t_close - timedelta(minutes=bot.settings.flatten_minutes_before_close)
    res = bot.run_session(now_fn=lambda: flatten_at if current_time >= t_open else current_time, sleep_fn=fake_sleep)
    assert len(sleep_calls) > 0
    assert all(s <= 60.0 for s in sleep_calls)


def test_session_trading_cycles_completed(monkeypatch):
    bot = LiveMarketBot()
    t_open = datetime(2026, 10, 21, 9, 30, tzinfo=timezone.utc)
    t_close = datetime(2026, 10, 21, 10, 30, tzinfo=timezone.utc)

    clock = FakeClock(is_open=True, next_open=t_open, next_close=t_close)
    client = FakeTradingClient(clock, positions=[])
    bot.trading_client = client
    bot.portfolio_manager = LivePortfolioManager(client, bot.logger)

    current_time = t_open
    def fake_sleep(secs):
        nonlocal current_time
        current_time += timedelta(seconds=secs)

    cycles_run = 0
    def fake_run_once(now):
        nonlocal cycles_run
        cycles_run += 1
        return {"orders_sent": 1}

    monkeypatch.setattr(bot, "run_once", fake_run_once)

    res = bot.run_session(now_fn=lambda: current_time, sleep_fn=fake_sleep)
    assert res["status"] == "completed"
    assert client.cancel_orders_calls == 0
    assert client.close_all_positions_calls == 0
    # Startup plus 30 minute boundaries at :20, with supervision until flatten.
    assert cycles_run == 31
    assert current_time == t_close - timedelta(minutes=5)


def test_early_close_flatten(monkeypatch):
    bot = LiveMarketBot()
    t_open = datetime(2026, 11, 27, 14, 30, tzinfo=timezone.utc)
    t_close = datetime(2026, 11, 27, 18, 0, tzinfo=timezone.utc)
    flatten_at = t_close - timedelta(minutes=5)

    clock = FakeClock(is_open=True, next_open=t_open, next_close=t_close)
    client = FakeTradingClient(clock, positions=[])
    bot.trading_client = client
    bot.portfolio_manager = LivePortfolioManager(client, bot.logger)

    current_time = flatten_at
    res = bot.run_session(now_fn=lambda: current_time, sleep_fn=lambda s: None)
    assert res["status"] == "completed"
    assert client.cancel_orders_calls == 0
    assert client.close_all_positions_calls == 0


def test_flatten_incomplete_and_exit_mapping(monkeypatch):
    bot = LiveMarketBot()
    t_close = datetime(2026, 10, 21, 16, 0, tzinfo=timezone.utc)
    flatten_at = t_close - timedelta(minutes=5)

    clock = FakeClock(is_open=True, next_open=t_close - timedelta(hours=6.5), next_close=t_close)
    client = FakeTradingClient(clock, positions=[{"symbol": "AAPL"}])
    bot.trading_client = client
    bot.portfolio_manager = LivePortfolioManager(client, bot.logger)

    res = bot.run_session(now_fn=lambda: flatten_at, sleep_fn=lambda s: None)
    assert res["status"] == "flatten_incomplete"
    assert "AAPL" in res["remaining"]

    monkeypatch.setattr(LiveMarketBot, "run_session", lambda self, *a, **kw: res)
    monkeypatch.setattr(SessionLock, "acquire", lambda self: True)
    monkeypatch.setattr(SessionLock, "release", lambda self: None)
    assert main() == 3


def test_kill_switch_tripped_mid_session(monkeypatch):
    bot = LiveMarketBot()
    t_open = datetime(2026, 10, 21, 9, 30, tzinfo=timezone.utc)
    t_close = datetime(2026, 10, 21, 16, 0, tzinfo=timezone.utc)

    clock = FakeClock(is_open=True, next_open=t_open, next_close=t_close)
    client = FakeTradingClient(clock, positions=[])
    bot.trading_client = client
    bot.portfolio_manager = LivePortfolioManager(client, bot.logger)

    for _ in range(bot.settings.max_consecutive_errors):
        bot.kill_switch.record_error()

    res = bot.run_session(now_fn=lambda: t_open, sleep_fn=lambda s: None)
    assert res["status"] == "halted"
    assert client.cancel_orders_calls == 0
    assert client.close_all_positions_calls == 0


def test_run_once_error_recovery(monkeypatch):
    bot = LiveMarketBot()
    t_open = datetime(2026, 10, 21, 9, 30, tzinfo=timezone.utc)
    t_close = datetime(2026, 10, 21, 11, 0, tzinfo=timezone.utc)
    flatten_at = t_close - timedelta(minutes=5)

    clock = FakeClock(is_open=True, next_open=t_open, next_close=t_close)
    client = FakeTradingClient(clock, positions=[])
    bot.trading_client = client
    bot.portfolio_manager = LivePortfolioManager(client, bot.logger)

    def fake_run_once(now):
        return {"error": True}

    monkeypatch.setattr(bot, "run_once", fake_run_once)

    current_time = t_open
    def fake_now():
        return current_time

    def fake_sleep(secs):
        nonlocal current_time
        current_time += timedelta(hours=3)

    res = bot.run_session(now_fn=fake_now, sleep_fn=fake_sleep)
    assert res["errors"] == 1


def test_flatten_skips_account_wide_close_when_broker_state_is_empty(monkeypatch):
    clock = FakeClock(is_open=True, next_open=datetime.now(), next_close=datetime.now())
    client = FakeTradingClient(clock, positions=[])
    client.cancel_orders_raises = True
    client.close_all_positions_raises = True
    manager = LivePortfolioManager(client, logging.getLogger("test"))

    remaining = manager.flatten_all(sleep_fn=lambda s: None)

    assert remaining == []
    assert client.cancel_orders_calls == 0
    assert client.close_all_positions_calls == 0
    assert client.call_order == []


def test_halt_is_immediate(monkeypatch):
    events = []
    class EventTradingClient(FakeTradingClient):
        def cancel_orders(self):
            events.append("cancel_orders")
            return super().cancel_orders()
        def close_all_positions(self, cancel_orders=None):
            if cancel_orders:
                events.append("cancel_orders")
            events.append("close_all_positions")
            return super().close_all_positions(cancel_orders)

    t_open = datetime(2026, 10, 21, 9, 30, tzinfo=timezone.utc)
    t_close = datetime(2026, 10, 21, 16, 0, tzinfo=timezone.utc)
    clock = FakeClock(is_open=True, next_open=t_open, next_close=t_close)
    client = EventTradingClient(clock, positions=[])
    
    bot = LiveMarketBot()
    bot.trading_client = client
    bot.portfolio_manager = LivePortfolioManager(client, bot.logger)

    def fake_run_once(now):
        events.append("run_once")
        bot.kill_switch.check_daily_loss(100000.0, 90000.0)
        return {"orders_sent": 0, "halted": True}

    monkeypatch.setattr(bot, "run_once", fake_run_once)

    def fake_sleep(secs):
        events.append(f"sleep:{secs}")

    current_time = t_open
    res = bot.run_session(now_fn=lambda: current_time, sleep_fn=fake_sleep)
    assert res["status"] == "halted"
    idx = events.index("run_once")
    assert idx == len(events) - 1
    assert not any(e.startswith("sleep:") for e in events[idx:])
    assert client.cancel_orders_calls == 0
    assert client.close_all_positions_calls == 0


def test_cutoff_and_flatten_timing(monkeypatch):
    t_open = datetime(2026, 10, 21, 14, 50, tzinfo=timezone.utc)
    t_close = datetime(2026, 10, 21, 16, 0, tzinfo=timezone.utc)
    cutoff = t_close - timedelta(minutes=30)

    clock = FakeClock(is_open=True, next_open=t_open, next_close=t_close)
    cancel_time = None
    class TimingClient(FakeTradingClient):
        def close_all_positions(self, cancel_orders=None):
            nonlocal cancel_time
            if cancel_orders:
                cancel_time = current_time
            return super().close_all_positions(cancel_orders)

    current_time = t_open
    client = TimingClient(clock, positions=[])
    
    bot = LiveMarketBot()
    bot.trading_client = client
    bot.portfolio_manager = LivePortfolioManager(client, bot.logger)

    recorded_times = []
    def fake_run_once(now):
        recorded_times.append(now)
        return {"orders_sent": 1}

    monkeypatch.setattr(bot, "run_once", fake_run_once)

    def fake_now():
        return current_time

    def fake_sleep(secs):
        nonlocal current_time
        current_time += timedelta(seconds=secs)

    res = bot.run_session(now_fn=fake_now, sleep_fn=fake_sleep)
    assert len(recorded_times) >= 8
    for rt in recorded_times:
        assert rt < cutoff
        assert not (datetime(2026, 10, 21, 15, 30, tzinfo=timezone.utc) <= rt < datetime(2026, 10, 21, 16, 0, tzinfo=timezone.utc))
    assert client.cancel_orders_calls == 0
    assert client.close_all_positions_calls == 0
    assert cancel_time is None


def test_keyboard_interrupt_inside_first_run_once(monkeypatch):
    bot = LiveMarketBot()
    t_open = datetime(2026, 10, 21, 9, 30, tzinfo=timezone.utc)
    t_close = datetime(2026, 10, 21, 16, 0, tzinfo=timezone.utc)
    clock = FakeClock(is_open=True, next_open=t_open, next_close=t_close)
    client = FakeTradingClient(clock, positions=[])
    bot.trading_client = client
    bot.portfolio_manager = LivePortfolioManager(client, bot.logger)

    def fake_run_once(now):
        raise KeyboardInterrupt()

    monkeypatch.setattr(bot, "run_once", fake_run_once)
    res = bot.run_session(now_fn=lambda: t_open, sleep_fn=lambda s: None)
    assert res["status"] == "interrupted"
    assert client.cancel_orders_calls == 0
    assert client.close_all_positions_calls == 0


def test_keyboard_interrupt_during_wait_for_open(monkeypatch):
    bot = LiveMarketBot()
    t_open = datetime(2026, 10, 21, 9, 30, tzinfo=timezone.utc)
    t_close = datetime(2026, 10, 21, 16, 0, tzinfo=timezone.utc)
    clock = FakeClock(is_open=False, next_open=t_open, next_close=t_close)
    client = FakeTradingClient(clock, positions=[])
    bot.trading_client = client
    bot.portfolio_manager = LivePortfolioManager(client, bot.logger)

    def fake_sleep(secs):
        raise KeyboardInterrupt()

    res = bot.run_session(now_fn=lambda: t_open - timedelta(minutes=10), sleep_fn=fake_sleep)
    assert res["status"] == "interrupted"
    assert client.cancel_orders_calls == 0
    assert client.close_all_positions_calls == 0


def test_session_error_handling_and_flatten(monkeypatch):
    bot = LiveMarketBot()
    t_open = datetime(2026, 10, 21, 9, 30, tzinfo=timezone.utc)
    t_close = datetime(2026, 10, 21, 16, 0, tzinfo=timezone.utc)
    clock = FakeClock(is_open=True, next_open=t_open, next_close=t_close)
    client = FakeTradingClient(clock, positions=[])
    bot.trading_client = client
    bot.portfolio_manager = LivePortfolioManager(client, bot.logger)

    monkeypatch.setattr(bot, "run_once", lambda now: {"orders_sent": 1})

    call_count = 0
    def fake_now():
        nonlocal call_count
        call_count += 1
        if call_count >= 3:
            raise RuntimeError("Unexpected session failure")
        return t_open

    res = bot.run_session(now_fn=fake_now, sleep_fn=lambda s: None)
    assert res["status"] == "error"
    assert client.cancel_orders_calls == 0
    assert client.close_all_positions_calls == 0


def test_flatten_all_raises_returns_flatten_incomplete(monkeypatch):
    bot = LiveMarketBot()
    t_close = datetime(2026, 10, 21, 16, 0, tzinfo=timezone.utc)
    flatten_at = t_close - timedelta(minutes=5)
    clock = FakeClock(is_open=True, next_open=t_close - timedelta(hours=6.5), next_close=t_close)
    client = FakeTradingClient(clock, positions=[])
    bot.trading_client = client
    bot.portfolio_manager = LivePortfolioManager(client, bot.logger)

    monkeypatch.setattr(bot.portfolio_manager, "flatten_all", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("flatten failed")))

    res = bot.run_session(now_fn=lambda: flatten_at, sleep_fn=lambda s: None)
    assert res["status"] == "flatten_incomplete"
    assert res["remaining"] == ["UNKNOWN"]


def test_main_exit_codes(monkeypatch, tmp_path):
    monkeypatch.setenv("MM_LOG_DIR", str(tmp_path))
    monkeypatch.setattr(SessionLock, "acquire", lambda self: True)
    monkeypatch.setattr(SessionLock, "release", lambda self: None)

    statuses_and_codes = [
        ("completed", 0),
        ("skipped_market_closed", 0),
        ("halted", 2),
        ("flatten_incomplete", 3),
        ("error", 3),
        ("interrupted", 130),
    ]

    for status, expected_code in statuses_and_codes:
        monkeypatch.setattr(LiveMarketBot, "run_session", lambda self, *a, **kw: {"status": status})
        assert main() == expected_code


def test_main_releases_lock_on_construction_failure(monkeypatch, tmp_path):
    monkeypatch.setenv("MM_LOG_DIR", str(tmp_path))
    monkeypatch.setattr("money_mintter.core.live_bot.LiveMarketBot", lambda **kwargs: (_ for _ in ()).throw(SystemExit(1)))
    with pytest.raises(SystemExit):
        main()
    lock_path = tmp_path / "mm_session.lock"
    retry = SessionLock(str(lock_path))
    assert retry.acquire()
    retry.release()


def test_ctrl_c_interrupted(monkeypatch):
    bot = LiveMarketBot()
    t_open = datetime(2026, 10, 21, 9, 30, tzinfo=timezone.utc)
    t_close = datetime(2026, 10, 21, 16, 0, tzinfo=timezone.utc)

    clock = FakeClock(is_open=True, next_open=t_open, next_close=t_close)
    client = FakeTradingClient(clock, positions=[])
    bot.trading_client = client
    bot.portfolio_manager = LivePortfolioManager(client, bot.logger)

    call_count = 0
    def fake_run_once(now):
        nonlocal call_count
        call_count += 1
        if call_count == 2:
            raise KeyboardInterrupt()
        return {"orders_sent": 1}

    monkeypatch.setattr(bot, "run_once", fake_run_once)
    res = bot.run_session(now_fn=lambda: t_open, sleep_fn=lambda s: None)
    assert res["status"] == "interrupted"
    assert client.cancel_orders_calls == 0
    assert client.close_all_positions_calls == 0

    monkeypatch.setattr(LiveMarketBot, "run_session", lambda self, *a, **kw: res)
    monkeypatch.setattr(SessionLock, "acquire", lambda self: True)
    monkeypatch.setattr(SessionLock, "release", lambda self: None)
    assert main() == 130


def test_interrupt_before_any_cycle(monkeypatch):
    bot = LiveMarketBot()
    t_open = datetime(2026, 10, 21, 9, 30, tzinfo=timezone.utc)
    t_close = datetime(2026, 10, 21, 16, 0, tzinfo=timezone.utc)

    clock = FakeClock(is_open=False, next_open=t_open, next_close=t_close)
    client = FakeTradingClient(clock, positions=[])
    bot.trading_client = client
    bot.portfolio_manager = LivePortfolioManager(client, bot.logger)

    def fake_sleep(secs):
        raise KeyboardInterrupt()

    res = bot.run_session(now_fn=lambda: t_open - timedelta(minutes=10), sleep_fn=fake_sleep)
    assert res["status"] == "interrupted"
    assert res["cycles"] == 0
    assert client.cancel_orders_calls == 0
    assert client.close_all_positions_calls == 0


def test_summary_equity_na_zero_cycles(monkeypatch, caplog):
    bot = LiveMarketBot()
    t_open = datetime(2026, 10, 21, 9, 30, tzinfo=timezone.utc)
    t_close = datetime(2026, 10, 21, 16, 0, tzinfo=timezone.utc)
    clock = FakeClock(is_open=False, next_open=t_open, next_close=t_close)
    client = FakeTradingClient(clock)
    bot.trading_client = client
    bot.portfolio_manager = LivePortfolioManager(client, bot.logger)

    def fake_sleep(secs):
        raise KeyboardInterrupt()

    with caplog.at_level(logging.INFO):
        bot.run_session(now_fn=lambda: t_open - timedelta(minutes=5), sleep_fn=fake_sleep)
    assert "equity=n/a" in caplog.text


def test_clock_rollover_cannot_extend_session():
    bot = LiveMarketBot()
    close = datetime(2026, 12, 28, 21, tzinfo=timezone.utc)
    now = [close - timedelta(minutes=31)]
    client = FakeTradingClient(FakeClock(True, now[0], close))
    bot.trading_client = client
    bot.portfolio_manager = LivePortfolioManager(client, bot.logger)
    calls = []
    def delayed_cycle(t):
        calls.append(t)
        now[0] = close + timedelta(minutes=1)
        client.clock = FakeClock(False, close + timedelta(hours=17), close + timedelta(days=1))
        if len(calls) > 1:
            bot.kill_switch.trip("unexpected cycle")
        return {}
    bot.run_once = delayed_cycle
    result = bot.run_session(now_fn=lambda: now[0], sleep_fn=lambda _: None)
    assert len(calls) == 1
    assert result["status"] == "completed"


def test_session_lock_survives_age_but_releases_on_process_exit(tmp_path):
    import subprocess
    import sys

    path = str(tmp_path / "test.lock")
    code = """
import sys
from money_mintter.core.session_lock import SessionLock
owner = SessionLock(sys.argv[1])
assert owner.acquire()
print("ready", flush=True)
sys.stdin.read()
"""
    with subprocess.Popen([sys.executable, "-c", code, path], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, text=True) as owner:
        try:
            assert owner.stdout.readline().strip() == "ready"
            other = SessionLock(path, stale_hours=0)
            assert not other.acquire()
        finally:
            owner.kill()
            owner.wait(timeout=10)
    assert other.acquire()
    other.release()


def test_session_counts_failure_that_trips_kill_switch(monkeypatch):
    bot = LiveMarketBot(defer_discovery=True)
    start = datetime(2026, 11, 23, 14, 30, tzinfo=timezone.utc)
    client = FakeTradingClient(FakeClock(True, start, start + timedelta(hours=6)))
    bot.trading_client = client
    bot.portfolio_manager = LivePortfolioManager(client, bot.logger)

    def fail(now):
        bot.kill_switch.record_error()
        return {"error": True, "halted": bot.kill_switch.tripped}

    monkeypatch.setattr(bot, "run_once", fail)
    result = bot.run_session(now_fn=lambda: start, sleep_fn=lambda _: None)
    assert result["status"] == "halted"
    assert result["errors"] == bot.settings.max_consecutive_errors
