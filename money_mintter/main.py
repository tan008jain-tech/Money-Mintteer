"""Paper-only launcher. With no arguments, use read-only Alpaca operations."""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import logging
import time
from math import isfinite
import os

from alpaca.data.historical import StockHistoricalDataClient
from alpaca.trading.enums import AccountStatus, QueryOrderStatus
from alpaca.trading.requests import GetOrdersRequest
from dotenv import load_dotenv

from money_mintter.config import Settings
from money_mintter.core import live_bot
from money_mintter.core.http_timeout import apply_default_timeout
from money_mintter.core.order_journal import OrderLifecycleJournal
from money_mintter.core.session_lock import SessionLock
from money_mintter.core.sip_quote_stream import SIPQuoteStream
from money_mintter.strategy.ict.acquisition import fetch_ict_market_data


def validate_paper(s: Settings) -> None:
    if s.trading_mode != "paper" or s.alpaca_base_url.rstrip("/") != "https://paper-api.alpaca.markets":
        raise ValueError("This launcher accepts only the Alpaca paper endpoint and MM_TRADING_MODE=paper.")
    if not s.alpaca_api_key.strip() or not s.alpaca_secret_key.strip():
        raise ValueError("Set APCA_API_KEY_ID and APCA_API_SECRET_KEY locally for the paper account.")
    if (s.alpaca_historical_feed != "sip" or s.alpaca_realtime_feed != "sip"
            or s.alpaca_allow_historical_feed_fallback):
        raise ValueError("Both feeds must be SIP with cross-feed fallback disabled.")


def reconcile_for_restart(broker) -> None:
    """Read broker state under the session lock. Only the local journal may change."""
    journal = OrderLifecycleJournal(os.path.join(os.getenv("MM_LOG_DIR", "logs"), "order_lifecycle.jsonl"))
    if not journal.read_events():
        raise ValueError("Missing or empty journal. Check MM_LOG_DIR before restarting.")
    manager = live_bot.LivePortfolioManager(broker, logging.getLogger("paper.reconcile"), order_journal=journal)
    if not manager.reconcile_order_journal():
        raise ValueError("Journal unresolved. Keep the original journal and do not restart.")
    filled = [key for key, state in journal.setup_states().items() if state == "filled"]
    if ((not manager.filled_sweeps and not filled) or not journal.settled()
            or broker.get_all_positions() != []
            or broker.get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN)) != []):
        raise ValueError("Cannot confirm flat account, terminal orders and saved trade history.")
    if filled:
        print(f"Restart check passed. Flat account and {len(filled)} saved morning entries. No orders sent.")
        return
    symbol, sweep = max(manager.filled_sweeps, key=lambda pair: pair[1])
    print(f"Restart check passed. Account flat. Latest saved sweep: {symbol} {sweep}. No orders sent.")


