from __future__ import annotations

import logging
from collections import OrderedDict
from dataclasses import replace
import os
import sys
import time
from datetime import datetime, timedelta, timezone, time as dt_time
from math import isfinite
from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_UP
from typing import Any
from zoneinfo import ZoneInfo
import socket
import requests
from uuid import uuid4

from dotenv import load_dotenv

from alpaca.trading.client import TradingClient
from alpaca.trading.requests import LimitOrderRequest, MarketOrderRequest, TakeProfitRequest, StopLossRequest, GetOrdersRequest, GetAssetsRequest, GetOrderByIdRequest
from alpaca.trading.enums import OrderSide, OrderType, TimeInForce, QueryOrderStatus, OrderClass, AssetClass, AssetStatus, AccountStatus
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import StockBarsRequest, StockLatestQuoteRequest
from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
from alpaca.data.enums import DataFeed
from alpaca.common.exceptions import APIError

from money_mintter.config import Settings
from money_mintter.core.logging_storage import create_logging_file_handlers
from money_mintter.core.sip_quote_stream import SIPQuoteStream
from money_mintter.core.order_journal import (
    FillReportingLag, OrderLifecycleJournal, snapshot_order, MONEY_MINTTER_CLIENT_ORDER_PREFIX,
    EXIT_ROLES, PROTECTION_RESOLUTIONS,
)
from money_mintter.core.eligibility import StructuralEligibilityEngine
from money_mintter.core.suitability import DailyPool, DailySuitabilityEngine
from money_mintter.core.killswitch import KillSwitch
from money_mintter.core.risk import RiskEngine, Capacity, allocate, route_cost
from money_mintter.strategy.morning import TradePlan, VERSION, on_grid
from money_mintter.strategy.structure import tick
from money_mintter.core.session_lock import SessionLock
from money_mintter.core.http_timeout import apply_default_timeout
from money_mintter.core.selector import select_layer4_candidates, Layer4CandidateScore
from money_mintter.core import opportunity
from money_mintter.core.profit_review import ProfitReview
from money_mintter.core.sectors import sector_benchmarks_for_symbols
from money_mintter.domain import Side
from money_mintter.strategy import Candle, LiquiditySweepReversalStrategy, MultiTimeframeSeries, StrategyConfig, Timeframe
from money_mintter.strategy.ict.acquisition import fetch_ict_market_data, refresh_ict_market_data
from money_mintter.strategy.ict.integration import (
    generate_production_ict_signals, clears_reward_floor, InsufficientBarHistory,
    ICTDeduplicationTracker,
    ICTExecutionInstruction,
    MAX_ICT_SIGNAL_AGE_SECONDS,
)
from money_mintter.strategy.timeframes import _resample


def _value_for_journal(item: Any, name: str, default: Any = None) -> Any:
    if isinstance(item, dict):
        return item.get(name, default)
    return getattr(item, name, default)


def _plain_for_journal(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if hasattr(value, "value"):
        return value.value
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _broker_order_field(order: Any, name: str) -> Any:
    if isinstance(order, dict):
        return order.get(name)
    return getattr(order, name, None)


def _broker_order_text(order: Any, name: str) -> str:
    value = _broker_order_field(order, name)
    value = getattr(value, "value", value)
    return str(value).strip().lower() if value is not None else ""


def _broker_order_price_matches(order: Any, name: str, expected: Any) -> bool:
    actual = _broker_order_field(order, name)
    if actual is None or expected is None:
        return False
    try:
        return Decimal(str(actual)) == Decimal(str(expected))
    except (InvalidOperation, TypeError, ValueError):
        return False


def _verify_oco_protection_order(
    order: Any,
    *,
    symbol: str,
    side: Any,
    quantity: float,
    take_profit_price: float,
    stop_loss_price: float,
    closed: bool = False,
) -> tuple[bool, str]:
    return _check_oco_group(
        order, symbol=symbol, side=side, quantity=quantity,
        take_profit_price=take_profit_price, stop_loss_price=stop_loss_price,
        closed=closed, canceled_for_cleanup=False,
    )


def _check_oco_group(
    order: Any, *, symbol: str, side: Any, quantity: float, take_profit_price: float,
    stop_loss_price: float, closed: bool, canceled_for_cleanup: bool,
) -> tuple[bool, str]:
    """Verify Alpaca's OCO take-profit parent and its linked stop-loss child.

    Alpaca represents the OCO take-profit as the top-level order. Its nested
    legs contain the linked stop-loss order, not two child orders. Alpaca's
    group_id/group_role fields provide the authoritative parent/child linkage.
    """
    if order is None:
        return False, "broker returned no OCO order"

    expected_symbol = str(symbol).strip().upper()
    expected_side = str(getattr(side, "value", side)).strip().lower()
    parent_id = str(_broker_order_field(order, "id") or "").strip()
    if not parent_id:
        return False, "OCO parent is missing its broker order id"
    if _broker_order_text(order, "order_class") != "oco":
        return False, "OCO parent order_class is not oco"
    if _broker_order_text(order, "group_role") != "take_profit":
        return False, "OCO parent group_role is not take_profit"
    parent_group_id = str(_broker_order_field(order, "group_id") or "").strip()
    if not parent_group_id:
        return False, "OCO parent is missing group_id"
    if _broker_order_text(order, "symbol").upper() != expected_symbol:
        return False, "OCO take-profit symbol does not match the filled position"
    if _broker_order_text(order, "side") != expected_side:
        return False, "OCO take-profit side does not close the filled position"
    if _broker_order_text(order, "type") != "limit":
        return False, "OCO take-profit order type is not limit"
    parent_status = _broker_order_text(order, "status")
    try:
        size = Decimal(str(_broker_order_field(order, "qty")))
        sold = Decimal(str(_broker_order_field(order, "filled_qty") or 0))
        expected = Decimal(str(quantity))
        if (not all(n.is_finite() for n in (size, sold, expected))
                or expected <= 0 or sold < 0 or size <= 0 or sold > size):
            return False, "invalid OCO quantities"
    except (ValueError, InvalidOperation):
        return False, "malformed OCO quantity"
    if closed:
        if size != expected:
            return False, "closed OCO quantity mismatch"
    elif size - sold != expected:
        return False, "OCO take-profit quantity does not match remaining inventory"
    if not _broker_order_price_matches(order, "limit_price", take_profit_price):
        return False, "OCO take-profit price does not match the requested target"
    if _broker_order_text(order, "time_in_force") != "day":
        return False, "OCO take-profit time-in-force is not day"

    if not closed and parent_status != ("partially_filled" if sold else "new"):
        return False, f"OCO take-profit is not confirmed active ({parent_status})"

    legs = _broker_order_field(order, "legs")
    if not isinstance(legs, (list, tuple)) or len(legs) != 1:
        leg_count = len(legs) if isinstance(legs, (list, tuple)) else 0
        return False, (
            "OCO response must contain exactly one linked stop-loss child "
            f"under the take-profit parent; found {leg_count}"
        )

    stop_leg = legs[0]
    stop_leg_id = str(_broker_order_field(stop_leg, "id") or "").strip()
    if not stop_leg_id or stop_leg_id == parent_id:
        return False, "OCO stop-loss child is missing a distinct broker order id"
    if _broker_order_text(stop_leg, "group_role") != "stop_loss":
        return False, "OCO child group_role is not stop_loss"
    if _broker_order_text(stop_leg, "order_class") not in {"", "oco"}:
        return False, "OCO child has conflicting order class"
    if str(_broker_order_field(stop_leg, "parent_order_id") or parent_id) != parent_id:
        return False, "OCO child has conflicting parent id"
    if str(_broker_order_field(stop_leg, "group_id") or "").strip() != parent_group_id:
        return False, "OCO parent and stop-loss child group_id values do not match"
    if _broker_order_text(stop_leg, "symbol").upper() != expected_symbol:
        return False, "OCO stop-loss symbol does not match the filled position"
    if _broker_order_text(stop_leg, "side") != expected_side:
        return False, "OCO stop-loss side does not close the filled position"
    if _broker_order_text(stop_leg, "type") != "stop":
        return False, "OCO stop-loss child order type is not stop"
    if not _broker_order_price_matches(stop_leg, "qty", expected - sold if closed and sold < expected else expected):
        return False, "OCO stop-loss quantity does not match the filled quantity"
    if not _broker_order_price_matches(stop_leg, "stop_price", stop_loss_price):
        return False, "OCO stop-loss price does not match the requested stop"
    if _broker_order_text(stop_leg, "time_in_force") != "day":
        return False, "OCO stop-loss time-in-force is not day"
    child_status = _broker_order_text(stop_leg, "status")
    if canceled_for_cleanup:
        # This only establishes cancellation. It never proves a position closed.
        if (closed and parent_status == child_status == "canceled"
                and all(_broker_order_price_matches(leg, "filled_qty", 0)
                        for leg in (order, stop_leg))):
            return True, ""
        return False, "OCO legs are not both canceled and unfilled"
    if closed:
        # Only use this path to recover a completed exit on a broker-flat symbol.
        if parent_status == "filled" and sold == expected and child_status in {"canceled", "expired"}:
            if Decimal(str(_broker_order_field(stop_leg, "filled_qty") or 0)) == 0:
                return True, ""
        if (child_status == "filled" and parent_status in {"canceled", "expired"}
                and sold < expected and _broker_order_price_matches(stop_leg, "filled_qty", expected - sold)):
            return True, ""
        return False, "exit group has not settled"
    # A linked Alpaca stop normally waits in HELD until elected. Require
    # explicit zero execution and OCO membership for that waiting state.
    if child_status == "held":
        if (_broker_order_text(stop_leg, "order_class") == "oco"
                and _broker_order_price_matches(stop_leg, "filled_qty", 0)
                and _broker_order_field(order, "filled_qty") is not None):
            return True, ""
        return False, "incomplete held OCO stop evidence"
    if child_status != "new" or (
        _broker_order_field(stop_leg, "filled_qty") is not None
        and not _broker_order_price_matches(stop_leg, "filled_qty", 0)
    ):
        return False, f"OCO stop-loss child is not confirmed active ({child_status})"

    return True, ""



class ConnectivityError(RuntimeError):
    pass


def is_connectivity_error(exc: Any, depth: int = 0) -> bool:
    if depth > 8 or exc is None:
        return False
    if isinstance(exc, ConnectivityError):
        return True
    if isinstance(exc, (requests.ConnectionError, requests.Timeout, socket.gaierror, TimeoutError, ConnectionError)):
        return True
    try:
        from urllib3.exceptions import NameResolutionError, MaxRetryError
        if isinstance(exc, (NameResolutionError, MaxRetryError)):
            return True
    except ImportError:
        pass
    try:
        from alpaca.common.exceptions import APIError
        if isinstance(exc, APIError) and hasattr(exc, "status_code") and exc.status_code in (429, 502, 503, 504):
            return True
    except ImportError:
        pass

    if getattr(exc, "__cause__", None) is not None:
        if is_connectivity_error(exc.__cause__, depth + 1):
            return True
    if getattr(exc, "__context__", None) is not None:
        if is_connectivity_error(exc.__context__, depth + 1):
            return True
    return False


def is_broker_rejection(exc: Any, depth: int = 0) -> bool:
    if depth > 8 or exc is None:
        return False
    try:
        from alpaca.common.exceptions import APIError
        if isinstance(exc, APIError) and hasattr(exc, "status_code"):
            if exc.status_code in (400, 422) or (400 <= exc.status_code < 500 and exc.status_code not in (408, 429)):
                return True
    except ImportError:
        pass

    exc_str = str(exc).lower()
    if "rejected by broker" in exc_str or "order rejected" in exc_str:
        return True

    if getattr(exc, "__cause__", None) is not None:
        if is_broker_rejection(exc.__cause__, depth + 1):
            return True
    if getattr(exc, "__context__", None) is not None:
        if is_broker_rejection(exc.__context__, depth + 1):
            return True
    return False


def _create_trading_client(settings: Settings, api_key: str, secret_key: str) -> TradingClient:
    """Create the Alpaca trading client for the explicitly selected account mode."""
    return TradingClient(
        api_key=api_key,
        secret_key=secret_key,
        paper=settings.trading_mode == "paper",
        url_override=settings.alpaca_base_url,
    )


BAR_CLOSE_DELAY_SECONDS = 20
HISTORY_DAYS = 30


def normalize_symbol(sym: str) -> str:
    return sym.upper().replace("/", "").replace("-", "")


def next_bar_boundary(now_utc: datetime, minutes: int = 5, delay_seconds: int = BAR_CLOSE_DELAY_SECONDS) -> datetime:
    base = now_utc.replace(minute=0, second=0, microsecond=0)
    total_seconds = (now_utc - base).total_seconds()
    interval_sec = minutes * 60
    k = int(total_seconds // interval_sec)
    candidate = base + timedelta(seconds=(k * interval_sec) + delay_seconds)
    if candidate <= now_utc:
        k += 1
        candidate = base + timedelta(seconds=(k * interval_sec) + delay_seconds)
    return candidate


def discover_universe(trading_client: TradingClient, logger: logging.Logger, api_key: str = "") -> list[str]:
    """Discover Layer 1 assets, enforce its health contract, then evaluate Layer 2.

    Returns only a validated Layer 2 pool. Raw Layer 1 symbols are never returned,
    including during API outages or cache recovery.
    """
    engine = StructuralEligibilityEngine()
    settings = Settings()
    start_time = datetime.now(timezone.utc)
    search_params = GetAssetsRequest(status=AssetStatus.ACTIVE, asset_class=AssetClass.US_EQUITY)
    data_source = "Alpaca Live API"
    raw_asset_count = 0
    cached_used = False
    cache_age_hours = 0.0
    min_health = settings.min_universe_health

    def load_healthy_l1_cache(reason: str):
        cached_symbols, cached_metadata, cached_fetched = engine.load_validated_cache(
            now_utc=start_time,
            max_age_hours=settings.max_universe_cache_age_hours,
            min_symbols=min_health,
        )
        if cached_symbols and cached_fetched:
            age = (start_time - cached_fetched).total_seconds() / 3600.0
            logger.warning(
                f"[Discovery] Using validated Layer 1 cache because {reason}; "
                f"symbols={len(cached_symbols)}, age={age:.2f}h."
            )
            return cached_symbols, cached_metadata, cached_fetched
        logger.error(f"[Discovery] No compatible Layer 1 cache available after {reason}; new entries disabled.")
        return [], {}, None

    assets = None
    try:
        if hasattr(trading_client, "get_all_assets"):
            try:
                assets = trading_client.get_all_assets(search_params)
            except Exception as sdk_exc:
                err_str = str(sdk_exc)
                if (
                    "validation errors" in err_str
                    or "ValidationError" in type(sdk_exc).__name__
                    or "exchange" in err_str
                ) and hasattr(trading_client, "get"):
                    assets = trading_client.get("/assets", search_params.to_request_fields())
                    data_source = "Alpaca REST Fallback"
                else:
                    raise
        elif hasattr(trading_client, "get"):
            assets = trading_client.get("/assets", search_params.to_request_fields())
            data_source = "Alpaca REST Get"
        else:
            raise RuntimeError("trading_client does not support asset retrieval")
    except Exception as exc:
        logger.error(f"[Discovery] Failed to fetch assets from Alpaca API: {exc}")
        cached_symbols, cached_metadata, cached_fetched = load_healthy_l1_cache("Alpaca API failure")
        if not cached_symbols:
            raise ConnectivityError(f"Asset discovery failed and no healthy Layer 1 cache exists: {exc}") from exc
        eligible_symbols, metadata_map = cached_symbols, cached_metadata
        cached_used = True
        raw_asset_count = len(cached_symbols)
        cache_age_hours = (start_time - cached_fetched).total_seconds() / 3600.0

    if assets is None and not cached_used:
        cached_symbols, cached_metadata, cached_fetched = load_healthy_l1_cache("empty API response")
        if not cached_symbols:
            raise RuntimeError("Alpaca asset discovery returned None and no healthy Layer 1 cache exists")
        eligible_symbols, metadata_map = cached_symbols, cached_metadata
        cached_used = True
        raw_asset_count = len(cached_symbols)
        cache_age_hours = (start_time - cached_fetched).total_seconds() / 3600.0

    if not cached_used:
        raw_asset_count = len(assets) if assets is not None else 0
        eligible_symbols, metadata_map, exclusion_counts = engine.filter_universe(assets or [], logger)
    else:
        exclusion_counts = {}

    if len(eligible_symbols) < min_health:
        logger.warning(
            f"[Discovery] Live Layer 1 universe unhealthy: eligible={len(eligible_symbols)}, "
            f"required={min_health}. Checking recent validated cache."
        )
        cached_symbols, cached_metadata, cached_fetched = load_healthy_l1_cache(
            f"live Layer 1 health floor failure ({len(eligible_symbols)}<{min_health})"
        )
        if cached_symbols:
            eligible_symbols, metadata_map = cached_symbols, cached_metadata
            cached_used = True
            raw_asset_count = len(cached_symbols)
            cache_age_hours = (start_time - cached_fetched).total_seconds() / 3600.0
        else:
            logger.critical(
                "[Universe Layer 1] No healthy live or cached universe. "
                "Position-management-only mode active; Layer 2 and new entries disabled."
            )
            return []

    logger.info(
        f"[Discovery Observability] L1 Source={data_source} raw={raw_asset_count} "
        f"eligible={len(eligible_symbols)} cached={cached_used} cache_age_hours={cache_age_hours:.2f} "
        f"health_floor={min_health} cache_max_age_hours={settings.max_universe_cache_age_hours:.1f} "
        f"exclusions={exclusion_counts}"
    )
    if not cached_used:
        engine.save_persisted_cache(eligible_symbols, metadata_map, start_time)

    suitability_engine = DailySuitabilityEngine(
        logger=logger, settings=settings, historical_feed=settings.alpaca_historical_feed
    )
    requested_feed = settings.alpaca_historical_feed.upper()
    try:
        suitability_result = suitability_engine.evaluate_universe(eligible_symbols, start_time)
        daily_pool = DailyPool(suitability_result, eligible_symbols) if suitability_result.pool else []
        quarantined_count = len(suitability_result.quarantined)
        excluded_count = max(0, len(eligible_symbols) - len(daily_pool) - quarantined_count)
        actual_feed = suitability_result.actual_feed
        requested_feed = suitability_result.requested_feed
        stale_flag = suitability_result.stale
        new_entries_disabled = not bool(daily_pool)
    except Exception as exc:
        logger.error(f"[Universe Layer 2] Evaluation failed: {exc}. Checking compatible Layer 2 stale fallback.")
        cached_pool_res = suitability_engine.load_stale_fallback_pool(eligible_symbols=eligible_symbols)
        if cached_pool_res and cached_pool_res.pool:
            daily_pool = DailyPool(cached_pool_res, eligible_symbols)
            quarantined_count = len(cached_pool_res.quarantined)
            excluded_count = 0
            actual_feed = cached_pool_res.actual_feed
            requested_feed = cached_pool_res.requested_feed
            stale_flag = True
            new_entries_disabled = False
            logger.warning(
                f"[Universe Layer 2] Using compatible stale Layer 2 pool: "
                f"pool={len(daily_pool)}, actual_feed={actual_feed}."
            )
        else:
            daily_pool = []
            quarantined_count = 0
            excluded_count = len(eligible_symbols)
            actual_feed = requested_feed
            stale_flag = True
            new_entries_disabled = True
            logger.critical(
                "[Universe Layer 2] No valid compatible Layer 2 pool exists. "
                "Position-management-only mode active; new entries disabled."
            )

    logger.info(
        f"[Universe Layer 1 & 2 Observability] L1 raw={raw_asset_count} eligible={len(eligible_symbols)} "
        f"L2 evaluated={len(eligible_symbols)} pool={len(daily_pool)} max_pool={settings.max_daily_pool_size} "
        f"quarantined={quarantined_count} excluded={excluded_count} "
        f"historical_feed_requested={requested_feed} historical_feed_actual={actual_feed} "
        f"stale={stale_flag} new_entries_disabled={new_entries_disabled}"
    )
    return daily_pool



def count_b15_gaps(b15: tuple[dict[str, Any], ...]) -> int:
    gaps = 0
    for i in range(1, len(b15)):
        prev = b15[i-1]
        curr = b15[i]
        if prev.get("date") == curr.get("date"):
            diff_ns = curr["time_ns"] - prev["time_ns"]
            if diff_ns > 15 * 60 * 1_000_000_000:
                gaps += 1
    return gaps


class MarketScanner:
    """Object-oriented Market Screener modeled after Freqtrade DataProvider / Lumibot Scanners.
    Responsible for global universe ingestion, session filtering, and candidate scoring.
    """
    def __init__(self, global_universe: list[str], stock_client: StockHistoricalDataClient, logger: logging.Logger, data_feed: DataFeed = DataFeed.SIP) -> None:
        self.global_universe = global_universe
        self.stock_client = stock_client
        self.logger = logger
        self.data_feed = data_feed
        self._ict_cache = OrderedDict()
        self.paper = False
        self.previous_shortlist = (None, set())
        self.paper_settings = None
        self.ranking_budget = 0.0
        self.reaction_watch: dict[str, tuple[datetime, float]] = {}
        self.candidate_limit = 8
        self.affordable_price = float("inf")
        self.latest_snapshots: dict[str, MultiTimeframeSnapshot] = {}
        self._candle_cache: dict[str, list[Candle]] = {}
        self.benchmark_unavailable = False
        self.last_scan_attempts = 0
        self.last_scan_errors = 0
        self.last_scan_connectivity_errors = 0
        self.ict_attempts = 0
        self.ict_deferred = 0
        self.ict_acquisition_successes = 0
        self.ict_evaluation_successes = 0
        self.ict_errors = 0
        self.ict_connectivity_errors = 0
        self.ict_raw_candidates = 0
        self.ict_entry_mode_passes = 0
        self.ict_instructions = 0
        self.last_l2_eligible = 0
        self.last_l4_selected = 0

    def set_paper_budget(self, settings, equity, buying_power, exposure=0.0, occupied=0):
        self.paper_settings = settings
        self.affordable_price = min(buying_power, equity*min(settings.max_position_pct,
                                                             settings.max_single_position_pct))
        slots = settings.max_open_positions - occupied
        available = max(0.0, min(buying_power, equity-exposure))
        self.ranking_budget = min(self.affordable_price, available/slots) if slots > 0 else 0.0

    def _paper_shortlist(self, ranked, now, last_bar, bars_by_symbol=None):
        self.reaction_watch = {sym: watch for sym, watch in self.reaction_watch.items()
                               if now < watch[0]}
        previous_time, previous = self.previous_shortlist
        if previous_time != last_bar - timedelta(minutes=1):
            previous = set()
        ranked = opportunity.follow_up(ranked, previous, self.candidate_limit,
                                       self.reaction_watch, bars_by_symbol)
        selected = {r.symbol for r in ranked[:self.candidate_limit]}
        self.previous_shortlist = (last_bar, selected)
        if self.reaction_watch:
            self.logger.info("[ICT watch] active=%s revisiting=%s",
                             sorted(self.reaction_watch), sorted(selected.intersection(self.reaction_watch)))
        return ranked[:8]

    def _watch_reaction(self, inst):
        if inst.is_diagnostic or not inst.context or opportunity.paper_wait(inst) != opportunity.REACTION_WAIT:
            return
        score = opportunity.paper_score(inst)
        if score < getattr(self.paper_settings, "min_ict_signal_score", 4):
            return
        # Repeated observations cannot extend the original signal lifetime.
        deadline = inst.timestamp.astimezone(timezone.utc) + timedelta(seconds=MAX_ICT_SIGNAL_AGE_SECONDS)
        value = (deadline, -score)
        self.reaction_watch[inst.symbol] = min(value, self.reaction_watch.get(inst.symbol, value))
        self.logger.info("[ICT watch] %s awaiting reaction until %s", inst.symbol, deadline.isoformat())

    @staticmethod
    def is_session_open(symbol: str, now_utc: datetime) -> tuple[bool, str]:
        sym_upper = symbol.upper()
        if "/" in sym_upper or sym_upper.endswith("=F"):
            return False, "Unsupported symbol"

        try:
            ny_time = now_utc.astimezone(ZoneInfo("America/New_York"))
        except Exception:
            ny_time = now_utc

        if ny_time.weekday() >= 5:
            return False, "US Equities 🔴 (Weekend Closed)"

        market_open = dt_time(9, 30)
        market_close = dt_time(16, 0)

        if market_open <= ny_time.time() < market_close:
            return True, "US Equities 🟢 (Core Regular Hours 9:30-16:00 EST/EDT)"
        else:
            return False, "US Equities 🔴 (Market Closed)"

    @staticmethod
    def calculate_vwap(candles: tuple[Candle, ...]) -> float:
        if not candles:
            return 0.0
        cum_pv = sum(((c.high + c.low + c.close) / 3.0) * c.volume for c in candles)
        cum_v = sum(c.volume for c in candles)
        return cum_pv / cum_v if cum_v > 0 else candles[-1].close

    def _fresh_minutes(
        self, eligible_symbols: list[tuple[str, str]], now_utc: datetime,
        expected_last_1m_bar_start: datetime,
    ) -> dict[str, list[Candle]]:
        """Return sorted, closed and fresh 1m bars for a validated symbol batch."""
        closed_cutoff = now_utc - timedelta(minutes=1)
        all_bars_data = {}
        BATCH_SIZE = 50
        for i in range(0, len(eligible_symbols), BATCH_SIZE):
            batch = eligible_symbols[i:i + BATCH_SIZE]
            batch_symbols = [item[0] for item in batch]

            self.last_scan_attempts += len(batch_symbols)
            try:
                self.logger.info(f"Analyzing batch of {len(batch_symbols)} symbols...")

                # Determine incremental start per symbol in batch
                symbol_start_dts = []
                for sym, _ in batch:
                    cached = self._candle_cache.get(sym, [])
                    if cached:
                        last_ts = cached[-1].timestamp
                        if last_ts.tzinfo is None:
                            last_ts = last_ts.replace(tzinfo=timezone.utc)
                        symbol_start_dts.append(last_ts - timedelta(minutes=15))
                    else:
                        symbol_start_dts.append(now_utc - timedelta(days=HISTORY_DAYS))

                batch_start_dt = min(symbol_start_dts) if symbol_start_dts else (now_utc - timedelta(days=HISTORY_DAYS))
                if batch_start_dt.tzinfo is None:
                    batch_start_dt = batch_start_dt.replace(tzinfo=timezone.utc)

                page_token = None
                while True:
                    bar_request = StockBarsRequest(
                        symbol_or_symbols=batch_symbols[0] if len(batch_symbols) == 1 else batch_symbols,
                        timeframe=TimeFrame(1, TimeFrameUnit.Minute),
                        start=batch_start_dt,
                        end=now_utc,
                        feed=self.data_feed,
                        page_token=page_token,
                    )
                    bars_response = self.stock_client.get_stock_bars(bar_request)
                    resp_data = getattr(bars_response, 'data', {}) or {}
                    for sym_key, bars in resp_data.items():
                        if isinstance(sym_key, (list, tuple)):
                            for s in sym_key:
                                all_bars_data.setdefault(s, []).extend(bars)
                        else:
                            all_bars_data.setdefault(str(sym_key), []).extend(bars)

                    page_token = getattr(bars_response, 'next_page_token', None)
                    if not page_token:
                        break

            except Exception as batch_ex:
                if is_connectivity_error(batch_ex):
                    self.last_scan_errors += len(batch_symbols)
                    self.last_scan_connectivity_errors += len(batch_symbols)
                    self.logger.error(f"CRITICAL: Connectivity/Auth error for batch {batch_symbols}: {batch_ex}")
                    continue
                else:
                    self.logger.warning(f"Batch request failed for {batch_symbols} ({batch_ex}), falling back to symbol-level isolation...")
                    for sym, _ in batch:
                        try:
                            single_req = StockBarsRequest(
                                symbol_or_symbols=sym,
                                timeframe=TimeFrame(1, TimeFrameUnit.Minute),
                                start=batch_start_dt,
                                end=now_utc,
                                feed=self.data_feed,
                            )
                            single_resp = self.stock_client.get_stock_bars(single_req)
                            single_data = getattr(single_resp, 'data', {}) or {}
                            for sym_key, bars in single_data.items():
                                all_bars_data.setdefault(str(sym_key), []).extend(bars)
                        except Exception as single_ex:
                            self.last_scan_errors += 1
                            if is_connectivity_error(single_ex):
                                self.last_scan_connectivity_errors += 1
                            self.logger.error(f"Failed to fetch bars for symbol {sym}: {single_ex}")

        bars_dict: dict[str, list[Candle]] = {}
        for clean_symbol, _ in eligible_symbols:
            symbol_bars = all_bars_data.get(clean_symbol, [])
            cached = self._candle_cache.get(clean_symbol, [])
            if not symbol_bars:
                completed_cached = [
                    c for c in cached
                    if c.timestamp <= closed_cutoff
                ]
                self._candle_cache[clean_symbol] = completed_cached
                symbol_candles = completed_cached
            else:
                try:
                    new_candles = [
                        Candle(
                            timestamp=b.timestamp.replace(tzinfo=timezone.utc) if b.timestamp.tzinfo is None else b.timestamp,
                            open=float(b.open),
                            high=float(b.high),
                            low=float(b.low),
                            close=float(b.close),
                            volume=float(b.volume),
                            symbol=clean_symbol,
                        )
                        for b in symbol_bars
                    ]
                except (AttributeError, TypeError, ValueError) as bar_error:
                    self.last_scan_errors += 1
                    self.logger.error(
                        f"Excluding {clean_symbol}: malformed one-minute OHLCV response: {bar_error}"
                    )
                    continue
                completed_new_candles = [
                    c for c in new_candles
                    if c.timestamp <= closed_cutoff
                ]
                combined = {c.timestamp: c for c in cached}
                for c in completed_new_candles:
                    combined[c.timestamp] = c
                symbol_candles = sorted(combined.values(), key=lambda x: x.timestamp)
                cutoff = now_utc - timedelta(days=HISTORY_DAYS + 2)
                symbol_candles = [
                    c for c in symbol_candles
                    if cutoff <= c.timestamp <= closed_cutoff
                ]
                self._candle_cache[clean_symbol] = symbol_candles

            if symbol_candles:
                bars_dict[clean_symbol] = symbol_candles

        fresh = {}
        for symbol, candles in bars_dict.items():
            latest_ts = candles[-1].timestamp
            if latest_ts < expected_last_1m_bar_start:
                self.logger.warning(
                    f"stale bars (Layer 4) for {symbol}: latest_1m={latest_ts}, "
                    f"expected_1m>={expected_last_1m_bar_start}; excluding before selection"
                )
                continue
            fresh[symbol] = candles
        return fresh

    def scan_universe(self, now_utc: datetime, locked_symbols: set[str], strategy: Any = None, daily_pool: list[str] | None = None, dedup_tracker: ICTDeduplicationTracker | None = None, **kwargs: Any) -> tuple[Any, list[dict[str, Any]]]:
        self.benchmark_unavailable = False
        self.last_scan_attempts = 0
        self.last_scan_errors = 0
        self.last_scan_connectivity_errors = 0
        self.ict_attempts = 0
        self.ict_deferred = 0
        self.ict_acquisition_successes = 0
        self.ict_evaluation_successes = 0
        self.ict_errors = 0
        self.ict_connectivity_errors = 0
        self.ict_raw_candidates = 0
        self.ict_entry_mode_passes = 0
        self.ict_instructions = 0

        analyzed_candidates: list[tuple[str, float, Side | None, str, float, float, float]] = []
        ict_instructions: list[ICTExecutionInstruction] = []
        dashboard_stocks = []
        locked_normalized = {normalize_symbol(s) for s in locked_symbols}

        pool_input = daily_pool if daily_pool is not None else self.global_universe
        self.last_l2_eligible = len(pool_input)
        self.logger.info(f"Scanning Layer 2 daily asset pool ({len(pool_input)} assets) with core trading hours filtration...")

        eligible_symbols = []
        for symbol in pool_input:
            clean_symbol = symbol.upper().strip()
            if "/" in clean_symbol:
                self.logger.info(f"Skipping {clean_symbol}: Unsupported symbol")
                continue

            open_status, session_msg = MarketScanner.is_session_open(clean_symbol, now_utc)
            if not open_status:
                self.logger.info(f"Skipping {clean_symbol}: {session_msg}")
                continue

            if normalize_symbol(clean_symbol) in locked_normalized:
                self.logger.info(f"Retaining locked active trade slot for {clean_symbol} (Module 3.2 Slot Freezing)")
                continue
            eligible_symbols.append((clean_symbol, session_msg))

        if now_utc.tzinfo is None:
            now_utc = now_utc.replace(tzinfo=timezone.utc)

        minute = (now_utc.minute // 5) * 5
        expected_last_bar_start = now_utc.replace(minute=minute, second=0, microsecond=0) - timedelta(minutes=5)
        expected_last_1m_bar_start = now_utc.replace(second=0, microsecond=0) - timedelta(minutes=1)
        bars_dict = self._fresh_minutes(eligible_symbols, now_utc, expected_last_1m_bar_start)
        unaffordable = [symbol for symbol, bars in bars_dict.items()
                        if bars[-1].close > self.affordable_price]
        for symbol in unaffordable:
            del bars_dict[symbol]
        # Replace only known price exclusions. Never use the reserve to
        # conceal a feed outage, stale bars or an unverified daily screen.
        if unaffordable and isinstance(pool_input, DailyPool):
            replacements = []
            for symbol, daily_close in pool_input.reserve:
                if not 0 < daily_close <= self.affordable_price or normalize_symbol(symbol) in locked_normalized:
                    continue
                is_open, message = self.is_session_open(symbol, now_utc)
                if is_open:
                    replacements.append((symbol, message))
                if len(replacements) == len(unaffordable):
                    break
            fresh = self._fresh_minutes(replacements, now_utc, expected_last_1m_bar_start)
            added = [sym for sym, bars in fresh.items() if bars[-1].close <= self.affordable_price]
            bars_dict.update((sym, fresh[sym]) for sym in added)
            pool_input = [s for s in pool_input if s not in unaffordable] + added
            self.logger.info("[Layer 4] Unaffordable=%d replaced=%d", len(unaffordable), len(added))

        # Only request benchmark data when at least one candidate has enough
        # completed bars to produce an ATR-normalised movement measurement.
        # This also avoids an unnecessary API call after a complete stock-data
        # outage or when a scanner fixture has no usable bars.
        can_rank_candidate = any(len(candles) >= 15 for candles in bars_dict.values())
        sector_etfs = sector_benchmarks_for_symbols(pool_input) if can_rank_candidate else ()
        benchmark_symbols = ["SPY", "QQQ", *sector_etfs] if can_rank_candidate else []
        benchmark_bars_dict: dict[str, list[Candle]] = {
            symbol: [] for symbol in benchmark_symbols
        }
        if benchmark_symbols:
            benchmark_start = now_utc - timedelta(minutes=45)
            try:
                benchmark_request = StockBarsRequest(
                    symbol_or_symbols=benchmark_symbols,
                    timeframe=TimeFrame(1, TimeFrameUnit.Minute),
                    start=benchmark_start,
                    end=now_utc,
                    feed=self.data_feed,
                )
                benchmark_response = self.stock_client.get_stock_bars(benchmark_request)
                benchmark_data: dict[str, list[Any]] = {}
                raw_benchmark_data = getattr(benchmark_response, "data", {}) or {}
                for response_symbol, response_bars in raw_benchmark_data.items():
                    # Alpaca normally returns one mapping entry per requested symbol.
                    # Some provider adapters key a batch by the full symbol list.
                    response_symbols = (
                        response_symbol
                        if isinstance(response_symbol, (list, tuple))
                        else (response_symbol,)
                    )
                    for response_symbol_item in response_symbols:
                        benchmark_data[str(response_symbol_item).upper()] = list(response_bars or [])
                for benchmark_symbol in benchmark_symbols:
                    converted: dict[datetime, Candle] = {}
                    for bar in benchmark_data.get(benchmark_symbol, []):
                        try:
                            timestamp = bar.timestamp
                            timestamp = (
                                timestamp.replace(tzinfo=timezone.utc)
                                if timestamp.tzinfo is None
                                else timestamp.astimezone(timezone.utc)
                            )
                            candle = Candle(
                                symbol=benchmark_symbol,
                                timestamp=timestamp,
                                open=float(bar.open),
                                high=float(bar.high),
                                low=float(bar.low),
                                close=float(bar.close),
                                volume=float(bar.volume),
                            )
                        except (AttributeError, TypeError, ValueError) as bar_error:
                            self.logger.warning(
                                f"[Layer 4 Benchmark] Excluding malformed {benchmark_symbol} bar: {bar_error}"
                            )
                            continue
                        if candle.timestamp + timedelta(minutes=1) <= now_utc:
                            converted[candle.timestamp] = candle

                    candles = sorted(converted.values(), key=lambda candle: candle.timestamp)
                    if not candles or candles[-1].timestamp < expected_last_1m_bar_start:
                        self.logger.warning(
                            f"[Layer 4 Benchmark] {benchmark_symbol} missing fresh completed SIP 1m data; "
                            "benchmark contribution unavailable."
                        )
                        candles = []
                    benchmark_bars_dict[benchmark_symbol] = candles
            except Exception as benchmark_error:
                self.logger.error(
                    f"[Layer 4 Benchmark] SIP benchmark acquisition failed: {benchmark_error}; "
                    "new candidate selection will fail closed."
                )
                benchmark_bars_dict = {symbol: [] for symbol in benchmark_symbols}

        spy_bars = benchmark_bars_dict.get("SPY", []) if can_rank_candidate else None
        if spy_bars:
            # A fresh final bar alone cannot establish the 15-minute
            # relative-strength baseline. Ignore pre-open minutes.
            latest = expected_last_1m_bar_start.astimezone(ZoneInfo("America/New_York"))
            session_open = latest.replace(hour=9, minute=30)
            required = min(15, int((latest - session_open).total_seconds() // 60))
            available = {bar.timestamp for bar in spy_bars}
            if any(expected_last_1m_bar_start - timedelta(minutes=i) not in available
                   for i in range(required + 1)):
                spy_bars = []
        if can_rank_candidate and not spy_bars:
            self.benchmark_unavailable = True
            self.logger.warning(
                "[Layer 4 Selector] Fresh SPY benchmark unavailable; rejecting new candidate selection."
            )
        self.logger.info(
            f"[Layer 4 Benchmark] feed={getattr(self.data_feed, 'value', self.data_feed)} "
            f"SPY bars={len(spy_bars or [])} "
            f"sector_benchmarks={{{', '.join(f'{etf}:{len(benchmark_bars_dict.get(etf, []))}' for etf in sector_etfs)}}}"
        )

        # Keep the legacy three-argument call for cases where no stock candidate
        # can possibly be ranked; there is no benchmark-relative decision to make.
        if can_rank_candidate:
            layer4_selected = select_layer4_candidates(
                pool_input,
                bars_dict,
                max_candidates=self.candidate_limit if strategy is not None else 8,
                spy_bars=spy_bars or [],
                sector_bars_dict=benchmark_bars_dict,
                include_reserves=strategy is None,
            )
        else:
            layer4_selected = select_layer4_candidates(pool_input, bars_dict, max_candidates=self.candidate_limit)
        ranked = layer4_selected
        if strategy is None and can_rank_candidate:
            ranked = opportunity.opportunity_rank(
                ranked, bars_dict, locked_normalized, paper=self.paper,
                budget=self.ranking_budget, settings=self.paper_settings)
            ranked = (self._paper_shortlist(ranked, now_utc, expected_last_1m_bar_start, bars_dict)
                      if self.paper else ranked[:8])
        layer4_selected = ranked[:self.candidate_limit]
        self.last_l4_selected = len(layer4_selected)
        self.logger.info(
            f"[Layer 4 Selector] Selected {len(layer4_selected)} candidates "
            f"from pool of {len(pool_input)} symbols."
        )
        for rank, candidate in enumerate(layer4_selected, start=1):
            # The production selector returns the complete score record. Keep
            # diagnostics tolerant of narrow injected selector doubles used by
            # isolated scanner tests and integrations.
            if self.paper and strategy is None and isinstance(candidate, Layer4CandidateScore):
                series = bars_dict[candidate.symbol]
                self.logger.info("[ICT focus] %s same_time_volume=%s retest=%s range_cost_coverage=%s",
                                 candidate.symbol, opportunity.relative_volume(series),
                                 opportunity.developing_retest(series),
                                 opportunity.range_cost_coverage(series, self.ranking_budget, self.paper_settings))
            score = getattr(candidate, "score", None)
            activity = getattr(candidate, "s_act", None)
            spy_rs = getattr(candidate, "s_rs_spy", None)
            sector_rs = getattr(candidate, "s_rs_sector", None)
            sector_etf = getattr(candidate, "sector_etf", None)
            has_sector = getattr(candidate, "has_sector_benchmark", False)
            location = getattr(candidate, "s_location", None)
            movement = getattr(candidate, "s_move", None)
            self.logger.info(
                f"[Layer 4 Rank] rank={rank} symbol={candidate.symbol} "
                f"score={score:.3f}" if isinstance(score, (int, float)) else
                f"[Layer 4 Rank] rank={rank} symbol={candidate.symbol} score=unavailable"
            )
            self.logger.info(
                f"[Layer 4 Factors] symbol={candidate.symbol} "
                f"activity={activity if activity is not None else 'missing'} "
                f"spy_rs={spy_rs:.3f}" if isinstance(spy_rs, (int, float)) else
                f"[Layer 4 Factors] symbol={candidate.symbol} spy_rs=unavailable"
            )
            self.logger.info(
                f"[Layer 4 Factors] sector_rs={sector_rs:.3f} " if isinstance(sector_rs, (int, float)) else
                "[Layer 4 Factors] sector_rs=unavailable"
            )
            self.logger.info(
                f"[Layer 4 Factors] sector_etf={sector_etf or 'unmapped'} "
                f"sector_data={'yes' if has_sector else 'neutral'} "
                f"location={location if location is not None else 'missing'} "
                f"movement={movement if movement is not None else 'missing'}"
            )

        if strategy is not None:
            for item in layer4_selected:
                clean_symbol = item.symbol
                try:
                    symbol_candles = self._candle_cache.get(clean_symbol, [])
                    if not symbol_candles:
                        continue

                    timezone_obj = ZoneInfo("America/New_York")
                    resampled_5m = _resample(tuple(symbol_candles), Timeframe.FIVE_MIN, timezone_obj).bars
                    if not resampled_5m:
                        continue

                    series = MultiTimeframeSeries.from_5m(
                        list(resampled_5m),
                        entry_timeframe=Timeframe.FIVE_MIN,
                        timezone_name="America/New_York",
                        spread_bps=2.0,
                    )
                    snapshot = series.snapshot_at(now_utc)

                    minute = (now_utc.minute // 5) * 5
                    bar_time = now_utc.replace(minute=minute, second=0, microsecond=0)
                    expected_last_bar_start = bar_time - timedelta(minutes=5)
                    if expected_last_bar_start.tzinfo is None:
                        expected_last_bar_start = expected_last_bar_start.replace(tzinfo=timezone.utc)

                    if not snapshot.entry:
                        self.logger.warning(f"stale bars for {clean_symbol}: no entry-timeframe candles in snapshot")
                        continue

                    last_entry = snapshot.entry[-1]
                    last_ts = last_entry.timestamp
                    if last_ts.tzinfo is None:
                        last_ts = last_ts.replace(tzinfo=timezone.utc)

                    if last_ts < expected_last_bar_start:
                        self.logger.warning(f"stale bars for {clean_symbol}: latest={last_ts}, expected>={expected_last_bar_start}")
                        continue
                    self.latest_snapshots[clean_symbol] = snapshot
                    self.logger.info(f"[{clean_symbol}] MTF Chart Analysis | {snapshot.candle_bias_summary}")

                    analysis = strategy.analyze(snapshot)
                    signal = strategy.signal(snapshot)
                    if signal is None:
                        reason_msg = analysis.reason if analysis else "no signal"
                        self.logger.info(f"[{clean_symbol}] No signal generated | Reason: {reason_msg}")
                        continue

                    self.logger.info(f"[{clean_symbol}] Signal | Score: {signal.confidence:.2f} | Side: {signal.side} | Entry: ${signal.entry_price:.2f}")

                    analyzed_candidates.append((clean_symbol, signal.confidence, signal.side, signal.reason, signal.entry_price, signal.stop_price, signal.target_price))
                    dashboard_stocks.append({
                        "symbol": clean_symbol,
                        "market": "Global/US",
                        "current_price": signal.entry_price,
                        "score": signal.confidence,
                    })
                except Exception as sym_ex:
                    self.last_scan_errors += 1
                    if is_connectivity_error(sym_ex):
                        self.last_scan_connectivity_errors += 1
                    self.logger.error(f"CRITICAL: Symbol analysis error for {clean_symbol}: {sym_ex}")
            return analyzed_candidates, dashboard_stocks
        else:
            stream = getattr(self, "quote_stream", None)
            if stream is not None and ranked:
                try:
                    stream.subscribe(item.symbol for item in ranked)
                except RuntimeError as exc:
                    self.logger.warning("[SIP warmup] %s", exc)
            # The opening 09:30-09:35 ET five-minute candle is not complete yet.
            # Defer production ICT rather than treating the expected absence of a
            # current-session five-minute bar as a symbol acquisition failure.
            ny_now = now_utc.astimezone(ZoneInfo("America/New_York"))
            if dt_time(9, 30) <= ny_now.time() < dt_time(9, 35):
                self.ict_deferred = len(layer4_selected)
                if self.ict_deferred:
                    self.logger.info(
                        "[ICT Pipeline] Regular-session warm-up: first complete 5m bar "
                        "is not available until 09:35 ET; deferring "
                        f"{self.ict_deferred} selected symbols without ICT acquisition."
                    )
                return tuple(), dashboard_stocks

            dedup = dedup_tracker if dedup_tracker is not None else ICTDeduplicationTracker()
            # Backfill failed evaluations only. Do not fish for extra signals
            # or fan out requests through a transport outage.
            for index, item in enumerate(ranked):
                if index >= self.candidate_limit:
                    if self.ict_evaluation_successes >= self.candidate_limit or self.ict_connectivity_errors:
                        break
                    self.logger.info("[ICT reserve] rank=%d symbol=%s", index + 1, item.symbol)
                clean_symbol = item.symbol
                self.ict_attempts += 1
                try:
                    start_dt = now_utc - timedelta(days=HISTORY_DAYS)
                    if start_dt.tzinfo is None:
                        start_dt = start_dt.replace(tzinfo=timezone.utc)

                    acq_result = refresh_ict_market_data(
                        fetch_ict_market_data, self.stock_client, clean_symbol, start_dt, now_utc,
                        getattr(self.data_feed, "value", str(self.data_feed)).lower(),
                        self._ict_cache.get(clean_symbol),
                    )
                    if not (acq_result.b1_success and acq_result.b5_success):
                        self.ict_errors += 1
                        self.logger.error(f"[ICT Pipeline] symbol={clean_symbol} acquisition=failure error={acq_result.error_message}")
                        continue
                    if not acq_result.higher_timeframes_success:
                        self.ict_errors += 1
                        self.logger.error(
                            f"[ICT Pipeline] symbol={clean_symbol} required 1H/4H/Daily SIP context unavailable; "
                            "rejecting symbol analysis."
                        )
                        continue
                    self.ict_acquisition_successes += 1

                    diag = {}
                    adapter_res, instructions = generate_production_ict_signals(
                        acq_result,
                        now_utc,
                        dedup_tracker=dedup,
                        _allow_historical_evaluation=False,
                        diagnostics=diag,
                        layer4_score=getattr(item, "score", 0.0),
                    )
                    self.logger.info(
                        f"[ICT HTF Context] symbol={clean_symbol} "
                        f"feed={getattr(adapter_res, 'feed', self.data_feed).upper() if isinstance(getattr(adapter_res, 'feed', self.data_feed), str) else self.data_feed} "
                        f"Daily={len(getattr(adapter_res, 'daily', ()))} "
                        f"4H={len(getattr(adapter_res, 'four_hour', ()))} "
                        f"1H={len(getattr(adapter_res, 'one_hour', ()))} "
                        f"15M={len(getattr(adapter_res, 'b15', ()))}"
                    )

                    if not adapter_res.b1 or not adapter_res.b5:
                        self.ict_errors += 1
                        self.logger.error(
                            f"[ICT Pipeline] symbol={clean_symbol} stale/incomplete adapter data: "
                            "one-minute or five-minute stream is empty; executable instructions discarded"
                        )
                        continue

                    latest_b1_ns = max(bar["time_ns"] for bar in adapter_res.b1)
                    latest_b5_ns = max(bar["time_ns"] for bar in adapter_res.b5)
                    latest_b1_ts = datetime.fromtimestamp(
                        latest_b1_ns / 1_000_000_000, tz=timezone.utc
                    )
                    latest_b5_ts = datetime.fromtimestamp(
                        latest_b5_ns / 1_000_000_000, tz=timezone.utc
                    )
                    if (
                        latest_b1_ts < expected_last_1m_bar_start
                        or latest_b5_ts < expected_last_bar_start
                    ):
                        self.logger.warning(
                            f"[ICT Pipeline] symbol={clean_symbol} stale dedicated acquisition: "
                            f"latest_1m={latest_b1_ts} expected_1m>={expected_last_1m_bar_start}; "
                            f"latest_5m={latest_b5_ts} expected_5m>={expected_last_bar_start}; "
                            "executable instructions discarded"
                        )
                        continue
                    self._ict_cache[clean_symbol] = (now_utc, acq_result)
                    self._ict_cache.move_to_end(clean_symbol)
                    history_limit = max(16, min(50, len(pool_input))) if self.paper else 16
                    while len(self._ict_cache) > history_limit:
                        self._ict_cache.popitem(last=False)
                    self.ict_evaluation_successes += 1

                    b1_len = len(adapter_res.b1)
                    b5_len = len(adapter_res.b5)
                    b15_len = len(adapter_res.b15)
                    b15_complete = sum(1 for e in adapter_res.b15_coverage if e["status"] == "complete")
                    b15_partial = sum(1 for e in adapter_res.b15_coverage if e["status"] == "partial")
                    b15_gaps = count_b15_gaps(adapter_res.b15)
                    raw_entries = diag.get("raw_entries_count", 0)
                    entry_mode_passes = diag.get("entry_mode_passes_count", 0)
                    inst_count = len(instructions)

                    self.ict_raw_candidates += raw_entries
                    self.ict_entry_mode_passes += entry_mode_passes
                    self.ict_instructions += inst_count

                    self.logger.info(
                        f"[ICT Pipeline] symbol={clean_symbol} acquisition=success b1={b1_len} b5={b5_len} adapter=success "
                        f"b15={b15_len} b15_complete={b15_complete} b15_partial={b15_partial} b15_gaps={b15_gaps} "
                        f"raw_entries={raw_entries} entry_mode_passes={entry_mode_passes} instructions={inst_count}"
                    )

                    self.logger.info("[ICT filters] %s %s", clean_symbol, {
                        k: v for k, v in diag.items() if k.endswith("_count") or k == "invalidated_or_gapped"
                    })
                    # A successful fresh evaluation supersedes any prior watch.
                    # Expiry, invalidation, deduplication and the new bar all apply.
                    self.reaction_watch.pop(clean_symbol, None)
                    for inst in instructions:
                        profile = diag.get("equity_threshold_profile")
                        if profile and isinstance(item, Layer4CandidateScore) and isinstance(inst, ICTExecutionInstruction):
                            inst = opportunity.enrich(inst, item, bars_dict[clean_symbol], benchmark_bars_dict, profile)
                        if self.paper and isinstance(inst, ICTExecutionInstruction):
                            self._watch_reaction(inst)
                        self.logger.info("[ICT setup] %s", inst)
                        ict_instructions.append(inst)
                        dashboard_stocks.append({
                            "symbol": clean_symbol,
                            "market": "Global/US",
                            "current_price": inst.entry_price,
                            "score": 1.0,
                        })
                except InsufficientBarHistory as exc:
                    # Fifteen 5m bars can be formed in-session by 10:45 ET.
                    # Defer short but otherwise valid histories only until then.
                    if dt_time(9, 30) <= ny_now.time() < dt_time(10, 45):
                        self.ict_deferred += 1
                        self.ict_attempts -= 1
                        self.ict_acquisition_successes -= 1
                        self.logger.info("[ICT] %s awaiting ATR history: %s", clean_symbol, exc)
                    else:
                        self.ict_errors += 1
                        self.logger.error("[ICT] %s truncated history: %s", clean_symbol, exc)
                except Exception as sym_ex:
                    self.ict_errors += 1
                    if is_connectivity_error(sym_ex):
                        self.ict_connectivity_errors += 1
                    self.logger.error(f"CRITICAL: ICT acquisition/signal error for {clean_symbol}: {sym_ex}")
            return tuple(ict_instructions), dashboard_stocks


class LivePortfolioManager:
    """Portfolio & Position Manager modeled after Freqtrade Trade persistence model.
    Handles order execution, bracket orders, state tracking, and lock protection.
    """
    def __init__(
        self,
        trading_client: TradingClient,
        logger: logging.Logger,
        stock_client: StockHistoricalDataClient | None = None,
        order_journal: OrderLifecycleJournal | None = None,
        quote_stream: SIPQuoteStream | None = None,
    ) -> None:
        self.trading_client = trading_client
        self.logger = logger
        self.stock_client = stock_client
        self.order_journal = order_journal
        self.quote_stream = quote_stream
        self.order_journal_healthy = True
        self.last_order_journal_reconciliation_error: Exception | None = None
        self.last_equity: float | None = None
        self.last_submit_failures = 0
        self.last_flatten_errors = 0
        self._last_equity_date = None
        self.on_unprotected: Any | None = None
        self.filled_sweeps: set[tuple[str, int]] = set()
        self.setup_states: dict[str, str] = {}
        self.verified_positions = {}
        self.verified_exits: dict[str, tuple[float, float]] = {}
        self.entry_cutoff: datetime | None = None

    def _get_execution_quote(
        self,
        symbol: str,
        side: Side,
        signal_entry_price: float,
        settings: Settings,
    ) -> tuple[float, float, float] | None:
        """Return (executable price, bid, ask) from a fresh validated quote."""
        if self.quote_stream is None and (
            self.stock_client is None
            or not hasattr(self.stock_client, "get_stock_latest_quote")
        ):
            self.logger.info(
                f"Skipping {symbol}: SIP quote stream and latest-quote client unavailable "
                "[REJECTED_QUOTE_CLIENT_UNAVAILABLE]"
            )
            return None
        if not isfinite(signal_entry_price) or signal_entry_price <= 0:
            self.logger.info(
                f"Skipping {symbol}: invalid signal entry price [REJECTED_INVALID_SIGNAL_ENTRY]"
            )
            return None

        feed_name = settings.alpaca_realtime_feed.strip().lower()
        if feed_name not in ("iex", "sip"):
            self.logger.info(
                f"Skipping {symbol}: unsupported realtime quote feed {feed_name!r} "
                "[REJECTED_INVALID_QUOTE_FEED]"
            )
            return None
        feed_enum = DataFeed.SIP if feed_name == "sip" else DataFeed.IEX
        feed_label = "SIP NBBO" if feed_enum == DataFeed.SIP else "IEX reference quote"

        try:
            if self.quote_stream is not None:
                quote = self.quote_stream.get_latest_quote(
                    symbol,
                    max_age_seconds=settings.quote_max_age_seconds,
                    max_future_skew_seconds=settings.quote_max_future_skew_seconds,
                    wait_seconds=settings.quote_stream_wait_seconds,
                )
                feed_label = ("SIP WebSocket or snapshot NBBO"
                              if getattr(self.quote_stream, "snapshot_client", None) is not None
                              else "SIP WebSocket NBBO")
            else:
                request = StockLatestQuoteRequest(symbol_or_symbols=[symbol], feed=feed_enum)
                response = self.stock_client.get_stock_latest_quote(request)
                if isinstance(response, dict):
                    quote = response.get(symbol) or response.get(symbol.upper())
                else:
                    quote = getattr(response, symbol, None) or getattr(response, symbol.upper(), None)
            if quote is None:
                self.logger.info(
                    f"Skipping {symbol}: no fresh quote returned from {feed_label} "
                    "[REJECTED_QUOTE_MISSING]"
                )
                return None

            quote_time = getattr(quote, "timestamp", None)
            if quote_time is None or not isinstance(quote_time, datetime):
                self.logger.info(
                    f"Skipping {symbol}: missing or invalid quote timestamp from {feed_label} "
                    "[REJECTED_QUOTE_TIMESTAMP_MISSING]"
                )
                return None
            if quote_time.tzinfo is None:
                quote_time = quote_time.replace(tzinfo=timezone.utc)

            quote_age = (datetime.now(timezone.utc) - quote_time.astimezone(timezone.utc)).total_seconds()
            if isinstance(self.quote_stream, SIPQuoteStream):
                young, old = self.quote_stream.age_bounds(quote_time)
                quote_age = young if young < -settings.quote_max_future_skew_seconds else old
                feed_label = f"SIP {quote.source} NBBO"
            received = getattr(quote, "received", None)
            if isinstance(received, (float, int)):
                self.logger.info("[SIP timing] %s exchange_age=%.3f cache_age=%.3f",
                                 symbol, quote_age, time.monotonic()-received)
            if quote_age < -settings.quote_max_future_skew_seconds:
                self.logger.info(
                    f"Skipping {symbol}: future quote timestamp from {feed_label} "
                    f"(age={quote_age:.2f}s) [REJECTED_FUTURE_QUOTE]"
                )
                return None
            if quote_age > settings.quote_max_age_seconds:
                self.logger.info(
                    f"Skipping {symbol}: stale quote from {feed_label} "
                    f"(age={quote_age:.2f}s) [REJECTED_STALE_QUOTE]"
                )
                return None

            bid = float(getattr(quote, "bid_price", 0.0) or 0.0)
            ask = float(getattr(quote, "ask_price", 0.0) or 0.0)
            if not isfinite(bid) or not isfinite(ask) or bid <= 0 or ask <= 0:
                self.logger.info(
                    f"Skipping {symbol}: invalid quote prices from {feed_label} "
                    f"(bid={bid}, ask={ask}) [REJECTED_INVALID_QUOTE_PRICES]"
                )
                return None
            if bid >= ask:
                self.logger.info(
                    f"Skipping {symbol}: crossed or locked quote from {feed_label} "
                    f"(bid={bid:.4f}, ask={ask:.4f}) [REJECTED_CROSSED_QUOTE]"
                )
                return None

            midpoint = (bid + ask) / 2.0
            spread_pct = (ask - bid) / midpoint
            if spread_pct > settings.max_quote_spread_pct:
                self.logger.info(
                    f"Skipping {symbol}: quote spread={spread_pct:.4%} exceeds "
                    f"{settings.max_quote_spread_pct:.4%} from {feed_label} "
                    f"(bid={bid:.4f}, ask={ask:.4f}, midpoint={midpoint:.4f}) "
                    "[REJECTED_QUOTE_SPREAD]"
                )
                return None

            executable_price = ask if side is Side.BUY else bid
            deviation = abs(executable_price - signal_entry_price) / signal_entry_price
            if deviation > settings.max_execution_price_deviation_pct:
                self.logger.info(
                    f"Skipping {symbol}: quote execution price deviation={deviation:.4%} "
                    f"exceeds {settings.max_execution_price_deviation_pct:.4%} "
                    f"(signal={signal_entry_price:.4f}, executable={executable_price:.4f}) "
                    "[REJECTED_EXECUTION_PRICE_DEVIATION]"
                )
                return None

            self.logger.info(
                f"[Execution Quote] {symbol} feed={feed_label} bid={bid:.4f} ask={ask:.4f} "
                f"executable={executable_price:.4f} age={quote_age:.2f}s "
                f"spread={spread_pct:.4%} deviation={deviation:.4%}"
            )
            return executable_price, bid, ask
        except Exception as exc:
            self.logger.info(
                f"Skipping {symbol}: latest quote retrieval/validation failed ({exc}) "
                "[REJECTED_QUOTE_RETRIEVAL_ERROR]"
            )
            return None

    def _get_executable_price(
        self,
        symbol: str,
        side: Side,
        signal_entry_price: float,
        settings: Settings,
    ) -> float | None:
        """Return only the side-aware executable price when quote sides are not needed."""
        quote = self._get_execution_quote(symbol, side, signal_entry_price, settings)
        return quote[0] if quote is not None else None

    def _confirm_exit_group(self, order, client_id, symbol, side, quantity, target, stop):
        """Check initial and nested acknowledgements, including an intervening fill."""
        oid = _broker_order_field(order, "id")
        original_group = _broker_order_field(order, "group_id")
        original_legs = _broker_order_field(order, "legs") or []
        original_stop = (_broker_order_field(original_legs[0], "id")
                         if isinstance(original_legs, (list, tuple)) and len(original_legs) == 1 else None)
        for attempt in range(4):
            if attempt:
                if not oid or not callable(getattr(self.trading_client, "get_order_by_id", None)):
                    break
                if attempt > 1:
                    time.sleep(.10)
                order = self.trading_client.get_order_by_id(oid, filter=GetOrderByIdRequest(nested=True))
            if (str(_broker_order_field(order, "id")) != str(oid)
                    or _broker_order_field(order, "client_order_id") not in (None, client_id)
                    or not _broker_order_price_matches(order, "qty", quantity)):
                return order, False, "OCO response identity or original quantity mismatch"
            status = _broker_order_text(order, "status")
            closed = False
            expected = quantity
            if status in {"partially_filled", "filled", "canceled", "expired"}:
                inventory = self._broker_inventory()
                if inventory is None:
                    return order, False, "Missing independent broker inventory"
                signed = inventory.get(symbol, 0)
                if signed and (signed > 0) != (side == OrderSide.SELL):
                    return order, False, "OCO side would increase exposure"
                closed = not signed
                expected = abs(signed) or quantity
            ok, reason = _verify_oco_protection_order(
                order, symbol=symbol, side=side, quantity=expected, closed=closed,
                take_profit_price=target, stop_loss_price=stop,
            )
            if ok and attempt:
                linked_stop = _broker_order_field(order, "legs")[0]
                if ((original_group and str(_broker_order_field(order, "group_id")) != str(original_group))
                        or (original_stop and str(_broker_order_field(linked_stop, "id")) != str(original_stop))):
                    return order, False, "OCO group or linked stop changed during verification"
            if ok and not closed and any(
                _broker_order_text(leg, "status") == "held"
                for leg in _broker_order_field(order, "legs")
            ):
                # Always confirm a held stop on a fresh nested broker read.
                if not attempt:
                    reason = "held stop needs nested broker confirmation"
                    continue
                if _broker_order_field(order, "client_order_id") != client_id:
                    return order, False, "held OCO client id mismatch"
            if ok:
                return order, True, ""
            if attempt and status not in {"accepted", "pending_new", "partially_filled", "filled", "canceled"}:
                legs = _broker_order_field(order, "legs") or []
                if not any(_broker_order_text(leg, "status") in {"accepted", "pending_new"} for leg in legs):
                    break
        return order, False, reason

    def _broker_inventory(self) -> dict[str, Decimal] | None:
        fetch = getattr(self.trading_client, "get_all_positions", None)
        if not callable(fetch):
            return None
        result = {}
        for position in fetch():
            symbol = _broker_order_text(position, "symbol").upper()
            qty = Decimal(str(_broker_order_field(position, "qty")))
            if not symbol or symbol in result or not qty.is_finite() or not qty:
                raise ValueError("Unverifiable broker position")
            result[symbol] = qty
        return result

    def _settle_emergency_exit(self, intent, entry, parent, stop) -> None:
        """Settle a canceled, never-executed OCO only with independent proof of cleanup."""
        journal = self.order_journal
        symbol, cid = intent["symbol"], intent["client_order_id"]
        entry_id = intent["entry_order_id"]
        qty = Decimal(str(intent["requested_qty"]))
        records = journal.owned_order_records()
        for leg in (parent, stop):
            record = records.get(leg["order_id"], {})
            if (record.get("status") != "canceled" or record.get("symbol") != symbol
                    or record.get("group_id") != parent["group_id"]
                    or record.get("order_role") != leg["group_role"]
                    or record.get("client_order_id") != cid
                    or not _broker_order_price_matches(record, "filled_qty", 0)):
                return
        close_id = journal.emergency_exit_for(entry_id, symbol, qty)
        if not close_id:
            return
        # Recheck both executions independently of the journal. Never resubmit
        # an exit or reconstruct a fill from account flatness.
        for oid, side in ((entry_id, entry["side"]), (close_id, parent["side"])):
            current = self.trading_client.get_order_by_id(oid)
            if (str(_broker_order_field(current, "id")) != oid
                    or _broker_order_text(current, "symbol").upper() != symbol
                    or _broker_order_text(current, "side") != side
                    or _broker_order_text(current, "status") != records[oid]["status"]
                    or records[oid]["status"] not in {"filled", "canceled", "expired"}
                    or not _broker_order_price_matches(current, "filled_qty", qty)
                    or _broker_order_field(current, "client_order_id") != records[oid]["client_order_id"]):
                return
        if self._broker_inventory() != {} or self.trading_client.get_orders(
            GetOrdersRequest(status=QueryOrderStatus.OPEN)
        ) != []:
            return
        journal.append(
            "protective_order_closed_by_emergency", client_order_id=cid, symbol=symbol,
            entry_order_id=entry_id, close_order_id=close_id, filled_qty=str(qty),
            take_profit_order_id=parent["order_id"], stop_loss_order_id=stop["order_id"],
        )
        self.logger.info("[Order Journal] %s emergency exit verified, canceled OCO reconciled.", symbol)

    def reconcile_order_journal(self) -> bool:
        """Reconcile tracked Alpaca orders and fills; return False when journal state is unsafe."""
        journal = getattr(self, "order_journal", None)
        if journal is None:
            return True
        self.last_order_journal_reconciliation_error = None
        self.verified_exits.clear()
        self.verified_positions.clear()
        try:
            events = journal.read_events()
        except Exception as exc:
            self.order_journal_healthy = False
            self.last_order_journal_reconciliation_error = exc
            if self.on_unprotected and getattr(self, "_has_positions", False):
                self.on_unprotected("Unable to establish protection with unreadable order journal")
            self.logger.critical(f"[Order Journal] Cannot read lifecycle journal; new entries will fail closed: {exc}")
            return False

        self.order_journal_healthy = True

        resolved_client_ids = set()
        resolved_protection_ids = set()
        for event in events:
            event_type = event.get("event_type")
            client_id = event.get("client_order_id")
            if event_type in {
                "entry_submission_aborted", "entry_submission_rejected", "entry_order_finalized", "entry_order_unfilled"
            } and client_id:
                resolved_client_ids.add(str(client_id))
            elif event_type in {"entry_order_submitted", "entry_order_recovered"}:
                parent = event.get("parent_order") or {}
                children = event.get("child_orders") or []
                if parent.get("order_id") and len(children) >= 2 and client_id:
                    resolved_client_ids.add(str(client_id))
            elif event_type in PROTECTION_RESOLUTIONS and client_id:
                resolved_protection_ids.add(str(client_id))

        # Recover requests whose submit response was ambiguous, using the stable
        # client_order_id written before the broker request was sent.
        lookup_by_client_id = getattr(self.trading_client, "get_order_by_client_id", None)
        if callable(lookup_by_client_id):
            for event in events:
                if event.get("event_type") != "entry_intent":
                    continue
                client_id = str(event.get("client_order_id", ""))
                if not client_id or client_id in resolved_client_ids:
                    continue
                try:
                    recovered = lookup_by_client_id(client_id)
                    parent = snapshot_order(
                        recovered,
                        role_hint="entry",
                        client_order_id=client_id,
                    )
                    parent_id = parent.get("order_id")
                    recovered_order = recovered
                    get_order_by_id_for_recovery = getattr(
                        self.trading_client, "get_order_by_id", None
                    )
                    if parent_id and callable(get_order_by_id_for_recovery):
                        try:
                            recovered_order = get_order_by_id_for_recovery(
                                parent_id, GetOrderByIdRequest(nested=True)
                            )
                        except Exception as nested_exc:
                            if is_connectivity_error(nested_exc):
                                self.order_journal_healthy = False
                                self.last_order_journal_reconciliation_error = nested_exc
                            self.logger.warning(
                                f"[Order Journal] Could not retrieve nested bracket legs for "
                                f"client_order_id={client_id}: {nested_exc}"
                            )
                    children = [
                        snapshot_order(leg, parent_order_id=parent_id)
                        for leg in (_value_for_journal(recovered_order, "legs") or [])
                    ]
                    tif_value = _value_for_journal(recovered, "time_in_force")
                    tif_text = str(getattr(tif_value, "value", tif_value) or "").strip().lower()
                    class_value = _value_for_journal(recovered, "order_class")
                    class_text = str(getattr(class_value, "value", class_value) or "").strip().lower()
                    is_ioc_entry = (
                        tif_text == "ioc"
                        or (
                            str(event.get("strategy") or "").strip().lower() == "ict_v106"
                            and class_text in {"", "simple"}
                        )
                    )
                    if is_ioc_entry:
                        raw_status = _value_for_journal(recovered, "status")
                        status_text = str(getattr(raw_status, "value", raw_status) or "").strip().lower()
                        terminal_statuses = {"filled", "canceled", "cancelled", "expired", "rejected", "done_for_day"}
                        recovery_event = (
                            "entry_order_finalized"
                            if status_text in terminal_statuses
                            else "entry_order_status_uncertain"
                        )
                        current_events = journal.read_events()
                        latest_for_client = next(
                            (
                                item for item in reversed(current_events)
                                if item.get("client_order_id") == client_id
                                and item.get("event_type") in {
                                    "entry_order_finalized", "entry_order_status_uncertain"
                                }
                            ),
                            None,
                        )
                        previous_snapshot = (
                            latest_for_client.get("entry_order")
                            if isinstance(latest_for_client, dict)
                            else None
                        )
                        if (
                            latest_for_client is None
                            or previous_snapshot != parent
                            or latest_for_client.get("event_type") != recovery_event
                        ):
                            journal.append(
                                recovery_event,
                                client_order_id=client_id,
                                symbol=event.get("symbol"),
                                entry_order=parent,
                                status=status_text,
                                filled_qty=_value_for_journal(recovered, "filled_qty"),
                                filled_avg_price=_value_for_journal(recovered, "filled_avg_price"),
                                terminal=status_text in terminal_statuses,
                                recovered=True,
                            )
                        if recovery_event == "entry_order_finalized":
                            resolved_client_ids.add(client_id)
                    else:
                        if len(children) < 2:
                            self.logger.warning(
                                f"[Order Journal] Bracket legs remain unverified for "
                                f"client_order_id={client_id}; retaining unresolved recovery state."
                            )
                            continue
                        journal.append(
                            "entry_order_recovered",
                            client_order_id=client_id,
                            symbol=event.get("symbol"),
                            parent_order=parent,
                            child_orders=children,
                            recovered=True,
                        )
                        self.logger.warning(
                            f"[Order Journal] Recovered ambiguous broker submission "
                            f"client_order_id={client_id} order_id={parent_id}"
                        )
                        resolved_client_ids.add(client_id)
                except Exception as exc:
                    status_code = getattr(exc, "status_code", None)
                    if status_code == 404:
                        self.logger.debug(
                            f"[Order Journal] Ambiguous client_order_id={client_id} not visible yet."
                        )
                    else:
                        self.last_order_journal_reconciliation_error = exc
                        if is_connectivity_error(exc):
                            self.order_journal_healthy = False
                        self.logger.warning(
                            f"[Order Journal] Could not reconcile client_order_id={client_id}: {exc}"
                        )

        # Recover OCO orders whose submit acknowledgement or nested legs were
        # ambiguous. The stable client_order_id was fsynced before submission.
        try:
            events = journal.read_events()
        except Exception as exc:
            self.order_journal_healthy = False
            self.last_order_journal_reconciliation_error = exc
            self.logger.critical(f"[Order Journal] Journal read failed during reconciliation: {exc}")
            return False

        cleanup_candidates = {}
        latest_entry_by_order_id = {}
        for item in events:
            if item.get("event_type") in {
                "entry_order_finalized", "entry_order_status_uncertain"
            }:
                entry_snapshot = item.get("entry_order") or {}
                if entry_snapshot.get("order_id"):
                    latest_entry_by_order_id[str(entry_snapshot["order_id"])] = entry_snapshot

        for event in events:
            if event.get("event_type") != "protective_order_intent":
                continue
            protection_client_id = str(event.get("client_order_id") or "")
            if not protection_client_id or protection_client_id in resolved_protection_ids:
                continue
            try:
                if not callable(lookup_by_client_id):
                    continue
                recovered_protection = lookup_by_client_id(protection_client_id)
                protection_parent = snapshot_order(
                    recovered_protection,
                    role_hint="unknown",
                    client_order_id=protection_client_id,
                )
                protection_id = protection_parent.get("order_id")
                nested_protection = recovered_protection
                get_nested = getattr(self.trading_client, "get_order_by_id", None)
                if protection_id and callable(get_nested):
                    try:
                        nested_protection = get_nested(
                            protection_id, filter=GetOrderByIdRequest(nested=True)
                        )
                    except TypeError:
                        nested_protection = get_nested(
                            protection_id, GetOrderByIdRequest(nested=True)
                        )
                protection_legs = _value_for_journal(nested_protection, "legs") or []
                entry_order_id = str(event.get("entry_order_id") or "")
                entry_snapshot = latest_entry_by_order_id.get(entry_order_id) or event.get("entry_order") or {}
                entry_side = str(entry_snapshot.get("side", "")).lower()
                close_side = {"buy": "sell", "sell": "buy"}.get(entry_side)
                broker_positions = self._broker_inventory()
                remaining = None if broker_positions is None else abs(broker_positions.get(event.get("symbol"), 0))
                cleanup = remaining == 0 and _broker_order_text(nested_protection, "status") == "canceled" and (
                    len(protection_legs) == 1 and _broker_order_text(protection_legs[0], "status") == "canceled"
                )
                verified, reason = _check_oco_group(
                    nested_protection, symbol=event.get("symbol"), side=close_side,
                    quantity=remaining or entry_snapshot.get("filled_qty"), closed=remaining == 0,
                    canceled_for_cleanup=cleanup,
                    take_profit_price=event.get("take_profit_price"),
                    stop_loss_price=event.get("stop_loss_price"),
                )
                if (not verified or not close_side or not entry_order_id
                        or str(entry_snapshot.get("order_id")) != entry_order_id
                        or entry_snapshot.get("symbol") != event.get("symbol")
                        or str(_broker_order_field(nested_protection, "id")) != str(protection_id)
                        or _broker_order_field(nested_protection, "client_order_id") != protection_client_id
                        or not _broker_order_price_matches(nested_protection, "qty", event.get("requested_qty"))):
                    self.logger.warning("Unverified recovered OCO %s: %s", protection_client_id, reason)
                    continue
                child_snapshots = [
                    snapshot_order(leg, parent_order_id=protection_id)
                    for leg in protection_legs
                ]
                if cleanup:
                    cleanup_candidates[protection_client_id] = (
                        event, entry_snapshot, snapshot_order(nested_protection), child_snapshots[0],
                    )
                    continue
                journal.append(
                    "protective_order_submitted",
                    client_order_id=protection_client_id,
                    symbol=event.get("symbol"),
                    entry_order_id=entry_order_id,
                    entry_order=entry_snapshot,
                    protective_order=snapshot_order(
                        nested_protection,
                        role_hint="unknown",
                        client_order_id=protection_client_id,
                    ),
                    child_orders=child_snapshots,
                    filled_qty=event.get("requested_qty"),
                    recovered=True,
                )
                resolved_protection_ids.add(protection_client_id)
            except Exception as exc:
                if getattr(exc, "status_code", None) == 404:
                    continue
                self.last_order_journal_reconciliation_error = exc
                if is_connectivity_error(exc):
                    self.order_journal_healthy = False
                self.logger.warning(
                    f"[Order Journal] Could not recover OCO "
                    f"client_order_id={protection_client_id}: {exc}"
                )

        try:
            events = journal.read_events()
        except Exception as exc:
            self.order_journal_healthy = False
            self.last_order_journal_reconciliation_error = exc
            self.logger.critical(f"[Order Journal] Journal read failed during reconciliation: {exc}")
            return False

        orders: dict[str, dict[str, Any]] = {}
        known_fill_ids = set()
        known_fill_quantity: dict[str, float] = {}
        for event in events:
            event_type = event.get("event_type")
            if event_type in {"entry_order_submitted", "entry_order_recovered"}:
                snapshots = [event.get("parent_order"), *(event.get("child_orders") or [])]
                for snapshot in snapshots:
                    if isinstance(snapshot, dict) and snapshot.get("order_id"):
                        orders[str(snapshot["order_id"])] = snapshot
            elif event_type in {"entry_order_finalized", "entry_order_status_uncertain"}:
                snapshot = event.get("entry_order")
                if isinstance(snapshot, dict) and snapshot.get("order_id"):
                    orders[str(snapshot["order_id"])] = snapshot
            elif event_type in {"protective_order_submitted", "protective_order_status_uncertain"}:
                entry_snapshot = event.get("entry_order")
                if isinstance(entry_snapshot, dict) and entry_snapshot.get("order_id"):
                    orders[str(entry_snapshot["order_id"])] = entry_snapshot
                protective_snapshot = event.get("protective_order")
                if isinstance(protective_snapshot, dict) and protective_snapshot.get("order_id"):
                    orders[str(protective_snapshot["order_id"])] = {
                        **protective_snapshot,
                        "order_role": ("take_profit" if protective_snapshot.get("group_role") == "take_profit"
                                       else "unknown"),
                    }
                for child in event.get("child_orders") or []:
                    if isinstance(child, dict) and child.get("order_id"):
                        orders[str(child["order_id"])] = child
            elif event_type == "unprotected_position_emergency_flatten_submitted":
                snapshot = event.get("emergency_close_order")
                if isinstance(snapshot, dict) and snapshot.get("order_id"):
                    orders[str(snapshot["order_id"])] = snapshot
            elif event_type == "order_state":
                snapshot = event.get("order")
                if isinstance(snapshot, dict) and snapshot.get("order_id"):
                    orders[str(snapshot["order_id"])] = snapshot
            elif event_type in {"eod_close_order_submitted", "flatten_close_order_submitted"} and event.get("order_id"):
                orders[str(event["order_id"])] = {
                    "order_id": str(event["order_id"]),
                    "symbol": event.get("symbol"),
                    "order_role": str(
                        event.get("order_role")
                        or ("eod_liquidation" if event_type == "eod_close_order_submitted" else "emergency_cleanup")
                    ),
                    "status": "unknown",
                    "filled_qty": "0",
                }
            elif event_type == "fill":
                fill_id = str(event.get("fill_id", ""))
                order_id = str(event.get("order_id", ""))
                if fill_id:
                    known_fill_ids.add(fill_id)
                if order_id:
                    known_fill_quantity[order_id] = (
                        known_fill_quantity.get(order_id, 0.0)
                        + float(event.get("qty") or 0.0)
                    )

        get_order_by_id = getattr(self.trading_client, "get_order_by_id", None)
        if not callable(get_order_by_id):
            self.logger.warning("[Order Journal] Broker client does not expose get_order_by_id; lifecycle polling skipped.")
            if journal.has_unresolved_entry_intents() or journal.has_unresolved_protection_intents():
                self.order_journal_healthy = False
                self.logger.critical(
                    "[Order Journal] Unresolved broker intents cannot be verified without order lookup; "
                    "new entries remain disabled."
                )
            if self._broker_inventory():
                self.order_journal_healthy = False
                if self.on_unprotected:
                    self.on_unprotected("Broker exit verification unavailable for open positions")
            return self.order_journal_healthy

        for order_id, previous in orders.items():
            previous_status = str(previous.get("status", "")).lower()
            previous_filled = float(previous.get("filled_qty") or 0.0)
            observed_filled = known_fill_quantity.get(order_id, 0.0)
            if previous_status in {"filled", "canceled", "expired", "rejected", "replaced"} and (
                observed_filled + 1e-9 >= previous_filled
            ):
                continue

            try:
                broker_order = get_order_by_id(order_id)
                current = snapshot_order(
                    broker_order,
                    role_hint=str(previous.get("order_role", "unknown")),
                    client_order_id=previous.get("client_order_id"),
                    parent_order_id=previous.get("parent_order_id"),
                )
                # Keep context that the broker API may omit on an individual child-order lookup.
                for key in ("order_role", "parent_order_id", "client_order_id"):
                    if not current.get(key) or current.get(key) == "unknown":
                        if previous.get(key):
                            current[key] = previous[key]
                if current != previous:
                    journal.append("order_state", order=current)
                if (
                    str(previous.get("order_role") or "").strip().lower() == "entry"
                    and previous.get("client_order_id")
                ):
                    raw_status = _value_for_journal(broker_order, "status")
                    current_status = str(
                        getattr(raw_status, "value", raw_status) or ""
                    ).strip().lower()
                    terminal_entry_statuses = {
                        "filled", "canceled", "cancelled", "expired", "rejected", "done_for_day"
                    }
                    if current_status in terminal_entry_statuses:
                        latest_events = journal.read_events()
                        client_id = str(previous["client_order_id"])
                        already_finalized = any(
                            item.get("event_type") in {
                                "entry_order_finalized", "entry_order_unfilled"
                            }
                            and item.get("client_order_id") == client_id
                            for item in latest_events
                        )
                        if not already_finalized:
                            journal.append(
                                "entry_order_finalized",
                                client_order_id=client_id,
                                symbol=current.get("symbol"),
                                entry_order=current,
                                status=current_status,
                                filled_qty=_value_for_journal(broker_order, "filled_qty"),
                                filled_avg_price=_value_for_journal(broker_order, "filled_avg_price"),
                                terminal=True,
                                recovered=True,
                            )
                filled_qty = float(_value_for_journal(broker_order, "filled_qty") or 0.0)
                if filled_qty <= observed_filled + 1e-9:
                    continue

                page_token = None
                while True:
                    params = {
                        "order_id": order_id,
                        "direction": "asc",
                        "page_size": 100,
                    }
                    if page_token:
                        params["page_token"] = page_token
                    activities = self.trading_client.get("/account/activities/FILL", params)
                    if not isinstance(activities, list) or not activities:
                        break
                    for activity in activities:
                        fill_id = _value_for_journal(activity, "id")
                        if fill_id is None:
                            continue
                        fill_id = str(fill_id)
                        if fill_id in known_fill_ids:
                            continue
                        journal.append(
                            "fill",
                            fill_id=fill_id,
                            order_id=str(_value_for_journal(activity, "order_id") or order_id),
                            symbol=_value_for_journal(activity, "symbol") or current.get("symbol"),
                            side=_plain_for_journal(_value_for_journal(activity, "side")),
                            qty=str(_value_for_journal(activity, "qty") or "0"),
                            price=str(_value_for_journal(activity, "price") or "0"),
                            transaction_time=_plain_for_journal(
                                _value_for_journal(activity, "transaction_time")
                            ),
                            fill_type=_plain_for_journal(_value_for_journal(activity, "type")),
                            order_status=_plain_for_journal(
                                _value_for_journal(activity, "order_status")
                            ),
                            cum_qty=str(_value_for_journal(activity, "cum_qty") or ""),
                            leaves_qty=str(_value_for_journal(activity, "leaves_qty") or ""),
                        )
                        known_fill_ids.add(fill_id)
                        known_fill_quantity[order_id] = (
                            known_fill_quantity.get(order_id, 0.0)
                            + float(_value_for_journal(activity, "qty") or 0.0)
                        )
                    if len(activities) < 100:
                        break
                    page_token = _value_for_journal(activities[-1], "id")
                    if not page_token:
                        break
            except Exception as exc:
                self.order_journal_healthy = False
                self.last_order_journal_reconciliation_error = exc
                self.logger.warning(
                    f"[Order Journal] Reconciliation failed for order_id={order_id}: {exc}; "
                    "new entries are disabled until journal reconciliation succeeds."
                )

        # Only after polling all four orders and importing any delayed fills.
        for candidate in cleanup_candidates.values():
            try:
                self._settle_emergency_exit(*candidate)
            except Exception as exc:
                self.order_journal_healthy = False
                self.last_order_journal_reconciliation_error = exc
                self.logger.warning("Could not verify emergency exit: %s", exc)

        # A crash can happen between a fill and the first OCO journal write.
        # A resolved entry intent alone never proves the remaining shares are safe.
        try:
            self._check_open_ioc_protection(journal)
        except Exception as exc:
            self.order_journal_healthy = False
            self.last_order_journal_reconciliation_error = exc
            self.logger.critical("Cannot establish IOC protection: %s", exc)
            if self.on_unprotected is not None:
                self.on_unprotected(str(exc))
        if journal.has_unresolved_entry_intents() or journal.has_unresolved_protection_intents():
            self.order_journal_healthy = False
            self.logger.critical(
                "[Order Journal] Unresolved entry/protection intent remains after broker reconciliation; "
                "new entries stay disabled."
            )
        return self.order_journal_healthy

    def _verify_portions(self, symbol, quantity, entry, groups, intents):
        """Read-only recovery of independently linked protections, counted once per group."""
        side = "sell" if quantity > 0 else "buy"
        active = []
        occupied_ids, group_ids = set(), set()
        total = Decimal(0)
        for parent_id, event in groups.items():
            saved = event["protective_order"]
            intent = intents[event["client_order_id"]]
            if not parent_id or intent["entry_order_id"] != entry["order_id"]:
                raise ValueError("Protection belongs to a different entry")
            order = self.trading_client.get_order_by_id(parent_id, filter=GetOrderByIdRequest(nested=True))
            group_id = _broker_order_field(order, "group_id")
            legs = _broker_order_field(order, "legs") or []
            child_id = _broker_order_field(legs[0], "id") if len(legs)==1 else None
            if (str(_broker_order_field(order, "id")) != str(parent_id)
                    or str(group_id) != str(saved.get("group_id"))
                    or str(child_id) != str(event["child_orders"][0]["order_id"])
                    or not child_id or group_id in group_ids or occupied_ids.intersection((parent_id,child_id))):
                raise ValueError("Conflicting protection identifiers")
            group_ids.add(group_id)
            occupied_ids.update((parent_id,child_id))
            size = Decimal(str(intent["requested_qty"]))
            if not size.is_finite() or size <= 0 or not _broker_order_price_matches(order, "qty", size):
                raise ValueError("Invalid exit allocation")
            total += size
            closed = (_broker_order_text(order, "status") == "filled"
                      or _broker_order_text(legs[0], "status") == "filled")
            remaining = size - Decimal(str(_broker_order_field(order, "filled_qty") or 0))
            ok, why = _verify_oco_protection_order(
                order, symbol=symbol, side=side, quantity=size if closed else remaining,
                take_profit_price=intent["take_profit_price"], stop_loss_price=intent["stop_loss_price"],
                closed=closed)
            if not ok:
                raise ValueError(why)
            if not closed:
                active.append((remaining,float(intent["stop_loss_price"]),float(intent["take_profit_price"])))
        if (total != Decimal(str(entry["filled_qty"])) or not active
                or sum(x[0] for x in active) != abs(Decimal(str(quantity)))):
            raise ValueError("Group coverage does not match signed inventory")
        conservative = min if quantity > 0 else max
        stop = conservative(x[1] for x in active)
        self.verified_positions[normalize_symbol(symbol)] = (float(quantity), stop)
        self.verified_exits[symbol] = (stop, conservative(x[2] for x in active))

    def _check_open_ioc_protection(self, journal: OrderLifecycleJournal) -> None:
        events = journal.read_events()
        entries = {}
        intents = {}
        confirmed = {}
        for event in events:
            kind = event.get("event_type")
            if kind == "entry_order_finalized":
                entry = event.get("entry_order") or {}
                if entry.get("order_class") == "bracket":
                    continue  # Legacy attached exits are tracked as bracket children.
                filled = Decimal(str(entry.get("filled_qty") or event.get("filled_qty") or 0))
                if filled > 0:
                    entries[entry["symbol"]] = entry
            elif kind == "protective_order_intent":
                intents[event["client_order_id"]] = event
            elif kind == "protective_order_submitted":
                entry_id = str(event.get("entry_order_id"))
                group = (event.get("protective_order") or {}).get("order_id")
                confirmed.setdefault(entry_id, {})[group] = event
        self.setup_states = journal.setup_states()
        filled_ids = {ev.get("client_order_id") for ev in events
                      if ev.get("event_type") == "entry_order_finalized"
                      and Decimal(str((ev.get("entry_order") or {}).get("filled_qty")
                                      or ev.get("filled_qty") or 0)) > 0}
        self.filled_sweeps.update(
            (ev["symbol"], int(ev["sweep_ns"])) for ev in events
            if ev.get("event_type") == "entry_intent" and ev.get("sweep_ns")
            and ev.get("client_order_id") in filled_ids
        )
        # Account exposure is authoritative, including after moving to a fresh machine.
        actual = self._broker_inventory()
        try:
            documented = journal.owned_position_quantities()
        except FillReportingLag as exc:
            if actual is None:
                raise
            documented = None
            self.last_order_journal_reconciliation_error = exc
        if actual is not None and actual != documented:
            self.order_journal_healthy = False
            self.logger.warning("Broker inventory and fill history differ. Blocking entries pending reconciliation.")
        inventory = documented if actual is None else actual
        for symbol, quantity in inventory.items():
            if symbol not in entries:
                if actual is None:
                    continue  # Only historical bracket records in an offline journal.
                raise ValueError(f"{symbol}: broker exposure without a matching IOC entry")
            entry = entries[symbol]
            groups = confirmed.get(str(entry["order_id"]), {})
            if len(groups) > 1:
                self._verify_portions(symbol, quantity, entry, groups, intents)
                continue
            event = next(iter(groups.values()), {})
            parent = event.get("protective_order") or {}
            intent = intents.get(event.get("client_order_id"), {})
            if not parent.get("order_id") or not intent:
                raise ValueError(f"{symbol}: open IOC inventory without confirmed OCO")
            order = self.trading_client.get_order_by_id(
                parent["order_id"], filter=GetOrderByIdRequest(nested=True)
            )
            ok, reason = _verify_oco_protection_order(
                order, symbol=symbol, side="sell" if quantity > 0 else "buy",
                quantity=abs(quantity), take_profit_price=intent.get("take_profit_price"),
                stop_loss_price=intent.get("stop_loss_price"),
            )
            # The broker can execute an exit between the inventory and nested
            # order reads. Require both a matching execution and a fresh position.
            if not ok and actual is not None and _broker_order_text(order, "status") in {
                "partially_filled", "filled", "canceled", "expired"
            }:
                current = self._broker_inventory().get(symbol, Decimal(0))
                if current != quantity and (not current or current * quantity > 0):
                    self.order_journal_healthy = False  # Reconcile fills before opening new risk.
                    ok, reason = _verify_oco_protection_order(
                        order, symbol=symbol, side="sell" if quantity > 0 else "buy",
                        quantity=abs(current) or intent["requested_qty"], closed=not current,
                        take_profit_price=intent.get("take_profit_price"),
                        stop_loss_price=intent.get("stop_loss_price"),
                    )
                    quantity = current
            saved_legs = event.get("child_orders") or []
            if (not ok or str(_broker_order_field(order, "id")) != str(parent["order_id"])
                    or str(_broker_order_field(order, "group_id")) != str(parent.get("group_id"))
                    or (len(saved_legs) == 1 and str(_broker_order_field(
                        _broker_order_field(order, "legs")[0], "id")) != str(saved_legs[0].get("order_id")))
                    or str(intent.get("entry_order_id")) != str(entry["order_id"])):
                raise ValueError(f"{symbol}: invalid active OCO {reason}")
            if not quantity:
                continue
            self.verified_positions[normalize_symbol(symbol)] = (
                float(quantity), float(intent["stop_loss_price"])
            )
            self.verified_exits[symbol] = (float(intent["stop_loss_price"]), float(intent["take_profit_price"]))

    def reconcile_fee_activities(
        self,
        start_utc: datetime,
        end_utc: datetime,
    ) -> int:
        """Append observed broker FEE activities; failures never block position management."""
        journal = getattr(self, "order_journal", None)
        if journal is None:
            return 0
        if (
            start_utc.tzinfo is None or start_utc.utcoffset() is None
            or end_utc.tzinfo is None or end_utc.utcoffset() is None
        ):
            self.logger.warning("[Order Journal] Fee reconciliation skipped: reporting window must be timezone-aware.")
            return 0
        try:
            existing = {
                str(event.get("activity_id"))
                for event in journal.read_events()
                if event.get("event_type") == "fee_activity" and event.get("activity_id")
            }
        except Exception as exc:
            self.logger.warning(f"[Order Journal] Fee activity lookup skipped; journal read failed: {exc}")
            return 0

        get_activity = getattr(self.trading_client, "get", None)
        if not callable(get_activity):
            self.logger.warning("[Order Journal] Broker client does not expose activity retrieval; fee lookup skipped.")
            return 0

        page_token = None
        appended = 0
        while True:
            params = {
                "after": start_utc.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
                "until": end_utc.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
                "direction": "asc",
                "page_size": 100,
            }
            if page_token:
                params["page_token"] = page_token
            try:
                activities = get_activity("/account/activities/FEE", params)
            except Exception as exc:
                self.logger.warning(f"[Order Journal] Broker fee activity lookup failed: {exc}")
                break
            if not isinstance(activities, list) or not activities:
                break
            for activity in activities:
                activity_id = _value_for_journal(activity, "id")
                if activity_id is None or str(activity_id) in existing:
                    continue
                try:
                    journal.append(
                        "fee_activity",
                        activity_id=str(activity_id),
                        activity_type=_plain_for_journal(
                            _value_for_journal(activity, "activity_type")
                        ),
                        activity_sub_type=_plain_for_journal(
                            _value_for_journal(activity, "activity_sub_type")
                        ),
                        net_amount=str(_value_for_journal(activity, "net_amount") or "0"),
                        symbol=_value_for_journal(activity, "symbol"),
                        date=_plain_for_journal(_value_for_journal(activity, "date")),
                        created_at=_plain_for_journal(
                            _value_for_journal(activity, "created_at")
                        ),
                        description=_plain_for_journal(
                            _value_for_journal(activity, "description")
                        ),
                    )
                except Exception as exc:
                    self.logger.warning(
                        f"[Order Journal] Could not persist broker fee activity {activity_id}: {exc}"
                    )
                    return appended
                existing.add(str(activity_id))
                appended += 1
            if len(activities) < 100:
                break
            page_token = _value_for_journal(activities[-1], "id")
            if not page_token:
                break
        return appended

    def fetch_account_and_positions(self) -> tuple[float, float, float, list[dict[str, Any]], list[dict[str, Any]], set[str]]:
        account = self.trading_client.get_account()
        account_id = getattr(account, "id", None)
        if account_id and not getattr(self, "_logged_account", False):
            self.logger.info("Broker account ending in %s", str(account_id)[-4:])
            self._logged_account = True
        account_cash = float(account.cash)
        account_equity = float(account.equity)
        buying_power = float(account.buying_power)
        if not all(isfinite(value) for value in (account_cash, account_equity, buying_power)):
            raise RuntimeError(
                "Alpaca account snapshot contains non-finite cash, equity, or buying power"
            )
        if account_equity <= 0:
            raise RuntimeError("Alpaca account equity is not positive; new entries disabled")

        if not hasattr(self, 'last_equity') or self.last_equity is None:
            if hasattr(account, 'last_equity') and account.last_equity is not None:
                try:
                    candidate_last_equity = float(account.last_equity)
                    self.last_equity = (
                        candidate_last_equity
                        if isfinite(candidate_last_equity) and candidate_last_equity > 0
                        else account_equity
                    )
                except (ValueError, TypeError):
                    self.last_equity = account_equity
            else:
                self.last_equity = account_equity

        open_positions = []
        dashboard_positions = []
        locked_symbols = set()
        positions_resp = self.trading_client.get_all_positions()
        for p in positions_resp:
            sym = p.symbol.upper().strip()
            locked_symbols.add(sym)
            qty = float(p.qty)
            avg_entry = float(p.avg_entry_price)
            curr_price = float(p.current_price) if hasattr(p, 'current_price') else avg_entry
            unrealized_pnl = float(p.unrealized_pl) if hasattr(p, 'unrealized_pl') else 0.0
            if not all(isfinite(value) for value in (qty, avg_entry, curr_price, unrealized_pnl)):
                raise RuntimeError(
                    f"Alpaca position snapshot contains non-finite values for {sym}"
                )
            if qty == 0 or avg_entry <= 0 or curr_price <= 0:
                raise RuntimeError(
                    f"Alpaca position snapshot contains invalid quantity or prices for {sym}"
                )
            side_str = "BUY" if qty > 0 else "SELL"
            # The account endpoint has no order prices. Never invent protection.
            sl_price = tp_price = None

            open_positions.append({
                "symbol": sym,
                "side": side_str,
                "quantity": abs(qty),
                "entry_price": avg_entry,
                "current_price": curr_price,
                "unrealized_pnl": unrealized_pnl,
            })
            dashboard_positions.append({
                "symbol": sym,
                "side": side_str,
                "quantity": abs(qty),
                "entry_price": avg_entry,
                "stop_price": sl_price,
                "target_price": tp_price,
            })

        self._has_positions = bool(open_positions)
        self._position_snapshot = {normalize_symbol(p["symbol"]): p for p in open_positions}
        return account_cash, account_equity, buying_power, open_positions, dashboard_positions, locked_symbols

    def fetch_open_order_symbols(self) -> set[str]:
        req = GetOrdersRequest(status=QueryOrderStatus.OPEN)
        orders = self.trading_client.get_orders(req)
        symbols = set()
        for order in orders:
            symbol = order.get("symbol") if isinstance(order, dict) else getattr(order, "symbol", None)
            if (
                not isinstance(symbol, str)
                or not symbol
                or symbol != symbol.strip()
                or "/" in symbol
                or any(character.isspace() for character in symbol)
            ):
                raise RuntimeError(
                    "Alpaca returned an open order with a missing or invalid symbol; "
                    "new entries disabled until broker order state is verified"
                )
            normalized = normalize_symbol(symbol)
            if not normalized:
                raise RuntimeError(
                    "Alpaca returned an open order with an empty normalized symbol; "
                    "new entries disabled until broker order state is verified"
                )
            symbols.add(normalized)
        return symbols

    def submit_bracket_orders(
        self,
        top_new: list[tuple[str, float, Side | None, str, float, float, float]],
        locked_symbols: set[str],
        account_equity: float,
        settings: Settings,
        bar_time: datetime | None = None,
        processed_signals: set[tuple[str, datetime]] | None = None,
        locked_normalized: set[str] | None = None,
        open_exposure: float = 0.0,
    ) -> int:
        if locked_normalized is None:
            locked_normalized = {normalize_symbol(s) for s in locked_symbols}
        occupied_symbols = set(locked_normalized) | {normalize_symbol(s) for s in locked_symbols}
        active_untraded_slots = max(0, settings.max_open_positions - len(occupied_symbols))
        open_risk = len(occupied_symbols) * settings.risk_per_trade_pct * account_equity
        orders_sent = 0
        self.last_submit_failures = 0

        eligible = []
        for sym, sc, side_val, reason, curr_price, sl_price, tp_price in top_new[:active_untraded_slots]:
            norm_sym = normalize_symbol(sym)
            if norm_sym in locked_normalized:
                continue
            if bar_time is not None and processed_signals is not None and (norm_sym, bar_time) in processed_signals:
                continue
            if "/" in sym:
                self.logger.info(f"Skipping {sym}: unsupported slash symbol")
                continue
            if sc >= settings.min_candidate_score and sym not in locked_symbols and side_val is not None:
                eligible.append((sym, sc, side_val, reason, curr_price, sl_price, tp_price))

        free_capital = max(0.0, account_equity - open_exposure)

        valid_eligible = []
        for sym, sc, side_val, reason, curr_price, sl_price, tp_price in eligible:
            risk_per_share = abs(curr_price - sl_price)
            reward = abs(tp_price - curr_price)
            stop_pct = (risk_per_share / curr_price * 100) if curr_price > 0 else 0.0
            target_pct = (reward / curr_price * 100) if curr_price > 0 else 0.0
            rr = (reward / risk_per_share) if risk_per_share > 0 else 0.0

            if risk_per_share <= 0:
                self.logger.info(f"Skipping {sym}: risk per share <= 0")
                decision = "skipped_risk_per_share_non_positive"
                self.logger.info(f"Candidate {sym}: score={sc:.2f}, side={side_val}, entry=${curr_price:.2f}, stop=${sl_price:.2f}, target=${tp_price:.2f}, stop_pct={stop_pct:.2f}%, target_pct={target_pct:.2f}%, rr={rr:.2f}, notional_cap=$0.00, qty=0, gross=$0.00, cost=$0.00, decision={decision}")
                continue

            if settings.min_reward_risk > 0 and rr < settings.min_reward_risk:
                self.logger.info(f"Skipping {sym}: reward/risk {rr:.2f} below minimum {settings.min_reward_risk}")
                decision = "skipped_reward_risk"
                self.logger.info(f"Candidate {sym}: score={sc:.2f}, side={side_val}, entry=${curr_price:.2f}, stop=${sl_price:.2f}, target=${tp_price:.2f}, stop_pct={stop_pct:.2f}%, target_pct={target_pct:.2f}%, rr={rr:.2f}, notional_cap=$0.00, qty=0, gross=$0.00, cost=$0.00, decision={decision}")
                continue

            if settings.min_target_pct > 0 and target_pct < settings.min_target_pct:
                self.logger.info(f"Skipping {sym}: target {target_pct:.2f}% below minimum {settings.min_target_pct}%")
                decision = "skipped_target_pct"
                self.logger.info(f"Candidate {sym}: score={sc:.2f}, side={side_val}, entry=${curr_price:.2f}, stop=${sl_price:.2f}, target=${tp_price:.2f}, stop_pct={stop_pct:.2f}%, target_pct={target_pct:.2f}%, rr={rr:.2f}, notional_cap=$0.00, qty=0, gross=$0.00, cost=$0.00, decision={decision}")
                continue

            valid_eligible.append((sym, sc, side_val, reason, curr_price, sl_price, tp_price, risk_per_share, reward, stop_pct, target_pct, rr))

        for idx, (sym, sc, side_val, reason, curr_price, sl_price, tp_price, risk_per_share, reward, stop_pct, target_pct, rr) in enumerate(valid_eligible):
            norm_sym = normalize_symbol(sym)
            remaining = len(valid_eligible) - idx
            notional_cap = min(settings.max_single_position_pct * account_equity, free_capital / remaining if remaining > 0 else 0.0)

            if notional_cap < curr_price:
                self.logger.info(f"Skipping {sym}: allocation ${notional_cap:.2f} below one share (${curr_price:.2f})")
                decision = "skipped_allocation_below_one_share"
                self.logger.info(f"Candidate {sym}: score={sc:.2f}, side={side_val}, entry=${curr_price:.2f}, stop=${sl_price:.2f}, target=${tp_price:.2f}, stop_pct={stop_pct:.2f}%, target_pct={target_pct:.2f}%, rr={rr:.2f}, notional_cap=${notional_cap:.2f}, qty=0, gross=$0.00, cost=$0.00, decision={decision}")
                continue

            pos_pct = min(1.0, max(1e-9, notional_cap / account_equity))
            risk_engine = RiskEngine(
                risk_per_trade_pct=settings.risk_per_trade_pct,
                max_position_pct=pos_pct,
                max_portfolio_risk_pct=settings.max_portfolio_risk_pct,
                leverage=1.0,
            )

            try:
                if side_val is Side.BUY:
                    decision_obj = risk_engine.size_long(
                        available_capital=account_equity,
                        entry=curr_price,
                        stop=sl_price,
                        open_risk=open_risk,
                        active_candidates_count=5,
                        market_open=True,
                    )
                else:
                    decision_obj = risk_engine.size_short(
                        available_capital=account_equity,
                        entry=curr_price,
                        stop=sl_price,
                        open_risk=open_risk,
                        active_candidates_count=5,
                        market_open=True,
                    )

                if not decision_obj.approved:
                    self.logger.info(f"Skipping {sym}: RiskEngine rejected trade ({decision_obj.reason})")
                    decision = f"rejected_{decision_obj.reason}"
                    self.logger.info(f"Candidate {sym}: score={sc:.2f}, side={side_val}, entry=${curr_price:.2f}, stop=${sl_price:.2f}, target=${tp_price:.2f}, stop_pct={stop_pct:.2f}%, target_pct={target_pct:.2f}%, rr={rr:.2f}, notional_cap=${notional_cap:.2f}, qty=0, gross=$0.00, cost=$0.00, decision={decision}")
                    continue

                qty = int(decision_obj.quantity)
                if qty < 1:
                    self.logger.info(f"Skipping {sym}: whole share quantity ({qty}) < 1")
                    decision = "qty_below_one"
                    self.logger.info(f"Candidate {sym}: score={sc:.2f}, side={side_val}, entry=${curr_price:.2f}, stop=${sl_price:.2f}, target=${tp_price:.2f}, stop_pct={stop_pct:.2f}%, target_pct={target_pct:.2f}%, rr={rr:.2f}, notional_cap=${notional_cap:.2f}, qty={qty}, gross=$0.00, cost=$0.00, decision={decision}")
                    continue

                gross = qty * abs(tp_price - curr_price)
                cost = 2 * max(settings.commission_per_order_usd, settings.commission_per_share_usd * qty)
                min_multiple = settings.min_gross_to_cost_multiple

                if gross < min_multiple * cost:
                    self.logger.info(f"Skipping {sym}: expected gross ${gross:.2f} below {min_multiple} x round-trip commission ${cost:.2f}")
                    decision = "skipped_cost_gate"
                    self.logger.info(f"Candidate {sym}: score={sc:.2f}, side={side_val}, entry=${curr_price:.2f}, stop=${sl_price:.2f}, target=${tp_price:.2f}, stop_pct={stop_pct:.2f}%, target_pct={target_pct:.2f}%, rr={rr:.2f}, notional_cap=${notional_cap:.2f}, qty={qty}, gross=${gross:.2f}, cost=${cost:.2f}, decision={decision}")
                    continue

                decision = "submitted"
                self.logger.info(f"Candidate {sym}: score={sc:.2f}, side={side_val}, entry=${curr_price:.2f}, stop=${sl_price:.2f}, target=${tp_price:.2f}, stop_pct={stop_pct:.2f}%, target_pct={target_pct:.2f}%, rr={rr:.2f}, notional_cap=${notional_cap:.2f}, qty={qty}, gross=${gross:.2f}, cost=${cost:.2f}, decision={decision}")

                alpaca_side = OrderSide.BUY if side_val is Side.BUY else OrderSide.SELL
                order_req = MarketOrderRequest(
                    symbol=sym,
                    qty=qty,
                    side=alpaca_side,
                    time_in_force=TimeInForce.DAY,
                    order_class=OrderClass.BRACKET,
                    take_profit=TakeProfitRequest(limit_price=round(tp_price, 2)),
                    stop_loss=StopLossRequest(stop_price=round(sl_price, 2))
                )
                submitted_order = self.trading_client.submit_order(order_req)

                oc = getattr(submitted_order, 'order_class', None)
                oc_val = oc.value if hasattr(oc, 'value') else str(oc) if oc is not None else None
                oc_lower = oc_val.lower() if oc_val is not None else None
                legs = getattr(submitted_order, 'legs', None)

                self.logger.info(f"ORDER SUBMITTED (class={oc_val if oc is not None else 'unknown'}): {alpaca_side.value} {qty} shares of {sym} @ ~${curr_price:.2f} (SL: ${sl_price:.2f}, TP: ${tp_price:.2f}, Score: {sc:.2f})")

                if oc_lower is None or legs is None:
                    self.logger.warning("cannot verify order class")
                    open_risk += decision_obj.capital_at_risk
                    orders_sent += 1
                elif oc_lower == "bracket" and isinstance(legs, list) and len(legs) >= 2:
                    self.logger.info(f"ORDER CONFIRMED: {sym} id={getattr(submitted_order, 'id', 'unknown')} class=bracket legs={len(legs)}")
                    open_risk += decision_obj.capital_at_risk
                    orders_sent += 1
                else:
                    reason_msg = f"unprotected order: class={oc_val}, legs={len(legs) if isinstance(legs, list) else legs}"
                    self.logger.critical(f"UNPROTECTED ORDER {sym} id={getattr(submitted_order, 'id', 'unknown')} class={oc_val} legs={len(legs) if isinstance(legs, list) else 0}")
                    try:
                        if hasattr(submitted_order, 'id') and submitted_order.id:
                            self.trading_client.cancel_order_by_id(submitted_order.id)
                    except Exception as cancel_err:
                        self.logger.error(f"Failed to cancel unprotected order {sym}: {cancel_err}")
                    self.logger.critical(
                        f"Immediate symbol-wide close for {sym} was suppressed; "
                        "session cleanup will reconcile and liquidate only Money Mintter's verified filled quantity."
                    )
                    self.last_submit_failures += 1
                    if self.on_unprotected is not None:
                        try:
                            self.on_unprotected(reason_msg)
                        except Exception as cb_err:
                            self.logger.error(f"Error in on_unprotected callback: {cb_err}")

                if bar_time is not None and processed_signals is not None:
                    processed_signals.add((norm_sym, bar_time))

                free_capital = max(0.0, free_capital - qty * curr_price)

            except Exception as ord_err:
                self.last_submit_failures += 1
                self.logger.error(f"Failed to submit bracket order for {sym}: {ord_err}")

        return orders_sent

    def submit_ict_instructions(self, instructions, *args, **kwargs):
        instructions = tuple(instructions)
        if any(isinstance(i, TradePlan) for i in instructions) or "morning_capacity" in kwargs:
            raise ValueError("Use the paper trade-plan route")
        return self._submit_orders(instructions, *args, **kwargs)

    def submit_morning(self, plan: TradePlan, capacity: Capacity, settings, now):
        """Only for an explicitly armed, reconciled Alpaca paper supervisor."""
        client = self.trading_client
        started = time.monotonic()
        if (settings.trading_mode != "paper" or not isinstance(plan, TradePlan)
                or settings.alpaca_base_url.rstrip("/") != "https://paper-api.alpaca.markets"
                or getattr(client, "_sandbox", False) is not True
                or str(getattr(client, "_base_url", "")).rstrip("/") != settings.alpaca_base_url.rstrip("/")
                or settings.alpaca_realtime_feed != "sip" or settings.alpaca_historical_feed != "sip"
                or settings.alpaca_allow_historical_feed_fallback
                or self.order_journal is None or not self.order_journal_healthy
                or self.entry_cutoff is None or self.on_unprotected is None
                or not on_grid(plan.signal.at) or now.utcoffset() is None
                or plan.confirmed.utcoffset() is None or plan.side not in (Side.BUY, Side.SELL)
                or not plan.signal.at < plan.confirmed <= now < plan.signal.expires
                or plan.signal.key in self.order_journal.setup_states()):
            return 0
        account = client.get_account()
        if (account.status != AccountStatus.ACTIVE or account.account_blocked
                or account.trading_blocked or account.trade_suspended_by_user
                or not float(account.equity) >= capacity.equity
                or not float(account.buying_power) >= capacity.buying_power):
            return 0
        inventory = {normalize_symbol(p.symbol) for p in client.get_all_positions()}
        locked = inventory | self.fetch_open_order_symbols()
        if locked - capacity.occupied or normalize_symbol(plan.symbol) in locked:
            return 0
        clock = client.get_clock()
        now = max(now + timedelta(seconds=time.monotonic()-started), clock.timestamp)
        if (not clock.is_open or now >= min(clock.next_close, self.entry_cutoff, plan.signal.expires)
                or clock.timestamp < plan.confirmed):
            return 0
        return self._submit_orders([plan], set(capacity.occupied), capacity.equity, settings,
                                   execution_time_utc=now, morning_capacity=capacity)

    def _submit_orders(
        self,
        instructions: Sequence[ICTExecutionInstruction | TradePlan],
        locked_symbols: set[str],
        account_equity: float,
        settings: Settings,
        dedup_tracker: ICTDeduplicationTracker | None = None,
        bar_time: datetime | None = None,
        processed_signals: set[tuple[str, datetime]] | None = None,
        locked_normalized: set[str] | None = None,
        open_exposure: float = 0.0,
        buying_power: float | None = None,
        execution_time_utc: datetime | None = None,
        *, morning_capacity: Capacity | None = None,
    ) -> int:
        """Single IOC and verified OCO writer. Never apply ICT votes to a trade plan."""
        morning = morning_capacity is not None
        if morning and (len(instructions) != 1 or not isinstance(instructions[0], TradePlan)):
            raise ValueError("One paper allocation at a time")
        orders_sent = 0
        self.last_submit_failures = 0
        batch_start = time.monotonic()
        execution_now = execution_time_utc or datetime.now(timezone.utc)
        if execution_now.tzinfo is None or execution_now.utcoffset() is None:
            self.logger.error(
                "[Execution] Rejecting ICT instructions: execution time must be timezone-aware "
                "[REJECTED_INVALID_EXECUTION_TIME]"
            )
            return 0
        execution_now = execution_now.astimezone(timezone.utc)
        if (
            getattr(self, "order_journal", None) is not None
            and not getattr(self, "order_journal_healthy", True)
        ):
            self.logger.critical(
                "[Execution] New ICT entries disabled because the order journal is not healthy; "
                "existing position management remains available."
            )
            return 0
        if account_equity <= 0:
            self.logger.warning("[Execution] New entries disabled: account equity is not positive.")
            return 0

        journal = getattr(self, "order_journal", None)
        paper = getattr(settings, "trading_mode", None) == "paper"
        # Validate ownership, matched fills and protection even without a pause.
        if journal is not None:
            try:
                outcomes = journal.closed_trade_outcomes(require_reconciled=True)
                for outcome in outcomes:
                    realised_gross = float(outcome["realized_gross_pnl_usd"])
                    closed_at = outcome["closed_at"]
                    if (
                        not isfinite(realised_gross)
                        or not isinstance(closed_at, datetime)
                        or closed_at.tzinfo is None
                        or closed_at.utcoffset() is None
                    ):
                        raise ValueError("closed trade has invalid realised P&L or close timestamp")
            except Exception as exc:
                self.order_journal_healthy = False
                self.logger.critical(
                    f"[Risk] Could not reconcile closed trades from the lifecycle journal: "
                    f"{exc}. New entries are disabled."
                )
                return 0
            streak_size = settings.max_consecutive_losses
            recent = outcomes[-streak_size:]
            if not paper and settings.loss_streak_cooldown_minutes > 0 and len(recent) >= streak_size:
                # Use actual matched-fill gross P&L only. Estimated costs are useful
                # for admission/reporting, but are not realised trade outcomes.
                if all(float(outcome["realized_gross_pnl_usd"]) <= 0.0 for outcome in recent):
                    last_close = recent[-1]["closed_at"]
                    cooldown_until = last_close + timedelta(
                        minutes=settings.loss_streak_cooldown_minutes
                    )
                    remaining_seconds = (cooldown_until - execution_now).total_seconds()
                    if remaining_seconds > 0:
                        self.logger.critical(
                            f"[Risk] {streak_size} consecutive closed Money Mintter gross losses "
                            "(actual matched fills; per-trade fees are not attributed); "
                            f"entry cooldown active for {remaining_seconds / 60.0:.1f} more minutes "
                            f"(until {cooldown_until.isoformat()})."
                        )
                        return 0

        occupied_symbols = {normalize_symbol(symbol) for symbol in locked_symbols}
        if locked_normalized is not None:
            occupied_symbols.update(normalize_symbol(symbol) for symbol in locked_normalized)
        if dedup_tracker is not None:
            occupied_symbols.update(normalize_symbol(symbol) for symbol in dedup_tracker.pending_symbols)

        # Keep each symbol's instructions newest-first, then allocate open slots
        # to the strongest ICT setup. Stable ties retain the scanner's Layer 4 order.
        grouped_instructions: dict[str, list[ICTExecutionInstruction]] = {}
        for instruction in instructions:
            instruction_symbol = str(getattr(instruction, "symbol", "") or "").strip()
            group_key = normalize_symbol(instruction_symbol)
            grouped_instructions.setdefault(group_key, []).append(instruction)

        def _instruction_order_key(instruction: ICTExecutionInstruction) -> tuple[datetime, int]:
            signal_time = getattr(instruction, "timestamp", None)
            if (
                isinstance(signal_time, datetime)
                and signal_time.tzinfo is not None
                and signal_time.utcoffset() is not None
            ):
                timestamp_key = signal_time.astimezone(timezone.utc)
            else:
                timestamp_key = datetime.min.replace(tzinfo=timezone.utc)
            try:
                timestamp_ns_key = int(getattr(instruction, "timestamp_ns", 0) or 0)
            except (TypeError, ValueError):
                timestamp_ns_key = 0
            return timestamp_key, timestamp_ns_key

        def _priority_value(instruction: ICTExecutionInstruction, field_name: str) -> float:
            try:
                value = float(getattr(instruction, field_name, 0.0))
            except (TypeError, ValueError):
                return -1.0
            return value if isfinite(value) else -1.0

        # Newest first within a symbol. Cross-symbol priority is calculated
        # once quotes are subscribed, and again when occupied slots change.
        for group in grouped_instructions.values():
            group.sort(key=_instruction_order_key, reverse=True)

        max_positions = settings.max_open_positions
        slots_remaining = max(0, max_positions - len(occupied_symbols))
        if slots_remaining <= 0:
            self.logger.info(
                f"[Execution Capacity] occupied={len(occupied_symbols)}/{max_positions}; "
                "no new position slots available."
            )
            return 0

        # Unknown orders reserve a full unit. Only verified positions use actual stop risk.
        unit = settings.risk_per_trade_pct * account_equity
        open_risk = 0.0
        for symbol in occupied_symbols:
            position = getattr(self, "_position_snapshot", {}).get(symbol)
            verified = self.verified_positions.get(symbol)
            if not position or not verified or position["quantity"] != abs(verified[0]):
                open_risk += unit
                continue
            qty, stop = verified
            entry = position["entry_price"]
            slip = max(entry, stop) * settings.paper_slippage_bps / 10_000
            open_risk += abs(qty) * (abs(entry - stop) + slip)
        available_cash = max(0.0, account_equity - max(0.0, open_exposure))
        if buying_power is not None:
            available_cash = min(available_cash, max(0.0, buying_power))
        free_capital = available_cash

        self.logger.info(
            f"[Execution Capacity] positions_orders_pending={len(occupied_symbols)}/"
            f"{max_positions} free_slots={slots_remaining} "
            f"conservative_open_risk=${open_risk:.2f} available_capital=${free_capital:.2f}"
        )

        def zone_key(inst):
            event = getattr(inst, "sweep_ns", 0)
            return f"{inst.zone_type}:{event}" if event else inst.zone_type

        def admission_score(item):
            return opportunity.paper_score(item) if paper else float(item.score)

        eligible: list[ICTExecutionInstruction] = []
        for inst in (item for group in grouped_instructions.values() for item in group):
            signal_time = getattr(inst, "timestamp", None)
            if (
                not isinstance(signal_time, datetime)
                or signal_time.tzinfo is None
                or signal_time.utcoffset() is None
            ):
                self.logger.info(
                    f"Skipping {getattr(inst, 'symbol', 'UNKNOWN')}: ICT signal timestamp is "
                    "missing, malformed, or timezone-naive "
                    "[REJECTED_INVALID_ICT_SIGNAL_TIMESTAMP]"
                )
                continue
            signal_age_seconds = (
                execution_now - signal_time.astimezone(timezone.utc)
            ).total_seconds()
            if signal_age_seconds < 0:
                self.logger.info(
                    f"Skipping {getattr(inst, 'symbol', 'UNKNOWN')}: ICT signal timestamp is "
                    f"{abs(signal_age_seconds):.2f}s in the future "
                    "[REJECTED_FUTURE_ICT_SIGNAL_TIMESTAMP]"
                )
                continue
            if signal_age_seconds >= MAX_ICT_SIGNAL_AGE_SECONDS:
                self.logger.info(
                    f"Skipping {getattr(inst, 'symbol', 'UNKNOWN')}: ICT signal age "
                    f"{signal_age_seconds:.2f}s reaches the "
                    f"{MAX_ICT_SIGNAL_AGE_SECONDS:.0f}s expiry "
                    "[REJECTED_EXPIRED_ICT_SIGNAL]"
                )
                continue

            sym = str(inst.symbol).strip()
            norm_sym = normalize_symbol(sym)
            if not norm_sym or "/" in sym:
                self.logger.info(f"Skipping {sym}: unsupported or empty symbol")
                continue
            if norm_sym in occupied_symbols or (sym, getattr(inst, "sweep_ns", 0)) in self.filled_sweeps:
                continue
            if bar_time is not None and processed_signals is not None and (norm_sym, bar_time) in processed_signals:
                continue
            if getattr(inst, "is_diagnostic", False):
                self.logger.info(f"Skipping {sym}: diagnostic-only ICT instruction")
                continue

            if morning:
                eligible.append(inst)
                continue
            try:
                signal_score = float(getattr(inst, "score"))
            except (AttributeError, TypeError, ValueError):
                signal_score = float("nan")
            if not isfinite(signal_score) or not 1.0 <= signal_score <= 8.0:
                self.logger.info(
                    f"Skipping {sym}: invalid ICT signal score={signal_score!r} "
                    "[REJECTED_INVALID_ICT_SIGNAL_SCORE]"
                )
                continue
            signal_score = admission_score(inst)
            if paper and getattr(inst, "context", ()):
                wait = opportunity.paper_wait(inst)
                self.logger.info("[ICT admission] %s signal=%s raw=%s effective=%s wait=%s",
                                 sym, inst.timestamp, inst.score, signal_score, wait or "none")
                if wait:
                    continue
            if signal_score < settings.min_ict_signal_score:
                self.logger.info(
                    f"Skipping {sym}: ICT signal score={signal_score:.2f} "
                    f"below configured minimum={settings.min_ict_signal_score} "
                    "[REJECTED_LOW_ICT_SIGNAL_SCORE]"
                )
                continue

            side_str = "bull" if inst.side is Side.BUY else "bear"
            if dedup_tracker is not None and (
                dedup_tracker.is_executed(sym, side_str, zone_key(inst), inst.zone_top, inst.zone_bot)
                or dedup_tracker.is_pending(sym, side_str, zone_key(inst), inst.zone_top, inst.zone_bot)
            ):
                continue

            risk_per_share = abs(inst.entry_price - inst.stop_price)
            if risk_per_share <= 0:
                self.logger.info(f"Skipping {sym}: risk per share <= 0")
                continue

            eligible.append(inst)

        if self.quote_stream is not None and eligible:
            try:
                self.quote_stream.subscribe(inst.symbol for inst in eligible)
            except Exception as exc:
                self.logger.warning("[SIP Quote Stream] Subscription failed: %s", exc)
                if not isinstance(self.quote_stream, SIPQuoteStream) or self.quote_stream.snapshot_client is None:
                    return 0

        attempted_symbols: set[str] = set()
        halt_batch = False

        def entry_allowed(instruction):
            signal_time = instruction.timestamp
            now = execution_now + timedelta(seconds=time.monotonic() - batch_start)
            if paper and isinstance(self.quote_stream, SIPQuoteStream):
                bounds = self.quote_stream.broker_age_bounds(signal_time)
                if bounds is not None:
                    if bounds[0] < 0:
                        return False
                    # A slow system clock must not buy an extra minute to enter.
                    now = max(now, signal_time + timedelta(seconds=bounds[1]))
            checked = getattr(instruction, "checked_through", None)
            if checked is not None and now >= checked + timedelta(minutes=1):
                return False  # A further 1m close must be checked for invalidation.
            if morning and now >= instruction.signal.expires:
                return False
            cutoff = self.entry_cutoff
            return (0 <= (now - signal_time).total_seconds() < MAX_ICT_SIGNAL_AGE_SECONDS
                    and (cutoff is None or now < cutoff))

        while eligible:
            # Recompute overlap after every successful in-batch reservation.
            # Only compare each symbol's newest surviving instruction.
            fronts = {}
            for index, candidate in enumerate(eligible):
                fronts.setdefault(normalize_symbol(candidate.symbol), index)
            best = 0 if morning else max(fronts.values(), key=lambda i: (
                admission_score(eligible[i]) + opportunity.priority(eligible[i], occupied_symbols),
                _priority_value(eligible[i], "layer4_score"),
            ))
            inst = eligible.pop(best)
            if halt_batch:
                break
            if slots_remaining <= 0:
                break

            sym = inst.symbol
            norm_sym = normalize_symbol(sym)
            if norm_sym in attempted_symbols:
                self.logger.info("[ICT decision] %s duplicate in batch", sym)
                continue
            signal_entry_price = float(inst.entry_price)
            side_val = inst.side
            if morning:
                try:
                    if self.trading_client.get_asset(sym).tradable is not True:
                        return 0
                except Exception:
                    self.logger.warning("Cannot establish current eligibility for %s",sym)
                    return 0
            if side_val is Side.SELL:
                try:
                    asset = self.trading_client.get_asset(sym)
                    account = self.trading_client.get_account()
                    if (asset.tradable is not True or asset.shortable is not True
                            or asset.easy_to_borrow is not True or account.shorting_enabled is not True):
                        self.logger.info("Skipping %s: short or borrow unavailable", sym)
                        continue
                except Exception as exc:
                    self.logger.warning("Skipping %s: short eligibility unknown: %s", sym, exc)
                    continue
            execution_quote = self._get_execution_quote(
                sym,
                side_val,
                signal_entry_price,
                settings,
            )
            if execution_quote is None:
                continue
            executable_price, quote_bid, quote_ask = execution_quote

            # Recalculate geometry and R/R from the side-aware executable quote,
            # using the same two-decimal prices that will be sent to the broker.
            curr_price = tick(executable_price, inst.signal.sign) if morning else round(executable_price, 2)
            sl_price = float(Decimal(str(inst.stop_price)).quantize(
                Decimal("0.01"), rounding=ROUND_DOWN if side_val is Side.BUY else ROUND_UP
            ))
            tp_price = round(float(inst.target_price), 2)
            if side_val is Side.BUY:
                valid_geometry = sl_price < curr_price < tp_price
            else:
                valid_geometry = tp_price < curr_price < sl_price
            if not valid_geometry:
                self.logger.info(
                    f"Skipping {sym}: invalid directional bracket geometry after quote "
                    f"(side={side_val}, entry={curr_price:.2f}, stop={sl_price:.2f}, "
                    f"target={tp_price:.2f}) [REJECTED_EXECUTION_BRACKET_GEOMETRY]"
                )
                continue

            # Alpaca requires a short bracket's protective buy stop to be at
            # least $0.01 above the current market price. Use the fresh SIP ask
            # as a conservative quote-side reference. Do not move the ICT stop:
            # reject this candidate before journaling or submitting an order.
            if side_val is Side.BUY and Decimal(str(sl_price)) > Decimal(str(quote_bid)) - Decimal("0.01"):
                self.logger.info("Skipping %s: long stop must be at least one cent below bid", sym)
                continue
            if side_val is Side.SELL:
                minimum_short_stop = Decimal(str(quote_ask)) + Decimal("0.01")
                if Decimal(str(sl_price)) < minimum_short_stop:
                    self.logger.info(
                        f"Skipping {sym}: short protective stop=${sl_price:.2f} must be "
                        f"at least ${minimum_short_stop:.2f} (one cent above fresh "
                        f"SIP ask=${quote_ask:.2f}) [REJECTED_SHORT_STOP_PRICE_DISTANCE]"
                    )
                    continue

            risk_per_share = abs(curr_price - sl_price)
            reward = abs(tp_price - curr_price)
            rr = reward / risk_per_share if risk_per_share > 0 else 0.0
            metrics = {}
            alternatives = []
            if not morning and getattr(inst, "context", ()) and risk_per_share > 0:
                remaining = getattr(self, "flatten_at", None) or execution_now.astimezone(ZoneInfo("America/New_York")).replace(
                    hour=16, minute=0, second=0, microsecond=0)
                minutes = (remaining - execution_now).total_seconds()/60
                # Paper keeps an admissible structural plan through sizing and
                # fill validation. Optional exits compete only after a valid fill.
                original = inst
                spread = quote_ask - quote_bid
                metrics, wait_reason = opportunity.assess(
                    original, curr_price, sl_price, tp_price, spread, minutes)
                if not paper or wait_reason:
                    # Keep the original live policy. In paper mode VWAP can still
                    # rescue an excessively distant plan, subject to every check.
                    revised = opportunity.profit_objective(original, curr_price, tp_price, minutes)
                    if revised != tp_price:
                        self.logger.info("[ICT target] %s structure=%.2f session_vwap=%.2f",
                                         sym, tp_price, revised)
                        tp_price = revised
                        reward = abs(tp_price-curr_price)
                        rr = reward/risk_per_share
                        inst = replace(original, target_source="session_vwap", target_price=revised,
                                       reward_risk=rr)
                        metrics, wait_reason = opportunity.assess(
                            original, curr_price, sl_price, tp_price, spread, minutes)
                if paper:
                    alternatives = [
                        (source, level) for source, level in
                        opportunity.nearer_targets(inst, curr_price, tp_price, minutes)
                        if clears_reward_floor(curr_price, sl_price, level,
                                               settings.min_reward_risk, settings.min_target_pct)
                    ]
                    metrics["nearer_targets"] = alternatives
                metrics.update(original_target=original.target_price, original_rr=original.reward_risk,
                               admission_score=admission_score(original))
                self.logger.info(
                    "[ICT quote decision] %s signal=%s side=%s entry=%.4f stop=%.2f target=%.2f "
                    "score=%s confirmations=%s metrics=%s wait=%s",
                    sym, inst.timestamp, side_val, curr_price, sl_price, tp_price, inst.score,
                    inst.confirmations, metrics, wait_reason or "none")
                if wait_reason:
                    continue
            if not clears_reward_floor(curr_price, sl_price, tp_price, settings.min_reward_risk,
                                       settings.min_target_pct):
                self.logger.info(
                    f"Skipping {sym}: executable reward/risk={rr:.3f} below 1.10 or configured floor "
                    "[REJECTED_EXECUTION_MIN_RR]"
                )
                continue

            configured_position_cap_pct = min(
                settings.max_position_pct,
                settings.max_single_position_pct,
            )
            notional_cap = min(
                configured_position_cap_pct * account_equity,
                free_capital if morning else free_capital / slots_remaining,
            )
            if curr_price <= 0 or notional_cap < curr_price:
                self.logger.info(
                    f"Skipping {sym}: allocation ${notional_cap:.2f} below one share "
                    f"or invalid entry price (${curr_price:.2f})"
                )
                continue

            pos_pct = min(1.0, max(1e-9, notional_cap / account_equity))
            risk_engine = RiskEngine(
                risk_per_trade_pct=settings.risk_per_trade_pct,
                max_position_pct=pos_pct,
                max_portfolio_risk_pct=settings.max_portfolio_risk_pct,
                leverage=1.0,
            )

            decision_obj = None
            submission_attempted = False
            acknowledged = False
            client_order_id: str | None = None
            try:
                if morning:
                    stop_slippage_buffer = max(curr_price, sl_price) * settings.paper_slippage_bps / 10_000.0
                    decision_obj = allocate(inst, curr_price, quote_ask-quote_bid, morning_capacity, settings)
                elif side_val is Side.BUY:
                    stop_slippage_buffer = max(curr_price, sl_price) * settings.paper_slippage_bps / 10_000.0
                    decision_obj = risk_engine.size_long(
                        available_capital=account_equity,
                        entry=curr_price,
                        stop=sl_price - stop_slippage_buffer,
                        open_risk=open_risk,
                        active_candidates_count=5,
                        market_open=True,
                    )
                else:
                    stop_slippage_buffer = max(curr_price, sl_price) * settings.paper_slippage_bps / 10_000.0
                    decision_obj = risk_engine.size_short(
                        available_capital=account_equity,
                        entry=curr_price,
                        stop=sl_price + stop_slippage_buffer,
                        open_risk=open_risk,
                        active_candidates_count=5,
                        market_open=True,
                    )

                if not decision_obj.approved:
                    self.logger.info(
                        f"Skipping {sym}: RiskEngine rejected trade ({decision_obj.reason}); "
                        "candidate slot remains available for the next symbol."
                    )
                    continue

                # Avoid crossing a whole-share boundary via fractional rounding.
                qty = min(int(decision_obj.quantity), int(notional_cap / curr_price),
                          int((account_equity * settings.risk_per_trade_pct) /
                              (risk_per_share + stop_slippage_buffer)))
                if qty < 1:
                    self.logger.info(
                        f"Skipping {sym}: whole-share quantity ({qty}) < 1; "
                        "candidate slot remains available."
                    )
                    continue

                gross_target_profit = qty * reward
                round_trip_commission = 2 * max(
                    settings.commission_per_order_usd,
                    settings.commission_per_share_usd * qty,
                )
                expected_exit_spread_per_share = max(0.0, quote_ask - quote_bid) / 2.0
                expected_exit_slippage_per_share = (
                    max(tp_price, sl_price) * settings.paper_slippage_bps / 10_000.0
                )
                expected_round_trip_cost = route_cost(
                    settings, qty, max(tp_price, sl_price), quote_ask - quote_bid
                )
                stress_rr = (gross_target_profit-expected_round_trip_cost) / (
                    qty*risk_per_share+expected_round_trip_cost)
                self.logger.info("[ICT economics] %s qty=%d gross=%.3f estimated_cost=%.3f stressed_RR=%.3f",
                                 sym, qty, gross_target_profit, expected_round_trip_cost, stress_rr)
                minimum_gross_profit = (
                    settings.min_gross_to_cost_multiple * expected_round_trip_cost
                )
                if gross_target_profit < minimum_gross_profit:
                    self.logger.info(
                        f"Skipping {sym}: expected gross target profit "
                        f"${gross_target_profit:.2f} below "
                        f"{settings.min_gross_to_cost_multiple:.2f}x estimated round-trip cost "
                        f"${expected_round_trip_cost:.2f} (commission=${round_trip_commission:.2f}, "
                        f"exit_spread=${qty * expected_exit_spread_per_share:.2f}, "
                        f"exit_slippage=${qty * expected_exit_slippage_per_share:.2f}); "
                        "candidate slot remains available for the next symbol. "
                        "[REJECTED_EXECUTION_COST_GATE]"
                    )
                    continue

                self.logger.info(
                    f"[Execution Cost Gate] {sym} qty={qty} "
                    f"gross_target_profit=${gross_target_profit:.2f} "
                    f"estimated_round_trip_cost=${expected_round_trip_cost:.2f} "
                    f"(commission=${round_trip_commission:.2f}, "
                    f"exit_spread=${qty * expected_exit_spread_per_share:.2f}, "
                    f"exit_slippage=${qty * expected_exit_slippage_per_share:.2f}) "
                    f"required_multiple={settings.min_gross_to_cost_multiple:.2f}"
                )

                alpaca_side = OrderSide.BUY if side_val is Side.BUY else OrderSide.SELL
                if not entry_allowed(inst):
                    self.logger.info("Skipping %s after quote wait: signal expired or cutoff reached", sym)
                    continue
                client_order_id = f"mm-ict-{uuid4().hex}"
                if self.order_journal is not None:
                    try:
                        attribution = (dict(strategy=VERSION, plan_version=1,
                                            setup_id=inst.signal.key, pattern=inst.signal.pattern.value,
                                            observed_at=inst.signal.at.isoformat(),
                                            stop_source=inst.invalidation_source, extension=inst.extension)
                                       if morning else dict(strategy="ict_v106", ict_score=inst.score,
                                            confirmations=list(getattr(inst, "confirmations", ())),
                                            sweep_ns=getattr(inst, "sweep_ns", 0),
                                            zone_type=inst.zone_type, zone_top=inst.zone_top,
                                            zone_bot=inst.zone_bot))
                        self.order_journal.append(
                            "entry_intent",
                            client_order_id=client_order_id,
                            symbol=sym,
                            **attribution,
                            side=str(side_val.value if hasattr(side_val, "value") else side_val),
                            quantity=qty,
                            signal_timestamp=inst.timestamp.isoformat(),
                            signal_timestamp_ns=inst.timestamp_ns,
                            execution_metrics=metrics,
                            context=dict(getattr(inst, "context", ())),
                            signal_entry_price=signal_entry_price,
                            executable_reference_price=curr_price,
                            estimated_round_trip_cost_per_share_usd=(
                                expected_round_trip_cost / max(float(qty), 1.0)
                            ),
                            estimated_commission_per_order_usd=settings.commission_per_order_usd,
                            estimated_commission_per_share_usd=settings.commission_per_share_usd,
                            estimated_exit_spread_per_share_usd=expected_exit_spread_per_share,
                            estimated_exit_slippage_per_share_usd=expected_exit_slippage_per_share,
                            estimated_cost_model={
                                "entry_spread_double_counted": False,
                                "exit_spread_basis": "half_current_nbbo_spread",
                                "exit_slippage_bps": settings.paper_slippage_bps,
                            },
                            stop_price=sl_price,
                            target_price=tp_price,
                            target_source=getattr(inst, "target_source", ""),
                            reward_risk=rr if morning else getattr(inst, "reward_risk", 0.0),
                        )
                    except Exception as journal_exc:
                        self.order_journal_healthy = False
                        self.logger.critical(
                            f"[Order Journal] Refusing new {sym} entry because intent could not be persisted: "
                            f"{journal_exc}; remaining new entries in this cycle are blocked."
                        )
                        return orders_sent

                # A marketable limit IOC entry prevents an unfilled remainder from
                # resting in the market. Protective OCO exits are submitted only
                # after the broker confirms the terminal filled quantity. This is
                # intentional: Alpaca bracket child orders do not activate until
                # the entire parent entry is filled.
                limit_rounding = ROUND_UP if side_val is Side.BUY else ROUND_DOWN
                entry_limit_price = float(
                    Decimal(str(curr_price)).quantize(
                        Decimal("0.01"),
                        rounding=limit_rounding,
                    )
                )
                order_req = LimitOrderRequest(
                    symbol=sym,
                    qty=qty,
                    side=alpaca_side,
                    type=OrderType.LIMIT,
                    time_in_force=TimeInForce.IOC,
                    limit_price=entry_limit_price,
                    client_order_id=client_order_id,
                )
                side_str = "bull" if side_val is Side.BUY else "bear"
                if dedup_tracker is not None:
                    dedup_tracker.mark_pending(sym, side_str, zone_key(inst), inst.zone_top, inst.zone_bot)

                if not entry_allowed(inst):
                    if dedup_tracker is not None:
                        dedup_tracker.clear_pending(sym, side_str, zone_key(inst), inst.zone_top, inst.zone_bot)
                    if journal is not None:
                        journal.append("entry_submission_aborted", client_order_id=client_order_id,
                                       symbol=sym, reason="expired_or_cutoff")
                    continue
                if morning:
                    # Never send a stale journaled limit after a slow write.
                    fresh = self._get_execution_quote(sym, side_val, signal_entry_price, settings)
                    if not fresh or fresh != execution_quote or not entry_allowed(inst):
                        journal.append("entry_submission_aborted", client_order_id=client_order_id,
                                       symbol=sym, reason="quote_changed_or_late")
                        return 0
                attempted_symbols.add(norm_sym)
                submission_attempted = True
                reserve_slot = False
                reservation_qty = float(qty)
                reservation_price = curr_price
                reservation_risk = qty * (risk_per_share + stop_slippage_buffer)

                submitted_order = self.trading_client.submit_order(order_req)
                acknowledged = True
                entry_order_id = getattr(submitted_order, "id", None)

                terminal_statuses = {"filled", "canceled", "expired", "rejected", "done_for_day"}

                def _status_value(order: Any) -> str:
                    raw_status = getattr(order, "status", None)
                    raw_value = getattr(raw_status, "value", raw_status)
                    return str(raw_value).lower().rsplit(".", 1)[-1]

                def _wait_for_ioc_terminal(order: Any) -> tuple[Any, bool]:
                    current_order = order
                    if _status_value(current_order) in terminal_statuses:
                        return current_order, True

                    if not entry_order_id or not hasattr(self.trading_client, "get_order_by_id"):
                        return current_order, False

                    # IOC orders should resolve promptly. Poll the broker rather
                    # than treating the initial acknowledgement as a final fill.
                    deadline = time.monotonic() + 1.5
                    while time.monotonic() < deadline:
                        try:
                            current_order = self.trading_client.get_order_by_id(entry_order_id)
                        except Exception as query_error:
                            self.logger.warning(
                                f"[Execution] IOC status query pending for {sym}: {query_error}"
                            )
                        if _status_value(current_order) in terminal_statuses:
                            return current_order, True
                        time.sleep(0.10)

                    # If the broker has not finalized the IOC, explicitly cancel
                    # and require a terminal broker state before protecting a
                    # potentially partial fill.
                    try:
                        self.trading_client.cancel_order_by_id(entry_order_id)
                    except Exception as cancel_error:
                        self.logger.warning(
                            f"[Execution] IOC cancellation request for {sym} was uncertain: {cancel_error}"
                        )

                    deadline = time.monotonic() + 1.5
                    while time.monotonic() < deadline:
                        try:
                            current_order = self.trading_client.get_order_by_id(entry_order_id)
                        except Exception as query_error:
                            self.logger.warning(
                                f"[Execution] IOC final status query pending for {sym}: {query_error}"
                            )
                        if _status_value(current_order) in terminal_statuses:
                            return current_order, True
                        time.sleep(0.10)
                    return current_order, False

                def _append_unprotected(reason: str) -> None:
                    nonlocal halt_batch
                    halt_batch = True
                    self.last_submit_failures += 1
                    self.logger.critical(
                        f"[UNPROTECTED POSITION] {sym}: {reason}. "
                        "Position capacity remains reserved pending broker reconciliation."
                    )
                    if self.on_unprotected is not None:
                        try:
                            self.on_unprotected(reason)
                        except Exception as callback_error:
                            self.logger.error(
                                f"Error in on_unprotected callback for {sym}: {callback_error}"
                            )

                def _emergency_flatten_filled(
                    filled_quantity: float,
                    reason: str,
                    *,
                    verify_flat: bool = False,
                ) -> bool:
                    close_side = (
                        OrderSide.SELL if alpaca_side is OrderSide.BUY else OrderSide.BUY
                    )
                    try:
                        emergency_client_order_id = f"mm-ict-emergency-{uuid4().hex[:20]}"
                        emergency_request = MarketOrderRequest(
                            symbol=sym,
                            qty=filled_quantity,
                            side=close_side,
                            time_in_force=TimeInForce.DAY,
                            client_order_id=emergency_client_order_id,
                        )
                        emergency_order = self.trading_client.submit_order(emergency_request)
                        self.logger.critical(
                            f"[Emergency Flatten] {sym} filled_qty={filled_quantity} "
                            f"close_order_id={getattr(emergency_order, 'id', 'unknown')} "
                            f"reason={reason}"
                        )
                        if self.order_journal is not None:
                            self.order_journal.append(
                                "unprotected_position_emergency_flatten_submitted",
                                client_order_id=emergency_client_order_id,
                                symbol=sym,
                                entry_order_id=entry_order_id,
                                filled_qty=filled_quantity,
                                reason=reason,
                                emergency_close_order=snapshot_order(
                                    emergency_order,
                                    role_hint="emergency_cleanup",
                                    client_order_id=emergency_client_order_id,
                                ),
                            )
                        if verify_flat:
                            # Only a proven local exit may avoid account-wide escalation.
                            oid = _broker_order_field(emergency_order, "id")
                            if not oid:
                                return False
                            for attempt in range(5):
                                result = self.trading_client.get_order_by_id(oid)
                                if (str(_broker_order_field(result, "id")) == str(oid)
                                        and _broker_order_text(result, "symbol").upper() == sym
                                        and _broker_order_text(result, "side") == close_side.value
                                        and _broker_order_text(result, "status") == "filled"
                                        and _broker_order_price_matches(result, "filled_qty", filled_quantity)):
                                    inventory = self._broker_inventory()
                                    if (inventory is not None and sym not in inventory
                                            and norm_sym not in self.fetch_open_order_symbols()):
                                        return True
                                if attempt < 4:
                                    time.sleep(.10)
                            return False
                        return True
                    except Exception as emergency_error:
                        self.logger.critical(
                            f"[Emergency Flatten Failed] {sym} filled_qty={filled_quantity}: "
                            f"{emergency_error}"
                        )
                        return False

                side_text = "buy" if alpaca_side is OrderSide.BUY else "sell"
                self.logger.info(
                    f"[Execution] Marketable limit IOC submitted: {side_text} {qty} {sym} "
                    f"limit={entry_limit_price:.2f} reference={curr_price:.2f} "
                    f"bid={quote_bid:.2f} ask={quote_ask:.2f}"
                )

                final_entry_order, entry_terminal = _wait_for_ioc_terminal(submitted_order)
                entry_status = _status_value(final_entry_order)
                try:
                    filled_quantity = float(getattr(final_entry_order, "filled_qty", 0) or 0)
                except (TypeError, ValueError):
                    filled_quantity = float("nan")
                try:
                    fill_average_price = float(
                        getattr(final_entry_order, "filled_avg_price", None)
                    )
                except (TypeError, ValueError):
                    fill_average_price = float("nan")

                if self.order_journal is not None:
                    self.order_journal.append(
                        "entry_order_finalized" if entry_terminal else "entry_order_status_uncertain",
                        client_order_id=client_order_id,
                        symbol=sym,
                        entry_order=snapshot_order(
                            final_entry_order,
                            role_hint="entry",
                            client_order_id=client_order_id,
                        ),
                        status=entry_status,
                        filled_qty=filled_quantity if isfinite(filled_quantity) else None,
                        filled_avg_price=fill_average_price if isfinite(fill_average_price) else None,
                        terminal=entry_terminal,
                    )

                if filled_quantity > 0 and getattr(inst, "sweep_ns", 0):
                    self.filled_sweeps.add((sym, inst.sweep_ns))

                if not entry_terminal:
                    reason_msg = (
                        f"IOC entry status remains non-terminal for {sym} "
                        f"order_id={entry_order_id}; cancellation/fill state is unresolved"
                    )
                    self.logger.critical(reason_msg)
                    _append_unprotected(reason_msg)
                    reserve_slot = True
                elif not isfinite(filled_quantity) or filled_quantity < 0 or filled_quantity > qty:
                    reason_msg = (
                        f"IOC entry returned an invalid filled quantity for {sym}: "
                        f"{getattr(final_entry_order, 'filled_qty', None)!r}"
                    )
                    _append_unprotected(reason_msg)
                    reserve_slot = True
                elif filled_quantity <= 0:
                    self.logger.info(
                        f"[Execution] No IOC fill for {sym}; status={entry_status}. "
                        "No slot or risk is consumed."
                    )
                    if self.order_journal is not None:
                        self.order_journal.append(
                            "entry_order_unfilled",
                            client_order_id=client_order_id,
                            symbol=sym,
                            status=entry_status,
                            requested_qty=qty,
                        )
                    if dedup_tracker is not None:
                        dedup_tracker.clear_pending(
                            sym, side_str, zone_key(inst), inst.zone_top, inst.zone_bot
                        )
                    continue
                elif not isfinite(fill_average_price) or fill_average_price <= 0:
                    reason_msg = (
                        f"IOC entry for {sym} filled {filled_quantity} shares without a valid "
                        "filled average price"
                    )
                    _emergency_flatten_filled(filled_quantity, reason_msg)
                    _append_unprotected(reason_msg)
                    reserve_slot = True
                    reservation_qty = filled_quantity
                else:
                    # Re-check the actual fill, not just the quote-side estimate.
                    # A partial fill is protected for exactly its broker-reported qty.
                    if alpaca_side is OrderSide.BUY:
                        geometry_valid = sl_price < fill_average_price < tp_price
                        risk_per_share = fill_average_price - sl_price
                        reward_per_share = tp_price - fill_average_price
                        fill_within_limit = fill_average_price <= entry_limit_price + 1e-8
                    else:
                        geometry_valid = tp_price < fill_average_price < sl_price
                        risk_per_share = sl_price - fill_average_price
                        reward_per_share = fill_average_price - tp_price
                        fill_within_limit = fill_average_price >= entry_limit_price - 1e-8

                    actual_reward_risk = (
                        reward_per_share / risk_per_share
                        if geometry_valid and risk_per_share > 0
                        else float("nan")
                    )
                    actual_round_trip_commission = 2.0 * max(
                        settings.commission_per_order_usd,
                        settings.commission_per_share_usd * filled_quantity,
                    )
                    actual_exit_spread_cost = (
                        filled_quantity * max(0.0, quote_ask - quote_bid) / 2.0
                    )
                    actual_exit_slippage_cost = (
                        filled_quantity * max(tp_price, sl_price)
                        * settings.paper_slippage_bps / 10_000.0
                    )
                    actual_round_trip_cost = route_cost(
                        settings, filled_quantity, max(tp_price, sl_price), quote_ask - quote_bid
                    )
                    actual_gross_reward = filled_quantity * reward_per_share if geometry_valid else 0.0
                    cost_gate_passed = (
                        settings.min_gross_to_cost_multiple <= 0
                        or actual_gross_reward
                        >= actual_round_trip_cost * settings.min_gross_to_cost_multiple
                    )

                    invalid_fill_reason = None
                    if morning and not filled_quantity.is_integer():
                        invalid_fill_reason = "Unexpected fractional IOC fill"
                    elif not fill_within_limit:
                        invalid_fill_reason = (
                            f"average fill {fill_average_price:.4f} exceeded the marketable limit "
                            f"{entry_limit_price:.2f}"
                        )
                    elif (not geometry_valid or not isfinite(actual_reward_risk)
                          or not clears_reward_floor(fill_average_price, sl_price, tp_price,
                                                     settings.min_reward_risk, settings.min_target_pct)):
                        invalid_fill_reason = (
                            f"actual fill geometry/RR invalid: entry={fill_average_price:.4f}, "
                            f"stop={sl_price:.2f}, target={tp_price:.2f}, "
                            f"RR={actual_reward_risk!r}"
                        )
                    elif not cost_gate_passed:
                        invalid_fill_reason = (
                            f"actual partial-fill net reward failed cost gate: "
                            f"gross={actual_gross_reward:.4f}, "
                            f"estimated_round_trip_cost={actual_round_trip_cost:.4f} "
                            f"(commission={actual_round_trip_commission:.4f}, "
                            f"exit_spread={actual_exit_spread_cost:.4f}, "
                            f"exit_slippage={actual_exit_slippage_cost:.4f})"
                        )

                    if invalid_fill_reason is not None:
                        economic_exit = (fill_within_limit and geometry_valid and not cost_gate_passed
                                         and filled_quantity < qty and clears_reward_floor(
                                             fill_average_price, sl_price, tp_price,
                                             settings.min_reward_risk, settings.min_target_pct))
                        cleaned = _emergency_flatten_filled(
                            filled_quantity, invalid_fill_reason, verify_flat=economic_exit
                        )
                        if economic_exit and cleaned:
                            if dedup_tracker is not None:
                                dedup_tracker.mark_executed(
                                    sym, side_str, zone_key(inst), inst.zone_top, inst.zone_bot
                                )
                            self.logger.warning("Uneconomic partial fill closed and verified flat for %s", sym)
                            # Refresh cash, losses and inventory on the next cycle.
                            break
                        _append_unprotected(
                            f"Filled quantity was emergency-flattened or remains under reconciliation: "
                            f"{invalid_fill_reason}"
                        )
                        reserve_slot = True
                        reservation_qty = filled_quantity
                        reservation_price = fill_average_price
                        reservation_risk = decision_obj.capital_at_risk * min(
                            1.0, filled_quantity / max(float(qty), 1.0)
                        )
                    else:
                        # The original objective already passed all checks. Only
                        # shorten it if the actual fill supports the alternative.
                        # The original max(target, stop) bounds slippage for both
                        # sides, so a closer level cannot increase modeled costs.
                        for source, level in alternatives:
                            if not clears_reward_floor(fill_average_price, sl_price, level,
                                                       settings.min_reward_risk, settings.min_target_pct):
                                continue
                            gross = filled_quantity * abs(level-fill_average_price)
                            if gross < settings.min_gross_to_cost_multiple * actual_round_trip_cost:
                                continue
                            tp_price = level
                            actual_reward_risk = abs(level-fill_average_price)/risk_per_share
                            inst = replace(inst, target_source=source, target_price=level,
                                           reward_risk=actual_reward_risk)
                            break
                        exit_side = (
                            OrderSide.SELL if alpaca_side is OrderSide.BUY else OrderSide.BUY
                        )
                        oco_client_order_id = f"mm-ict-oco-{uuid4().hex[:20]}"
                        oco_request = LimitOrderRequest(
                            symbol=sym,
                            qty=filled_quantity,
                            side=exit_side,
                            type=OrderType.LIMIT,
                            time_in_force=TimeInForce.DAY,
                            order_class=OrderClass.OCO,
                            client_order_id=oco_client_order_id,
                            take_profit=TakeProfitRequest(limit_price=round(tp_price, 2)),
                            stop_loss=StopLossRequest(stop_price=round(sl_price, 2)),
                        )
                        protection_order = None
                        protection_error = None
                        protection_verification_reason = ""
                        protection_intent_persisted = self.order_journal is None
                        try:
                            if self.order_journal is not None:
                                self.order_journal.append(
                                    "protective_order_intent",
                                    client_order_id=oco_client_order_id,
                                    symbol=sym,
                                    entry_order_id=entry_order_id,
                                    entry_order=snapshot_order(
                                        final_entry_order,
                                        role_hint="entry",
                                        client_order_id=client_order_id,
                                    ),
                                    requested_qty=filled_quantity,
                                    take_profit_price=round(tp_price, 2),
                                    stop_loss_price=round(sl_price, 2),
                                )
                                protection_intent_persisted = True
                            protection_order = self.trading_client.submit_order(oco_request)
                            protection_order, protection_verified, protection_verification_reason = self._confirm_exit_group(
                                protection_order, oco_client_order_id, sym, exit_side, filled_quantity,
                                tp_price, sl_price,
                            )
                            protection_order_id = _broker_order_field(protection_order, "id")
                            protection_legs = getattr(protection_order, "legs", None) or []
                            if not protection_verified:
                                self.logger.error(
                                    f"[Protection] OCO response did not verify for {sym}: "
                                    f"{protection_verification_reason}"
                                )
                        except Exception as protection_exception:
                            protection_error = protection_exception
                            protection_verified = False
                            self.logger.error(
                                f"[Protection] OCO submission/verification failed for {sym}: "
                                f"{protection_exception}"
                            )
                            if not protection_intent_persisted:
                                intent_error_reason = (
                                    f"Could not persist OCO intent before protection submission: "
                                    f"{protection_exception}"
                                )
                                _emergency_flatten_filled(filled_quantity, intent_error_reason)

                        if protection_verified:
                            self.logger.info(
                                f"[Protection] OCO confirmed for {sym}: filled_qty={filled_quantity} "
                                f"take_profit={tp_price:.2f} stop_loss={sl_price:.2f} "
                                f"legs={len(protection_legs)}"
                            )
                            if self.order_journal is not None:
                                entry_snapshot = snapshot_order(
                                    final_entry_order,
                                    role_hint="entry",
                                    client_order_id=client_order_id,
                                )
                                protection_snapshot = snapshot_order(
                                    protection_order,
                                    role_hint="take_profit",
                                    client_order_id=oco_client_order_id,
                                )
                                protection_child_snapshots = [
                                    snapshot_order(leg, parent_order_id=protection_order_id)
                                    for leg in protection_legs
                                ]
                                self.order_journal.append(
                                    "protective_order_submitted",
                                    client_order_id=oco_client_order_id,
                                    symbol=sym,
                                    entry_order_id=entry_order_id,
                                    entry_order=entry_snapshot,
                                    protective_order=protection_snapshot,
                                    child_orders=protection_child_snapshots,
                                    filled_qty=filled_quantity,
                                    filled_avg_price=fill_average_price,
                                    target_source=getattr(inst, "target_source", ""),
                                    reward_risk=actual_reward_risk,
                                )
                            self.logger.info(
                                f"ORDER PROTECTED: {sym} entry_order_id={entry_order_id} "
                                f"entry_qty={filled_quantity} average_fill={fill_average_price:.4f} "
                                f"exit_order_id={getattr(protection_order, 'id', 'unknown')} "
                                f"target_source={getattr(inst, 'target_source', 'unknown')} "
                                f"actual_RR={actual_reward_risk:.3f}"
                            )
                            orders_sent += 1
                            reserve_slot = True
                            reservation_qty = filled_quantity
                            reservation_price = fill_average_price
                            reservation_risk = filled_quantity * (risk_per_share + stop_slippage_buffer)
                            if dedup_tracker is not None:
                                dedup_tracker.mark_executed(
                                    sym, side_str, zone_key(inst), inst.zone_top, inst.zone_bot
                                )
                        else:
                            reason_msg = (
                                f"OCO protection was not verified for {sym}, "
                                f"entry_order_id={entry_order_id}, "
                                f"protective_order_id={getattr(protection_order, 'id', None)}, "
                                f"details={protection_verification_reason or 'broker verification error'}"
                            )
                            if self.order_journal is not None:
                                try:
                                    self.order_journal.append(
                                        "protective_order_status_uncertain",
                                        client_order_id=oco_client_order_id,
                                        symbol=sym,
                                        entry_order_id=entry_order_id,
                                        entry_order=snapshot_order(
                                            final_entry_order,
                                            role_hint="entry",
                                            client_order_id=client_order_id,
                                        ),
                                        protective_order=(
                                            None
                                            if protection_order is None
                                            else snapshot_order(
                                                protection_order,
                                                role_hint="unknown",
                                                client_order_id=oco_client_order_id,
                                            )
                                        ),
                                        child_orders=[
                                            snapshot_order(
                                                leg,
                                                parent_order_id=getattr(protection_order, "id", None),
                                            )
                                            for leg in (getattr(protection_order, "legs", None) or [])
                                        ],
                                        error=(
                                            str(protection_error)
                                            if protection_error is not None
                                            else reason_msg
                                        ),
                                    )
                                except Exception as journal_exc:
                                    self.order_journal_healthy = False
                                    self.logger.critical(
                                        f"[Order Journal] Could not persist uncertain OCO state for {sym}: "
                                        f"{journal_exc}"
                                    )
                            definite_oco_rejection = (
                                protection_error is not None
                                and is_broker_rejection(protection_error)
                            )
                            if definite_oco_rejection and self.order_journal is not None:
                                try:
                                    self.order_journal.append(
                                        "protective_order_rejected",
                                        client_order_id=oco_client_order_id,
                                        symbol=sym,
                                        entry_order_id=entry_order_id,
                                        error=str(protection_error),
                                    )
                                except Exception as journal_exc:
                                    self.order_journal_healthy = False
                                    self.logger.critical(
                                        f"[Order Journal] Could not persist OCO rejection for {sym}: "
                                        f"{journal_exc}"
                                    )
                            if definite_oco_rejection:
                                _emergency_flatten_filled(filled_quantity, reason_msg)
                            _append_unprotected(reason_msg)
                            reserve_slot = True
                            reservation_qty = filled_quantity
                            reservation_price = fill_average_price
                            reservation_risk = filled_quantity * (risk_per_share + stop_slippage_buffer)

                if reserve_slot:
                    occupied_symbols.add(norm_sym)
                    slots_remaining -= 1
                    open_risk += reservation_risk
                    free_capital = max(
                        0.0,
                        free_capital - reservation_qty * reservation_price,
                    )
                    if bar_time is not None and processed_signals is not None:
                        processed_signals.add((norm_sym, bar_time))

            except Exception as ord_err:
                if morning and client_order_id and not submission_attempted:
                    journal.append("entry_submission_aborted", client_order_id=client_order_id,
                                   symbol=sym, reason="pre_submit_exception")
                self.last_submit_failures += 1
                self.logger.error(f"Failed to submit bracket order for {sym}: {ord_err}")
                if not acknowledged and is_broker_rejection(ord_err):
                    if self.order_journal is not None and client_order_id is not None:
                        try:
                            self.order_journal.append(
                                "entry_submission_rejected",
                                client_order_id=client_order_id,
                                symbol=sym,
                                error=str(ord_err),
                            )
                        except Exception as journal_exc:
                            self.logger.critical(
                                f"[Order Journal] Could not persist rejection for {client_order_id}: {journal_exc}"
                            )
                    if dedup_tracker is not None:
                        dedup_tracker.clear_pending(sym, side_str, zone_key(inst), inst.zone_top, inst.zone_bot)
                    self.logger.info(f"Broker definitively rejected {sym}; no slot/risk reservation retained.")
                elif submission_attempted:
                    halt_batch = True
                    self.order_journal_healthy = False
                    if self.on_unprotected is not None:
                        self.on_unprotected(f"{sym}: entry or protection outcome uncertain: {ord_err}")
                    if self.order_journal is not None and client_order_id is not None:
                        try:
                            self.order_journal.append(
                                "entry_submission_uncertain",
                                client_order_id=client_order_id,
                                symbol=sym,
                                error=str(ord_err),
                            )
                        except Exception as journal_exc:
                            self.logger.critical(
                                f"[Order Journal] Could not persist uncertain outcome for {client_order_id}: {journal_exc}"
                            )
                    # A timeout or generic failure after the API call may have reached the broker.
                    self.logger.info(
                        f"Retaining pending status and reserving slot for {sym} after uncertain "
                        f"submission outcome: {ord_err}"
                    )
                    occupied_symbols.add(norm_sym)
                    slots_remaining -= 1
                    reserved_risk = (
                        decision_obj.capital_at_risk
                        if decision_obj is not None
                        else settings.risk_per_trade_pct * account_equity
                    )
                    open_risk += reserved_risk
                    free_capital = max(0.0, free_capital - qty * curr_price)
                    if bar_time is not None and processed_signals is not None:
                        processed_signals.add((norm_sym, bar_time))
                elif dedup_tracker is not None:
                    dedup_tracker.clear_pending(sym, side_str, zone_key(inst), inst.zone_top, inst.zone_bot)

        return orders_sent

    def flatten_all(
        self,
        sleep_fn=time.sleep,
        retries: int = 3,
        retry_delay: int = 5,
        max_wait_seconds: int = 0,
        exit_reason: str = "session_flatten",
    ) -> list[str]:
        """Flatten the dedicated Alpaca account using broker positions as truth."""
        if max_wait_seconds <= 0:
            try:
                max_wait_seconds = Settings().flatten_max_wait_seconds
            except Exception:
                max_wait_seconds = 600

        self.last_flatten_errors = 0
        journal = getattr(self, "order_journal", None)
        exit_reason_value = str(exit_reason).strip().lower()
        liquidation_role = (
            "eod_liquidation"
            if exit_reason_value == "eod_flatten"
            else "emergency_cleanup"
        )
        untrackable_close_symbols: set[str] = set()
        tracked_close_orders: dict[str, str] = {}
        filled_close_symbols: set[str] = set()
        max_attempts = max(1, int(retries))
        attempts = 0
        read_failures = 0
        start_time = time.monotonic()
        total_slept = 0.0
        effective_delay = max(0.1, min(float(retry_delay), 15.0))

        def _field(item: Any, name: str, default: Any = None) -> Any:
            if isinstance(item, dict):
                return item.get(name, default)
            return getattr(item, name, default)

        def _status_text(item: Any) -> str:
            status = _field(item, "status")
            value = getattr(status, "value", status)
            return str(value).strip().lower() if value is not None else ""

        def _broker_position_symbols() -> set[str]:
            positions = self.trading_client.get_all_positions() or []
            symbols: set[str] = set()
            for position in positions:
                symbol = str(_field(position, "symbol") or "").strip().upper()
                quantity = Decimal(str(_field(position, "qty", "0")))
                if (
                    not symbol
                    or any(character.isspace() for character in symbol)
                    or not quantity.is_finite()
                    or quantity == 0
                ):
                    raise RuntimeError(f"Invalid Alpaca position snapshot: {position!r}")
                symbols.add(symbol)
            return symbols

        def _sleep_within_deadline() -> bool:
            nonlocal total_slept
            elapsed = max(time.monotonic() - start_time, total_slept)
            if elapsed >= max_wait_seconds:
                return False
            delay = min(effective_delay, max_wait_seconds - elapsed)
            if delay <= 0:
                return False
            sleep_fn(delay)
            total_slept += delay
            return True

        def _record_close_results(results: Any, requested_symbols: set[str]) -> None:
            if not isinstance(results, (list, tuple)):
                self.last_flatten_errors += 1
                untrackable_close_symbols.update(requested_symbols)
                untrackable_close_symbols.add("UNKNOWN")
                self.logger.critical(
                    "[Broker Flatten] Unexpected close_all_positions response; "
                    "will verify broker state and will not guess."
                )
                return

            reported_symbols: set[str] = set()
            for result in results:
                body = _field(result, "body")
                symbol = str(
                    _field(result, "symbol") or _field(body, "symbol") or ""
                ).strip().upper()
                if symbol:
                    reported_symbols.add(symbol)
                status_value = _field(result, "status")
                try:
                    status_code = int(status_value)
                except (TypeError, ValueError):
                    self.last_flatten_errors += 1
                    untrackable_close_symbols.update(requested_symbols)
                    if symbol:
                        untrackable_close_symbols.add(symbol)
                    untrackable_close_symbols.add("UNKNOWN")
                    self.logger.critical(
                        f"[Broker Flatten] Alpaca returned an unparseable close status "
                        f"for {symbol or 'UNKNOWN'}: {status_value!r}; treating the result as unresolved."
                    )
                    continue

                if symbol and symbol not in requested_symbols:
                    self.last_flatten_errors += 1
                    untrackable_close_symbols.add(symbol)
                    untrackable_close_symbols.add("UNKNOWN")
                    self.logger.critical(
                        f"[Broker Flatten] Alpaca returned an unexpected symbol {symbol} "
                        f"for a close request covering {sorted(requested_symbols)}."
                    )
                    continue

                order_id = (
                    _field(result, "order_id")
                    or _field(body, "id")
                    or _field(body, "order_id")
                )
                if status_code != 200:
                    self.last_flatten_errors += 1
                    message = _field(body, "message") or _field(body, "detail") or body
                    self.logger.error(
                        f"[Broker Flatten] Alpaca close failed for {symbol or 'UNKNOWN'} "
                        f"(status={status_value!r}): {message}"
                    )
                    continue

                if not symbol or not order_id:
                    self.last_flatten_errors += 1
                    untrackable_close_symbols.update(
                        {symbol} if symbol else requested_symbols
                    )
                    untrackable_close_symbols.add("UNKNOWN")
                    self.logger.critical(
                        "[Broker Flatten] Alpaca reported a successful close without "
                        f"a trackable symbol/order ID: symbol={symbol!r}, order_id={order_id!r}"
                    )
                    continue

                order_id = str(order_id)
                tracked_close_orders[order_id] = symbol
                quantity = _field(body, "qty")
                self.logger.info(
                    f"[Broker Flatten] Close order submitted for {symbol}: "
                    f"order_id={order_id}, qty={quantity or 'broker-determined'}."
                )

                # Record lifecycle evidence, but journal availability never gates liquidation.
                if journal is not None:
                    try:
                        journal.append(
                            "flatten_close_order_submitted",
                            owner="money_mintter",
                            order_id=order_id,
                            symbol=symbol,
                            order_role=liquidation_role,
                            time_in_force="day",
                            qty=str(quantity) if quantity is not None else None,
                            exit_reason=exit_reason_value,
                            broker_status=_status_text(body) or "unknown",
                        )
                    except Exception as exc:
                        self.logger.warning(
                            f"[Order Journal] Could not record close order {order_id} "
                            f"for {symbol}; broker liquidation continues: {exc}"
                        )

            missing_symbols = requested_symbols - reported_symbols
            if missing_symbols:
                self.last_flatten_errors += 1
                untrackable_close_symbols.update(missing_symbols)
                untrackable_close_symbols.add("UNKNOWN")
                self.logger.critical(
                    "[Broker Flatten] Alpaca omitted per-position close results for "
                    f"{sorted(missing_symbols)}; treating the response as unresolved."
                )

        def _pending_close_order_symbols(position_symbols: set[str]) -> set[str]:
            get_order = getattr(self.trading_client, "get_order_by_id", None)
            pending: set[str] = set()
            for order_id, symbol in list(tracked_close_orders.items()):
                if not callable(get_order):
                    pending.add(symbol)
                    continue
                try:
                    broker_order = get_order(order_id)
                except Exception as exc:
                    # An accepted close with an unverified order state must never be
                    # treated as terminal, even if the position snapshot is already flat.
                    pending.add(symbol)
                    self.logger.warning(
                        f"[Broker Flatten] Could not verify close order {order_id} "
                        f"for {symbol}; duplicate submission and completion are blocked: {exc}"
                    )
                    continue

                broker_order_id = _field(broker_order, "id")
                broker_order_symbol = str(_field(broker_order, "symbol") or "").strip().upper()
                if (
                    broker_order_id is None
                    or str(broker_order_id) != order_id
                    or broker_order_symbol != symbol
                ):
                    pending.add(symbol)
                    self.logger.critical(
                        f"[Broker Flatten] Close order identity mismatch for {order_id}: "
                        f"received_id={broker_order_id!r}, received_symbol={broker_order_symbol!r}; "
                        "treating it as unresolved."
                    )
                    continue

                status = _status_text(broker_order)
                if status == "filled":
                    tracked_close_orders.pop(order_id, None)
                    if symbol in position_symbols:
                        filled_close_symbols.add(symbol)
                elif status in {"canceled", "expired", "rejected", "replaced", "done_for_day"}:
                    tracked_close_orders.pop(order_id, None)
                else:
                    pending.add(symbol)

            for symbol in list(filled_close_symbols):
                if symbol in position_symbols:
                    pending.add(symbol)
                else:
                    filled_close_symbols.discard(symbol)
            return pending

        while True:
            try:
                position_symbols = _broker_position_symbols()
                open_order_symbols = self.fetch_open_order_symbols()
                pending_close_symbols = _pending_close_order_symbols(position_symbols)
                read_failures = 0
            except Exception as exc:
                self.last_flatten_errors += 1
                read_failures += 1
                # Only retry the read. Never repeat a close without a broker snapshot.
                if read_failures < max_attempts and _sleep_within_deadline():
                    self.logger.warning("Retrying liquidation snapshot after %s", exc)
                    continue
                self.logger.critical(
                    f"[Broker Flatten] Cannot verify Alpaca positions/orders; "
                    f"stopping without guessing: {exc}"
                )
                return ["UNKNOWN"]

            uncertain_close_symbols = untrackable_close_symbols & position_symbols
            if "UNKNOWN" in untrackable_close_symbols:
                uncertain_close_symbols.add("UNKNOWN")
            remaining = sorted(
                position_symbols | open_order_symbols | pending_close_symbols | uncertain_close_symbols
            )
            if not remaining:
                self.logger.info(
                    "[Broker Flatten] Alpaca confirms zero open positions and zero open orders."
                )
                return []

            if (open_order_symbols and attempts > 0) or pending_close_symbols or uncertain_close_symbols:
                if not _sleep_within_deadline():
                    break
                continue

            if attempts >= max_attempts:
                break
            attempts += 1
            self.logger.warning(
                f"[Broker Flatten] Submitting account-wide close/cancel request "
                f"(attempt {attempts}/{max_attempts}); positions={sorted(position_symbols)}, "
                f"open_orders={sorted(open_order_symbols)}."
            )
            try:
                results = self.trading_client.close_all_positions(cancel_orders=True)
                _record_close_results(results, position_symbols)
            except Exception as exc:
                self.last_flatten_errors += 1
                self.logger.error(
                    f"[Broker Flatten] close_all_positions outcome is uncertain: {exc}; "
                    "checking broker state before any retry."
                )
            # Give the broker time to publish a lost acknowledgement before
            # inspecting inventory again. Never act on a pre-sleep snapshot.
            if not tracked_close_orders and not untrackable_close_symbols:
                if not _sleep_within_deadline():
                    break

        try:
            position_symbols = _broker_position_symbols()
            open_order_symbols = self.fetch_open_order_symbols()
            pending_close_symbols = _pending_close_order_symbols(position_symbols)
            uncertain_close_symbols = untrackable_close_symbols & position_symbols
            if "UNKNOWN" in untrackable_close_symbols:
                uncertain_close_symbols.add("UNKNOWN")
            remaining = sorted(
                position_symbols | open_order_symbols | pending_close_symbols | uncertain_close_symbols
            )
            if remaining:
                self.logger.critical(
                    f"[Broker Flatten] Timed out with broker positions/orders unresolved: {remaining}"
                )
                return remaining
            return []
        except Exception as exc:
            self.last_flatten_errors += 1
            self.logger.critical(f"[Broker Flatten] Final broker verification failed: {exc}")
            return ["UNKNOWN"]


class LiveMarketBot:
    """Master Orchestrator class managing the trading lifecycle, dashboard server, and execution loops."""
    def __init__(self, *, defer_discovery: bool = False, settings: Settings | None = None) -> None:
        if settings is None:
            load_dotenv()
        self.logger = self.setup_logging()
        self.settings = settings or Settings()
        historical_feed = self.settings.alpaca_historical_feed.strip().lower()
        realtime_feed = self.settings.alpaca_realtime_feed.strip().lower()
        fallback_enabled = self.settings.alpaca_allow_historical_feed_fallback
        if historical_feed != "sip" or realtime_feed != "sip" or fallback_enabled:
            message = (
                "SIP-only production data policy requires ALPACA_HISTORICAL_FEED=sip, "
                "ALPACA_REALTIME_FEED=sip and ALPACA_ALLOW_HISTORICAL_FEED_FALLBACK=false; "
                f"received historical={historical_feed!r}, realtime={realtime_feed!r}, "
                f"historical_cross_feed_fallback={fallback_enabled}."
            )
            self.logger.critical(f"[Data Feed Policy] {message}")
            raise ValueError(message)
        self.logger.info(
            f"[Config] gates: ICT max_candidates={min(8, self.settings.max_deep_candidates)}, "
            f"min_score={self.settings.min_ict_signal_score}, min_reward_risk={max(1.1, self.settings.min_reward_risk)}, "
            f"min_target_pct={self.settings.min_target_pct}, "
            f"min_gross_to_cost_multiple={self.settings.min_gross_to_cost_multiple}, "
            f"commission_per_order_usd={self.settings.commission_per_order_usd}, "
            f"commission_per_share_usd={self.settings.commission_per_share_usd}, "
            f"max_single_position_pct={self.settings.max_single_position_pct}, "
            f"risk_per_trade_pct={self.settings.risk_per_trade_pct}, "
            f"max_quote_spread_pct={self.settings.max_quote_spread_pct}"
        )

        api_key = self.settings.alpaca_api_key or os.getenv("APCA_API_KEY_ID", "") or os.getenv("APCA_API_KEY", "")
        secret_key = self.settings.alpaca_secret_key or os.getenv("APCA_SECRET_KEY", "") or os.getenv("APCA_API_SECRET", "")
        base_url = self.settings.alpaca_base_url or os.getenv("APCA_API_BASE_URL", "https://paper-api.alpaca.markets")

        self.logger.info("Initializing Master Blueprint Compliant Trading Engine (OO Refactored)...")
        self.logger.info(f"Alpaca trading mode: {self.settings.trading_mode.upper()}")
        self.logger.info(f"Alpaca Base URL: {base_url}")
        if self.settings.trading_mode == "live":
            self.logger.critical("[LIVE TRADING ENABLED] Orders submitted by Money Mintter will use real brokerage capital.")

        try:
            self.trading_client = _create_trading_client(self.settings, api_key or "mock_key", secret_key or "mock_secret")
            self.stock_client = StockHistoricalDataClient(api_key=api_key or "mock_key", secret_key=secret_key or "mock_secret")
            self.quote_stream = SIPQuoteStream(
                api_key=api_key or "mock_key",
                secret_key=secret_key or "mock_secret",
                logger=self.logger,
                data_timeout_seconds=60.0,
                max_future_skew_seconds=self.settings.quote_max_future_skew_seconds,
                snapshot_client=self.stock_client if self.settings.trading_mode == "paper" else None,
            )
            apply_default_timeout(self.trading_client, self.settings.http_connect_timeout_seconds, self.settings.http_read_timeout_seconds)
            apply_default_timeout(self.stock_client, self.settings.http_connect_timeout_seconds, self.settings.http_read_timeout_seconds)
        except Exception as exc:
            self.logger.error(f"Critical initialization error: {exc}")
            sys.exit(1)

        self.profit_review = ProfitReview()
        self.order_journal = OrderLifecycleJournal(
            os.path.join(os.getenv("MM_LOG_DIR", "logs"), "order_lifecycle.jsonl")
        )
        self.portfolio_manager = LivePortfolioManager(
            self.trading_client,
            self.logger,
            stock_client=self.stock_client,
            order_journal=self.order_journal,
            quote_stream=self.quote_stream,
        )
        self.portfolio_manager.on_unprotected = lambda reason: self.kill_switch.trip(reason)

        self._cached_universe: list[str] = []
        self._universe_last_fetched: datetime | None = None
        self._universe_last_failed: datetime | None = None
        self._universe_retry_cooldown_minutes = 60
        self._api_key = api_key or "mock_key"

        # Startup and refresh share one validated Layer 1 -> Layer 2 path.
        now_utc = datetime.now(timezone.utc)
        try:
            if not defer_discovery:
                self._cached_universe = self._get_or_refresh_universe(now_utc)
        except Exception as exc:
            self.logger.critical(
                f"[Discovery] Startup candidate discovery failed; position-management-only mode: {exc}"
            )
            self._cached_universe = []
        self.global_universe = self._cached_universe

        realtime_feed = self.settings.alpaca_realtime_feed.strip().lower()
        data_feed_enum = DataFeed.SIP
        self.logger.info(
            f"[Data Feed Policy] historical_suitability={self.settings.alpaca_historical_feed.upper()} "
            f"realtime_scanning={realtime_feed.upper()} "
            f"historical_cross_feed_fallback={self.settings.alpaca_allow_historical_feed_fallback}"
        )
        self.scanner = MarketScanner(self.global_universe, self.stock_client, self.logger, data_feed=data_feed_enum)
        self.scanner.paper = self.settings.trading_mode == "paper"
        if self.scanner.paper:
            self.scanner.quote_stream = self.quote_stream
        self.scanner.candidate_limit = min(8, self.settings.max_deep_candidates)
        self.ict_dedup_tracker = ICTDeduplicationTracker()
        self.kill_switch = KillSwitch(
            max_consecutive_errors=self.settings.max_consecutive_errors,
            max_daily_loss_pct=self.settings.max_daily_loss_pct,
        )

        self.latest_state = {
            "cash": 100000.0,
            "equity": 100000.0,
            "analyzed_stocks": [],
            "open_positions": [],
            "trade_history": [],
            "current_candidates": [],
        }

        self.processed_signals: set[tuple[str, datetime]] = set()
        self._outage_start: datetime | None = None
        self._last_outage_log_time: datetime | None = None

    def _get_or_refresh_universe(self, now_utc: datetime) -> list[str]:
        max_cache_age = timedelta(hours=self.settings.max_universe_cache_age_hours)
        cooldown_delta = timedelta(minutes=self._universe_retry_cooldown_minutes)
        retry_due = (
            self._universe_last_failed is not None
            and (now_utc - self._universe_last_failed) >= cooldown_delta
        )
        refresh_interval_expired = (
            not self._cached_universe
            or self._universe_last_fetched is None
            or (now_utc - self._universe_last_fetched) > max_cache_age
            or retry_due
        )
        in_cooldown = (
            self._universe_last_failed is not None
            and (now_utc - self._universe_last_failed) < cooldown_delta
        )

        if refresh_interval_expired and not in_cooldown:
            try:
                discovered = discover_universe(self.trading_client, self.logger, self._api_key)
                self._cached_universe = discovered if isinstance(discovered, DailyPool) else list(discovered or [])
                self._universe_last_fetched = now_utc
                self._universe_last_failed = None
                try:
                    l2_engine = DailySuitabilityEngine(
                        logger=self.logger,
                        settings=self.settings,
                        historical_feed=self.settings.alpaca_historical_feed,
                    )
                    cached_l2 = l2_engine.load_persisted_pool()
                    if cached_l2 and cached_l2.pool == self._cached_universe and cached_l2.generated_at:
                        generated_at = datetime.fromisoformat(cached_l2.generated_at)
                        if generated_at.tzinfo is None:
                            generated_at = generated_at.replace(tzinfo=timezone.utc)
                        self._universe_last_fetched = generated_at.astimezone(timezone.utc)
                        if cached_l2.stale:
                            # A validated stale pool is safe to retain, but retry on the
                            # configured cooldown rather than hitting historical APIs every scan.
                            self._universe_last_failed = now_utc
                            self.logger.warning(
                                "[Discovery] Layer 2 returned a compatible stale pool; "
                                f"retry cooldown started for {self._universe_retry_cooldown_minutes}m."
                            )
                except Exception as cache_exc:
                    self.logger.warning(f"[Discovery] Could not read Layer 2 generation timestamp: {cache_exc}")
                if not self._cached_universe:
                    self._universe_last_failed = now_utc
                    self.logger.warning(
                        "[Discovery] No eligible Layer 2 candidates. New entries disabled; "
                        f"retry cooldown started for {self._universe_retry_cooldown_minutes}m. "
                        "Account and position management remain active."
                    )
            except Exception as exc:
                self._universe_last_failed = now_utc
                age_hours = None
                if self._universe_last_fetched is not None:
                    age_hours = (now_utc - self._universe_last_fetched).total_seconds() / 3600.0
                if (
                    self._cached_universe
                    and age_hours is not None
                    and 0 <= age_hours <= self.settings.max_universe_cache_age_hours
                ):
                    self.logger.warning(
                        f"[Discovery] Refresh failed ({exc}). Retaining last-known validated Layer 2 pool "
                        f"only (size={len(self._cached_universe)}, age={age_hours:.2f}h); "
                        "raw persisted Layer 1 symbols are never used as fallback."
                    )
                else:
                    self.logger.critical(
                        f"[Discovery] Refresh failed ({exc}) and no sufficiently recent validated "
                        "Layer 2 pool is available. Position-management-only mode active."
                    )
                    self._cached_universe = []
                    self._universe_last_fetched = None
        elif in_cooldown:
            age_hours = None
            if self._universe_last_fetched is not None:
                age_hours = (now_utc - self._universe_last_fetched).total_seconds() / 3600.0
            if (
                not self._cached_universe or age_hours is None or age_hours < 0
                or age_hours > self.settings.max_universe_cache_age_hours
            ):
                self._cached_universe = []
                self._universe_last_fetched = None
                self.logger.warning(
                    "[Discovery] Retry cooldown active without a sufficiently recent Layer 2 pool; "
                    "new entries remain disabled."
                )
            else:
                self.logger.info(
                    f"[Discovery] Retry cooldown active; retaining recent validated Layer 2 pool "
                    f"(size={len(self._cached_universe)}, age={age_hours:.2f}h)."
                )

        self.global_universe = self._cached_universe
        if hasattr(self, "scanner"):
            self.scanner.global_universe = self._cached_universe
        return self._cached_universe



    def _note_outage(self, now_utc: datetime) -> None:
        if self._outage_start is None:
            self._outage_start = now_utc
        seconds = int((now_utc - self._outage_start).total_seconds())
        limit_mins = self.settings.max_outage_minutes

        should_log = False
        if self._last_outage_log_time is None:
            should_log = True
        else:
            elapsed_log = (now_utc - self._last_outage_log_time).total_seconds()
            if elapsed_log >= 60:
                should_log = True

        if should_log:
            self.logger.warning(f"[Network] outage for {seconds} s (limit {limit_mins} min)")
            self._last_outage_log_time = now_utc

        if seconds >= limit_mins * 60:
            reason = f"network outage exceeded {limit_mins} minutes"
            self.logger.critical(f"Critical: {reason}")
            self.kill_switch.trip(reason)

    def setup_logging(self) -> logging.Logger:
        log_dir_env = os.getenv("MM_LOG_DIR", "logs")
        log_dir = Path(log_dir_env) if 'Path' in globals() else __import__('pathlib').Path(log_dir_env)
        log_dir.mkdir(exist_ok=True, parents=True)
        logger = logging.getLogger("MoneyMintterMasterBlueprint")
        logger.setLevel(logging.INFO)
        logger.handlers.clear()

        formatter = logging.Formatter("%(asctime)s [%(levelname)s] [%(name)s] %(message)s")

        fh_daily, fh_master = create_logging_file_handlers(log_dir)
        fh_daily.setFormatter(formatter)
        fh_master.setFormatter(formatter)
        # Keep the full daily record without duplicating every scan in the master log.
        fh_master.setLevel(logging.WARNING)
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(formatter)

        logger.addHandler(fh_daily)
        logger.addHandler(fh_master)
        logger.addHandler(sh)
        return logger

    def run_cycle(self, now_utc: datetime, *, monitor_only: bool = False) -> dict:
        if self.kill_switch.tripped:
            self.logger.critical(f"Kill switch tripped: {self.kill_switch.reason}")
            return {"evaluated": 0, "signals": 0, "orders_sent": 0, "halted": True}

        account_cash, account_equity, buying_power, open_positions, dashboard_positions, locked_symbols_raw = self.portfolio_manager.fetch_account_and_positions()
        self.kill_switch.check_daily_loss(self.portfolio_manager.last_equity, account_equity)
        if self.kill_switch.tripped:
            self.logger.critical(f"Kill switch tripped: {self.kill_switch.reason}")
            return {"evaluated": 0, "signals": 0, "orders_sent": 0, "halted": True}

        self.latest_state["cash"] = account_cash
        self.latest_state["equity"] = account_equity
        self.latest_state["open_positions"] = dashboard_positions

        if not hasattr(self, '_previously_locked_symbols'):
            self._previously_locked_symbols = set()

        closed_externally = [sym for sym in self._previously_locked_symbols if sym not in locked_symbols_raw]
        if closed_externally:
            self.logger.info(f"[Reconciliation] Detected external closure/liquidation on Alpaca for symbols: {closed_externally}. Forcing immediate candidate refresh & lock release.")
        self._previously_locked_symbols = set(locked_symbols_raw)

        open_order_symbols = self.portfolio_manager.fetch_open_order_symbols()
        locked_normalized = {normalize_symbol(s) for s in locked_symbols_raw} | open_order_symbols

        self.portfolio_manager.reconcile_order_journal()
        for row in dashboard_positions:
            exits = getattr(self.portfolio_manager, "verified_exits", {}).get(row["symbol"])
            if exits:
                row["stop_price"], row["target_price"] = exits
        if self.kill_switch.tripped:
            return {"evaluated": 0, "signals": 0, "orders_sent": 0, "halted": True}
        journal = getattr(self.portfolio_manager, "order_journal", None)
        if journal is not None:
            for closed_symbol in closed_externally:
                try:
                    classification = journal.classify_exit(closed_symbol)
                    journal.append(
                        "position_closure_observed",
                        symbol=closed_symbol,
                        exit_classification=classification,
                    )
                    self.logger.info(
                        f"[Order Journal] Position closure observed for {closed_symbol}: "
                        f"exit_classification={classification}"
                    )
                except Exception as journal_exc:
                    self.logger.warning(
                        f"[Order Journal] Could not attribute closure for {closed_symbol}: {journal_exc}"
                    )

        dedup = getattr(self, 'ict_dedup_tracker', None)
        if dedup is not None:
            for p_sym in list(dedup.pending_symbols):
                if p_sym in locked_normalized:
                    dedup.resolve_pending_to_executed_for_symbol(p_sym)
            locked_normalized = locked_normalized | {normalize_symbol(s) for s in dedup.pending_symbols}

        if monitor_only or not getattr(self.portfolio_manager, "order_journal_healthy", True):
            return {"evaluated": 0, "signals": 0, "orders_sent": 0}

        # Recheck the universe at the start of each cycle, but only contact
        # discovery when the validated Layer 2 cache has expired or a prior
        # failure's retry cooldown has elapsed. This makes startup outages
        # recoverable without repeatedly hitting the APIs during a healthy session.
        # Lightweight unit fixtures built with __new__ do not carry the
        # production discovery scheduler state. LiveMarketBot.__init__ always
        # initializes these fields, so skip the scheduler only for such
        # intentionally partial test instances.
        if hasattr(self, "_universe_last_fetched") and hasattr(self, "_universe_last_failed"):
            max_cache_age = timedelta(hours=self.settings.max_universe_cache_age_hours)
            universe_last_fetched = self._universe_last_fetched
            universe_last_failed = self._universe_last_failed
            cache_expired = (
                universe_last_fetched is not None
                and (now_utc - universe_last_fetched) > max_cache_age
            )
            retry_due = (
                universe_last_failed is not None
                and now_utc >= universe_last_failed
                and (now_utc - universe_last_failed)
                >= timedelta(minutes=self._universe_retry_cooldown_minutes)
            )
            no_initial_cache = (
                universe_last_failed is None
                and universe_last_fetched is None
            )
            if retry_due or cache_expired or no_initial_cache:
                # Discovery can span hundreds of requests. Keep supervising
                # broker exposure, and refresh only once the account is flat.
                if open_positions or locked_normalized:
                    self.logger.info("[Discovery] Refresh deferred while broker exposure is active")
                    return {"evaluated": 0, "signals": 0, "orders_sent": 0}
                started = time.monotonic()
                self._get_or_refresh_universe(now_utc)
                if time.monotonic() - started >= 60 - now_utc.second - now_utc.microsecond / 1e6:
                    self.logger.info("[Discovery] Minute changed during refresh, awaiting fresh cycle")
                    return {"evaluated": 0, "signals": 0, "orders_sent": 0}

        evaluated = 0
        for sym in self.global_universe:
            clean_sym = sym.upper().strip()
            if normalize_symbol(clean_sym) in locked_normalized:
                continue
            open_status, _ = MarketScanner.is_session_open(clean_sym, now_utc)
            if open_status:
                evaluated += 1

        use_legacy = getattr(self, 'use_legacy', False) and hasattr(self, 'strategy') and self.strategy is not None
        if use_legacy:
            analyzed_candidates, dashboard_stocks = self.scanner.scan_universe(now_utc, locked_symbols_raw, self.strategy)
            if self.scanner.last_scan_attempts > 0 and self.scanner.last_scan_errors == self.scanner.last_scan_attempts:
                if self.scanner.last_scan_connectivity_errors == self.scanner.last_scan_errors:
                    raise ConnectivityError("all symbol analyses failed due to connectivity issues")
                else:
                    raise RuntimeError("all symbol analyses failed")
            signals = len(analyzed_candidates)

            analyzed_candidates.sort(key=lambda x: x[1], reverse=True)
            top_new = analyzed_candidates[:max(0, 5 - len(locked_symbols_raw))]

            final_candidates = list(locked_symbols_raw) + [c[0] for c in analyzed_candidates]
            self.latest_state["current_candidates"] = final_candidates[:5]
            if dashboard_stocks:
                self.latest_state["analyzed_stocks"] = dashboard_stocks

            minute = (now_utc.minute // 5) * 5
            bar_time = now_utc.replace(minute=minute, second=0, microsecond=0)

            open_exposure = sum(p.get("quantity", 0.0) * p.get("current_price", p.get("entry_price", 0.0)) for p in open_positions)

            orders_sent = self.portfolio_manager.submit_bracket_orders(
                top_new,
                locked_symbols_raw,
                account_equity,
                self.settings,
                bar_time=bar_time,
                processed_signals=self.processed_signals,
                locked_normalized=locked_normalized,
                open_exposure=open_exposure,
            )
        else:
            dedup = getattr(self, 'ict_dedup_tracker', None)
            open_exposure = sum(p.get("quantity", 0.0)*p.get("current_price", p.get("entry_price", 0.0))
                                for p in open_positions)
            if isinstance(self.scanner, MarketScanner):
                if self.scanner.paper:
                    self.scanner.set_paper_budget(self.settings, account_equity, buying_power,
                                                  open_exposure, len(locked_normalized))
                else:
                    self.scanner.affordable_price = min(
                        buying_power, account_equity * min(self.settings.max_position_pct,
                                                         self.settings.max_single_position_pct))
            ict_instructions, dashboard_stocks = self.scanner.scan_universe(now_utc, locked_symbols_raw, dedup_tracker=dedup)

            if getattr(self.scanner, "benchmark_unavailable", False) is True:
                raise ConnectivityError("Required fresh SPY benchmark missing, monitoring only")

            scan_attempts = getattr(self.scanner, 'last_scan_attempts', 0)
            scan_errors = getattr(self.scanner, 'last_scan_errors', 0)
            scan_conn_errors = getattr(self.scanner, 'last_scan_connectivity_errors', 0)
            if scan_attempts > 0 and scan_errors == scan_attempts:
                if scan_conn_errors == scan_errors:
                    raise ConnectivityError("all symbol analyses failed due to connectivity issues")
                else:
                    raise RuntimeError("all symbol analyses failed")

            ict_attempts = getattr(self.scanner, 'ict_attempts', 0)
            ict_errors = getattr(self.scanner, 'ict_errors', 0)
            ict_conn_errors = getattr(self.scanner, 'ict_connectivity_errors', 0)
            if ict_attempts > 0 and ict_errors == ict_attempts:
                if ict_conn_errors == ict_errors:
                    raise ConnectivityError("all ICT symbol analyses failed due to connectivity issues")
                else:
                    raise RuntimeError("all ICT symbol analyses failed")
            signals = len(ict_instructions)

            final_candidates = list(locked_symbols_raw) + [inst.symbol for inst in ict_instructions]
            self.latest_state["current_candidates"] = final_candidates[:5]
            if dashboard_stocks:
                self.latest_state["analyzed_stocks"] = dashboard_stocks

            bar_time = now_utc.replace(second=0, microsecond=0)

            orders_sent = self.portfolio_manager.submit_ict_instructions(
                ict_instructions,
                locked_symbols_raw,
                account_equity,
                self.settings,
                dedup_tracker=dedup,
                bar_time=bar_time,
                processed_signals=self.processed_signals,
                locked_normalized=locked_normalized,
                open_exposure=open_exposure,
                buying_power=buying_power,
                execution_time_utc=datetime.now(timezone.utc),
            )

            self.logger.info(
                f"[ICT Cycle Summary] l2_eligible={getattr(self.scanner, 'last_l2_eligible', 0)} "
                f"l4_selected={getattr(self.scanner, 'last_l4_selected', 0)} ict_attempts={ict_attempts} "
                f"ict_deferred={getattr(self.scanner, 'ict_deferred', 0)} "
                f"acquisition_successes={getattr(self.scanner, 'ict_acquisition_successes', 0)} evaluation_successes={getattr(self.scanner, 'ict_evaluation_successes', 0)} "
                f"ict_errors={ict_errors} raw_entries={getattr(self.scanner, 'ict_raw_candidates', 0)} "
                f"entry_mode_passes={getattr(self.scanner, 'ict_entry_mode_passes', 0)} instructions={getattr(self.scanner, 'ict_instructions', 0)} "
                f"orders_sent={orders_sent} order_failures={self.portfolio_manager.last_submit_failures}"
            )

        if self.portfolio_manager.last_submit_failures > 0 and orders_sent == 0:
            raise RuntimeError("all order submissions failed")

        self.logger.info(f"[Cycle Summary] bar_time={bar_time.isoformat()}, evaluated={evaluated}, signals={signals}, orders_sent={orders_sent}")
        return {"evaluated": evaluated, "signals": signals, "orders_sent": orders_sent}

    def run_once(self, now_utc: datetime) -> dict:
        try:
            res = self.run_cycle(now_utc)
            if not res.get("halted", False):
                self.kill_switch.record_success()
                if self._outage_start is not None:
                    seconds = int((now_utc - self._outage_start).total_seconds())
                    self.logger.info(f"[Network] recovered after {seconds} s")
                    self._outage_start = None
                    self._last_outage_log_time = None
            return res
        except Exception as exc:
            if is_connectivity_error(exc):
                self._note_outage(now_utc)
                self.logger.error(f"Cycle connectivity error: {exc}")
                return {"error": True, "outage": True, "orders_sent": 0}
            else:
                self.kill_switch.record_error()
                self.logger.error(f"Cycle execution error: {exc}")
                return {"error": True, "orders_sent": 0}

    def run(self) -> None:
        self.logger.info("==================================================")
        self.logger.info(" Headless Trading Engine Active (Event-Driven 5M) ")
        self.logger.info("==================================================")

        try:
            while True:
                now_utc = datetime.now(timezone.utc)
                res = self.run_once(now_utc)
                if res.get("error") or res.get("outage"):
                    time.sleep(10)
                    continue

                next_boundary = next_bar_boundary(now_utc)
                sleep_seconds = max(0.0, (next_boundary - datetime.now(timezone.utc)).total_seconds())
                self.logger.info(f"[Scheduler] Cycle completed. Sleeping for {sleep_seconds:.1f}s until next bar boundary {next_boundary.isoformat()}")
                time.sleep(sleep_seconds)

        except KeyboardInterrupt:
            print("\nMaster Blueprint Trading Engine stopped gracefully.")

    def _review_profits(self, now):
        if not hasattr(self, "profit_review"):
            return
        try:
            self.profit_review.update(self.order_journal, self.stock_client, now, self.logger)
        except Exception as exc:
            self.logger.warning("[Profit review] Incomplete observations: %s", exc)

    def run_session(self, now_fn=None, sleep_fn=None) -> dict:
        if now_fn is None:
            now_fn = lambda: datetime.now(timezone.utc)
        if sleep_fn is None:
            sleep_fn = time.sleep

        self.logger.info("==================================================")
        self.logger.info(" %s SESSION ORCHESTRATION ACTIVE", getattr(self.settings, "trading_mode", "unknown").upper())
        self.logger.info("==================================================")

        self._session_start_utc: datetime | None = None

        cycles = 0
        orders_sent_total = 0
        errors = 0
        trading_started = False
        close_time = None
        last_clock_time = None
        last_clock_sample = None
        self.latest_state["final_account_snapshot_verified"] = False

        def _safe_flatten(exit_reason: str = "eod_flatten") -> list[str]:

            def _record_flatten_error() -> None:
                try:
                    self.portfolio_manager.last_flatten_errors = (
                        getattr(self.portfolio_manager, "last_flatten_errors", 0) + 1
                    )
                except Exception:
                    self.logger.error("Unable to increment flatten error counter.")

            try:
                budget = self.settings.flatten_max_wait_seconds
                if close_time is not None and last_clock_time is not None:
                    # Leave a margin for the final broker snapshot and request latency.
                    seconds_left = (close_time - last_clock_time).total_seconds()
                    if last_clock_sample is not None:
                        seconds_left -= max(0.0, time.monotonic() - last_clock_sample)
                    budget = min(budget, max(1, round(seconds_left) - 30))
                res_pos = self.portfolio_manager.flatten_all(
                    sleep_fn,
                    max_wait_seconds=budget,
                    exit_reason=exit_reason,
                )
            except Exception as exc:
                _record_flatten_error()
                self.logger.critical(f"flatten_all raised exception: {exc}")
                res_pos = ["UNKNOWN"]

            if res_pos:
                if res_pos == ["UNKNOWN"]:
                    self.logger.critical(
                        f"POSITIONS MAY STILL BE OPEN: {res_pos} "
                        "(position state could not be verified; broker order state may also be unresolved)"
                    )
                else:
                    self.logger.critical(f"POSITIONS MAY STILL BE OPEN: {res_pos}")
                return res_pos

            # Take a fresh account/positions/orders snapshot after liquidation.
            # The last normal cycle's equity is not the final session equity.
            try:
                (
                    final_cash,
                    final_equity,
                    final_buying_power,
                    final_positions,
                    final_dashboard_positions,
                    final_locked_symbols,
                ) = self.portfolio_manager.fetch_account_and_positions()
                final_open_order_symbols = self.portfolio_manager.fetch_open_order_symbols()

                self.latest_state["cash"] = final_cash
                self.latest_state["equity"] = final_equity
                self.latest_state["open_positions"] = final_dashboard_positions

                self.logger.info(
                    f"[Final Broker Snapshot] equity=${final_equity:.2f} "
                    f"cash=${final_cash:.2f} buying_power=${final_buying_power:.2f} "
                    f"account_positions={len(final_positions)} "
                    f"account_open_order_symbols={len(final_open_order_symbols)}"
                )

                remaining_symbols = {
                    str(position.get("symbol") or "").strip().upper()
                    for position in final_positions
                    if isinstance(position, dict) and position.get("symbol")
                }
                if any(
                    not isinstance(position, dict)
                    or not str(position.get("symbol") or "").strip()
                    for position in final_positions
                ):
                    remaining_symbols.add("UNKNOWN")
                remaining_symbols.update(final_open_order_symbols)
                if remaining_symbols:
                    remaining = sorted(remaining_symbols)
                    _record_flatten_error()
                    self.latest_state["final_account_snapshot_verified"] = False
                    self.logger.critical(
                        "[Final Broker Snapshot] Alpaca still reports positions/open orders "
                        f"after flatten: {remaining}"
                    )
                    return remaining

                self.latest_state["final_account_snapshot_verified"] = True
            except Exception as exc:
                _record_flatten_error()
                self.logger.critical(
                    f"Unable to verify final broker account/positions/orders snapshot: {exc}"
                )
                return ["UNKNOWN"]

            return []

        try:
            try:
                clock = self.trading_client.get_clock()
            except Exception as exc:
                self.logger.error(f"Failed to get market clock: {exc}")
                return {"status": "error", "cycles": 0, "orders_sent": 0, "errors": 1, "remaining": []}

            is_open = getattr(clock, 'is_open', False)
            next_open = getattr(clock, 'next_open', None)
            next_close = getattr(clock, 'next_close', None)

            now = now_fn()
            if self._session_start_utc is None:
                if not isinstance(now, datetime):
                    raise ValueError("session clock must return a datetime")
                session_start = now
                if session_start.tzinfo is None or session_start.utcoffset() is None:
                    session_start = session_start.replace(tzinfo=timezone.utc)
                self._session_start_utc = session_start.astimezone(timezone.utc)

            if not is_open:
                if next_open is not None:
                    if next_open.tzinfo is None:
                        next_open = next_open.replace(tzinfo=timezone.utc)
                    if now.tzinfo is None:
                        now = now.replace(tzinfo=timezone.utc)
                    wait_mins = (next_open - now).total_seconds() / 60.0
                    if wait_mins > self.settings.max_wait_for_open_minutes:
                        self.logger.info(f"Market closed and next_open ({next_open.isoformat()}) is {wait_mins:.1f} mins away (> max_wait={self.settings.max_wait_for_open_minutes} mins). Skipping session.")
                        return {"status": "skipped_market_closed", "cycles": 0, "orders_sent": 0, "errors": 0, "remaining": []}
                    else:
                        self.logger.info(f"Market closed. Waiting until next open at {next_open.isoformat()} ({wait_mins:.1f} mins)...")
                        _sleep_until(next_open, now_fn, sleep_fn)
                        try:
                            clock = self.trading_client.get_clock()
                            is_open = getattr(clock, 'is_open', False)
                            next_open = getattr(clock, 'next_open', next_open)
                            next_close = getattr(clock, 'next_close', next_close)
                        except Exception as exc:
                            self.logger.error(f"Failed to get clock after waiting for open: {exc}")

                        if not getattr(clock, 'is_open', False):
                            self.logger.info("Market still not open after waiting. Skipping session.")
                            return {"status": "skipped_market_closed", "cycles": 0, "orders_sent": 0, "errors": 0, "remaining": []}
                else:
                    return {"status": "skipped_market_closed", "cycles": 0, "orders_sent": 0, "errors": 0, "remaining": []}

            if next_close is not None and next_close.tzinfo is None:
                next_close = next_close.replace(tzinfo=timezone.utc)

            close_time = next_close
            flatten_mins = self.settings.flatten_minutes_before_close
            no_new_entries_mins = self.settings.no_new_entries_minutes_before_close

            trading_started = True  # Also supervise accounts restarted after cutoff.
            if close_time is None:
                raise ValueError("Market clock has no close time")
            last_known_close = close_time

            while True:
                try:
                    clock_started = time.monotonic()
                    clk = self.trading_client.get_clock()
                    stream = getattr(self, "quote_stream", None)
                    if isinstance(stream, SIPQuoteStream) and self.settings.trading_mode == "paper":
                        stream.observe_clock(getattr(clk, "timestamp", None), clock_started)
                    if hasattr(clk, 'next_close') and clk.next_close is not None:
                        nc = clk.next_close
                        if nc.tzinfo is None:
                            nc = nc.replace(tzinfo=timezone.utc)
                        last_known_close = min(last_known_close, nc)
                    if not getattr(clk, "is_open", True):
                        break
                except Exception as exc:
                    self.logger.warning(f"Failed to re-fetch clock, using last known close {last_known_close}: {exc}")

                now = now_fn()
                last_clock_time = now
                last_clock_sample = time.monotonic()
                close_time = last_known_close
                flatten_at = close_time - timedelta(minutes=flatten_mins)
                cutoff = close_time - timedelta(minutes=no_new_entries_mins)

                if self.kill_switch.tripped:
                    self.logger.critical(f"Kill switch tripped mid-session: {self.kill_switch.reason}")
                    remaining = _safe_flatten("emergency_cleanup")
                    status = "halted" if not remaining else "flatten_incomplete"
                    self._log_session_summary(status, cycles, orders_sent_total, errors)
                    return {"status": status, "cycles": cycles, "orders_sent": orders_sent_total, "errors": errors, "remaining": remaining}

                if now >= flatten_at:
                    break

                self.portfolio_manager.entry_cutoff = cutoff
                self.portfolio_manager.flatten_at = flatten_at
                if now >= cutoff:
                    try:
                        self.run_cycle(now, monitor_only=True)
                    except Exception as exc:
                        errors += 1
                        self.logger.error("Cannot monitor open positions after cutoff: %s", exc)
                        self.kill_switch.trip("post-cutoff supervision unavailable")
                    if self.kill_switch.tripped:
                        continue
                else:
                    res = self.run_once(now)
                    cycles += 1
                    orders_sent_total += res.get("orders_sent", 0)
                    failed_cycle = res.get("error") or res.get("outage")
                    if failed_cycle:
                        errors += 1
                    if self.kill_switch.tripped or res.get("halted", False):
                        self.logger.critical(f"Kill switch tripped: {self.kill_switch.reason if hasattr(self.kill_switch, 'reason') else 'halted'}")
                        remaining = _safe_flatten("emergency_cleanup")
                        status = "halted" if not remaining else "flatten_incomplete"
                        self._log_session_summary(status, cycles, orders_sent_total, errors)
                        return {"status": status, "cycles": cycles, "orders_sent": orders_sent_total, "errors": errors, "remaining": remaining}
                    if failed_cycle:
                        sleep_fn(10)
                        continue

                if flatten_at - now_fn() > timedelta(seconds=60):
                    self._review_profits(now)
                # The scanner still requires the exact completed bar. Give
                # publication a short head start without spending 20s per minute.
                delay = 5 if getattr(self.settings, "trading_mode", None) == "paper" else BAR_CLOSE_DELAY_SECONDS
                nb = next_bar_boundary(now, minutes=1, delay_seconds=delay)
                target = min(nb, cutoff if now < cutoff else flatten_at)
                if target > now:
                    _sleep_until(target, now_fn, sleep_fn)

            remaining = _safe_flatten("eod_flatten")
            status = "flatten_incomplete" if remaining else "completed"
            status = self._log_session_summary(status, cycles, orders_sent_total, errors) or status
            return {"status": status, "cycles": cycles, "orders_sent": orders_sent_total, "errors": errors, "remaining": remaining}

        except KeyboardInterrupt:
            self.logger.warning("Session interrupted by user (KeyboardInterrupt).")
            remaining = []
            if trading_started:
                remaining = _safe_flatten("emergency_cleanup")
            status = "interrupted" if not remaining else "flatten_incomplete"
            self._log_session_summary(status, cycles, orders_sent_total, errors)
            return {"status": status, "cycles": cycles, "orders_sent": orders_sent_total, "errors": errors, "remaining": remaining}

        except Exception as exc:
            self.logger.exception(f"Session error: {exc}")
            errors += 1
            remaining = []
            if trading_started:
                remaining = _safe_flatten("emergency_cleanup")
            status = "error" if not remaining else "flatten_incomplete"
            self._log_session_summary(status, cycles, orders_sent_total, errors)
            return {"status": status, "cycles": cycles, "orders_sent": orders_sent_total, "errors": errors, "remaining": remaining}

    def _log_session_summary(self, status: str, cycles: int, orders_sent: int, errors: int) -> str:
        quote_stream = getattr(self, "quote_stream", None)
        if quote_stream is not None:
            try:
                quote_stream.stop()
            except Exception as exc:
                self.logger.warning("[SIP Quote Stream] Shutdown failed: %s", exc)
        flatten_errors = getattr(self.portfolio_manager, "last_flatten_errors", 0)
        snapshot_verified = bool(
            self.latest_state.get("final_account_snapshot_verified", False)
        )
        snapshot_label = "verified" if snapshot_verified else "unverified"

        # Reconcile fills and account FEE activities once more after EOD flatten.
        # This section is deliberately separate from broker account equity, which
        # remains the authoritative account-level result.
        journal = getattr(self.portfolio_manager, "order_journal", None)
        session_start = getattr(self, "_session_start_utc", None)
        reconciliation_ok = False
        if journal is not None and isinstance(session_start, datetime):
            report_end = datetime.now(timezone.utc)
            if session_start.tzinfo is None or session_start.utcoffset() is None:
                session_start = session_start.replace(tzinfo=timezone.utc)
            session_start = session_start.astimezone(timezone.utc)
            if report_end >= session_start:
                try:
                    reconciliation_ok = self.portfolio_manager.reconcile_order_journal()
                    if reconciliation_ok and status == "completed" and snapshot_verified:
                        reconciliation_ok = journal.settled()
                    if reconciliation_ok:
                        self._review_profits(report_end)
                except Exception as exc:
                    reconciliation_ok = False
                    self.logger.warning(f"[Order Journal] Final fill reconciliation failed: {exc}")
                try:
                    self.portfolio_manager.reconcile_fee_activities(session_start, report_end)
                except Exception as exc:
                    self.logger.warning(f"[Order Journal] Final fee activity reconciliation failed: {exc}")
                try:
                    metrics = journal.summarize_session(session_start, report_end)
                    fee_amount = metrics["fee_activity_net_amount_usd"]
                    fee_label = (
                        f"${fee_amount:+.2f}" if fee_amount is not None else "not yet reported"
                    )
                    closed_outcomes = [
                        outcome
                        for outcome in journal.closed_trade_outcomes()
                        if isinstance(outcome.get("closed_at"), datetime)
                        and session_start <= outcome["closed_at"] <= report_end
                    ]
                    estimated_closed_cost = sum(
                        float(outcome.get("estimated_round_trip_cost_usd") or 0.0)
                        for outcome in closed_outcomes
                        if outcome.get("estimated_cost_available")
                    )
                    all_closed_costs_available = bool(closed_outcomes) and all(
                        outcome.get("estimated_cost_available")
                        for outcome in closed_outcomes
                    )
                    if not closed_outcomes:
                        estimated_closed_net_label = "n/a (no fully closed MM trades)"
                    elif all_closed_costs_available:
                        estimated_closed_net = sum(
                            float(outcome["estimated_net_pnl_usd"])
                            for outcome in closed_outcomes
                        )
                        estimated_closed_net_label = f"${estimated_closed_net:+.2f}"
                    else:
                        estimated_closed_net_label = "incomplete (cost model missing)"
                    self.logger.info(
                        f"[Trade P&L] window={session_start.isoformat()}..{report_end.isoformat()} "
                        f"realized_gross=${metrics['realized_gross_pnl_usd']:+.2f} "
                        f"matched_exit_qty={metrics['matched_exit_quantity']:.4f} "
                        f"unmatched_exit_qty={metrics['unmatched_exit_quantity']:.4f} "
                        f"open_entry_qty_after_window={metrics['open_entry_quantity_after_session']:.4f} "
                        f"unattributed_fills={metrics['unattributed_fill_count']} "
                        f"closing_fills={metrics['closing_fill_count']} "
                        f"session_fills={metrics['fill_count_in_session']} "
                        f"coverage={metrics['pnl_coverage_status']} "
                        f"closed_mm_trades={len(closed_outcomes)} "
                        f"estimated_closed_trade_cost=${estimated_closed_cost:.2f} "
                        f"estimated_closed_trade_net={estimated_closed_net_label} "
                        f"account_fee_activity_net={fee_label} "
                        f"fee_activity_count={metrics['fee_activity_count']} "
                        f"fee_activity_as_of={report_end.isoformat()} "
                        f"journal_reconciliation={'healthy' if reconciliation_ok else 'incomplete'} "
                        "net_pnl=NOT_CALCULATED"
                    )
                except Exception as exc:
                    self.logger.warning(f"[Trade P&L] Session fill summary unavailable: {exc}")

        if status == "completed" and journal is not None and not reconciliation_ok:
            status = "reconciliation_incomplete"
            self.logger.error("Final journal unresolved. Preserve the journal and reconcile before restart.")

        # Compact only after a completed session with a verified flat broker
        # snapshot and successful order/fill reconciliation. The journal performs
        # additional checks for unresolved intents, non-terminal orders and exposure.
        if (
            journal is not None
            and status == "completed"
            and snapshot_verified
            and reconciliation_ok
        ):
            try:
                pruned_events = journal.compact_expired_events(retention_days=30)
                if pruned_events is None:
                    self.logger.warning(
                        "[Order Journal] 30-day retention skipped: journal state is not "
                        "provably flat and terminal; preserving all records."
                    )
                elif pruned_events:
                    self.logger.info(
                        f"[Order Journal] 30-day retention removed {pruned_events} expired events "
                        "after verified session completion."
                    )
            except Exception as exc:
                self.logger.warning(
                    f"[Order Journal] 30-day retention skipped; original journal preserved: {exc}"
                )

        if cycles == 0 and not snapshot_verified:
            self.logger.info(
                f"[Session Summary] status={status}, cycles={cycles}, orders_sent={orders_sent}, "
                f"cycle_errors={errors}, flatten_errors={flatten_errors}, "
                f"final_account_snapshot={snapshot_label}, equity=n/a"
            )
            return status

        equity = self.latest_state.get("equity")
        last_eq = self.portfolio_manager.last_equity
        change_str = ""
        if equity is not None:
            equity_value = float(equity)
            if last_eq is not None and last_eq > 0:
                diff = equity_value - last_eq
                pct = (diff / last_eq) * 100.0
                change_str = (
                    f", equity=${equity_value:.2f}, change=${diff:+.2f} ({pct:+.2f}%) "
                    f"vs last_equity=${last_eq:.2f}"
                )
            else:
                change_str = f", equity=${equity_value:.2f}"
        else:
            change_str = ", equity=n/a"

        self.logger.info(
            f"[Session Summary] status={status}, cycles={cycles}, orders_sent={orders_sent}, "
            f"cycle_errors={errors}, flatten_errors={flatten_errors}, "
            f"final_account_snapshot={snapshot_label}{change_str}"
        )
        return status


def _sleep_until(target_dt: datetime, now_fn, sleep_fn) -> None:
    while True:
        now = now_fn()
        if now.tzinfo is None and target_dt.tzinfo is not None:
            now = now.replace(tzinfo=timezone.utc)
        elif now.tzinfo is not None and target_dt.tzinfo is None:
            target_dt = target_dt.replace(tzinfo=timezone.utc)
        diff = (target_dt - now).total_seconds()
        if diff <= 0:
            break
        chunk = min(60.0, diff)
        sleep_fn(chunk)
        if now_fn() == now:
            break


def main(*, settings: Settings | None = None) -> int:
    print("==================================================")
    if settings is None:
        load_dotenv()
        settings = Settings()
    print(f" {settings.trading_mode.upper()} TRADING SESSION MODE ACTIVE")
    print("==================================================")
    lock_path = os.path.join(os.getenv("MM_LOG_DIR", "logs"), "mm_session.lock")
    lock = SessionLock(lock_path)
    if not lock.acquire():
        print(f"Cannot acquire local session lock (another session or file access error): {lock_path}")
        return 4

    try:
        # Broker inventory must be checked before slow first-time discovery.
        bot = LiveMarketBot(defer_discovery=True, settings=settings)
        try:
            res = bot.run_session()
        finally:
            bot.quote_stream.stop()
        status = res.get("status")
        remaining = res.get("remaining", [])
        if remaining:
            print("==================================================")
            print(f" POSITIONS MAY STILL BE OPEN: {remaining}")
            print(" CHECK ALPACA AND CLOSE THEM MANUALLY")
            print("==================================================")

        if status in ("completed", "skipped_market_closed"):
            return 0
        elif status == "halted":
            return 2
        elif status == "flatten_incomplete":
            return 3
        elif status == "error":
            return 3
        elif status == "interrupted":
            return 130
        else:
            return 3
    finally:
        lock.release()


if __name__ == "__main__":
    sys.exit(main())