def check_connection(s: Settings, *, scan: bool = False, reconcile: bool = False, observe: bool = False) -> int:
    """Broker reads only. Journal writes require explicit reconciliation."""
    key, secret = s.alpaca_api_key, s.alpaca_secret_key
    broker = live_bot._create_trading_client(s, key, secret)
    data = StockHistoricalDataClient(key, secret)
    for client in (broker, data):
        apply_default_timeout(client, s.http_connect_timeout_seconds, s.http_read_timeout_seconds)

    print("Checking paper account, inventory and broker clock...")
    account = broker.get_account()
    if account.status != AccountStatus.ACTIVE or any((
        account.account_blocked, account.trading_blocked, account.trade_suspended_by_user
    )):
        raise ValueError("Paper account inactive, blocked or suspended.")
    equity, buying_power = float(account.equity), float(account.buying_power)
    if not all(isfinite(v) and v > 0 for v in (equity, buying_power)):
        raise ValueError("Check paper account equity and buying power.")
    print(f"Paper equity USD {equity:.2f}, buying power USD {buying_power:.2f}")
    positions = broker.get_all_positions()
    orders = broker.get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN))
    if positions != [] or orders != []:
        raise ValueError("Account not confirmed flat. Review positions and open orders in Alpaca.")
    if observe:
        from money_mintter.core.morning_report import observe as run_observation
        from money_mintter.core.risk import Capacity
        print("Reconstructing the latest US morning from SIP. First monthly discovery can take several minutes.")
        return run_observation(broker, data, s, Capacity(equity,buying_power,0,0,frozenset()),
                               os.getenv("MM_LOG_DIR","logs"),os.getenv("MM_CACHE_DIR","data/cache"))
    started = time.monotonic()
    clock = broker.get_clock()
    clock_received = time.monotonic()
    if not clock.is_open:
        print(f"Market closed. Next open {clock.next_open}. Repeat during market hours for SIP checks.")
        return 3

    print("Checking SIP bars for SPY on all five native timeframes...")
    now = clock.timestamp.astimezone(timezone.utc)
    if abs((datetime.now(timezone.utc) - now).total_seconds()) > 10:
        raise ValueError("Local and broker clocks differ by over ten seconds. Check time synchronization.")
    bars = fetch_ict_market_data(data, "SPY", now - timedelta(days=live_bot.HISTORY_DAYS), now,
                                 feed="sip", include_higher_timeframes=True)
    if not (bars.b1_success and bars.b5_success and bars.higher_timeframes_success
            and bars.daily_candles and bars.one_hour_candles and bars.four_hour_candles):
        raise ValueError("Incomplete SIP history. Check data permissions and connectivity.")
    for minutes, series in ((1, bars.b1_candles), (5, bars.b5_candles)):
        boundary = now.replace(minute=now.minute // minutes * minutes, second=0, microsecond=0)
        completed = [b for b in series if b.timestamp < boundary]
        if len(completed) < 15 or completed[-1].timestamp != boundary - timedelta(minutes=minutes):
            raise ValueError(f"Missing recent closed {minutes}m SPY bars. Retry after a full bar closes.")

    print("Checking the production SIP quote stream...")
    stream = SIPQuoteStream(key, secret, logging.getLogger(__name__),
                            max_future_skew_seconds=s.quote_max_future_skew_seconds)
    try:
        stream.observe_clock(clock.timestamp, started, clock_received)
        quote = stream.get_latest_quote("SPY", max_age_seconds=s.quote_max_age_seconds,
                                        max_future_skew_seconds=s.quote_max_future_skew_seconds,
                                        wait_seconds=s.quote_stream_wait_seconds)
        if quote is None:
            raise ValueError("No fresh SPY quote. Check SIP access and other active streams.")
    finally:
        stream.stop()
    print("Paper account and SIP checks passed. No orders sent. Order handling is still unverified.")
    if reconcile:
        reconcile_for_restart(broker)
    if scan:
        print("Running one read-only production scan. First discovery can take several minutes.")
        logger = logging.getLogger("paper.scan")
        pool = live_bot.discover_universe(broker, logger, key)
        if not pool:
            raise ValueError("No validated daily pool. Check discovery, SIP permissions and data quality.")
        scanner = live_bot.MarketScanner(pool, data, logger)
        scanner.paper = True
        scanner.candidate_limit = min(8, s.max_deep_candidates)
        scanner.set_paper_budget(s, equity, buying_power)
        clock = broker.get_clock()
        if not clock.is_open:
            raise ValueError("Market closed during discovery. Repeat during regular hours.")
        now = clock.timestamp.astimezone(timezone.utc)
        instructions, _ = scanner.scan_universe(now, set())
        print(f"Daily pool {len(pool)}, shortlisted {scanner.last_l4_selected}, "
              f"ICT evaluations {scanner.ict_evaluation_successes}, signals {len(instructions)}.")
        if scanner.benchmark_unavailable or scanner.last_scan_errors or scanner.ict_errors:
            raise ValueError("Scan incomplete. Check SPY and symbol acquisition errors.")
        if not scanner.ict_evaluation_successes:
            print("No completed ICT evaluations. Retry after warm-up or when candidates qualify.")
            return 3
        print("Read-only scan complete. No signal is required. No orders were sent.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Check paper connectivity without trading (default)")
    mode.add_argument("--scan", action="store_true", help="Also run one real scan without sending orders")
    mode.add_argument("--observe", action="store_true",
                      help="Write a read-only morning study from completed SIP minutes")
    mode.add_argument("--reconcile", action="store_true",
                      help="Check paper and SIP, reconcile the existing local journal without trading")
    mode.add_argument("--session", action="store_true", help="Run one Alpaca paper session with order execution")
    args = parser.parse_args()
    load_dotenv()
    try:
        settings = Settings()
        validate_paper(settings)
    except ValueError as exc:
        print(f"Configuration error: {exc}")
        return 2
    if args.session:
        return live_bot.main(settings=settings)
    lock = SessionLock(os.path.join(os.getenv("MM_LOG_DIR", "logs"), "mm_session.lock"))
    if not lock.acquire():
        print("Cannot lock the log directory. Check permissions and existing sessions.")
        return 4
    try:
        if args.observe:
            return check_connection(settings, observe=True)
        return check_connection(settings, scan=args.scan, reconcile=args.reconcile)
    except ValueError as exc:
        print(f"Check incomplete: {exc}")
        return 1
    except Exception as exc:
        print(f"Alpaca check failed ({type(exc).__name__}). Check network, paper keys and SIP access.")
        return 1
    finally:
        lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
