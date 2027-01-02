from __future__ import annotations

import logging
from dataclasses import replace
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from math import isfinite
from decimal import Decimal, InvalidOperation
from typing import Any
import socket
import requests
from uuid import uuid4

from dotenv import load_dotenv

from alpaca.trading.client import TradingClient
from alpaca.trading.requests import ReplaceOrderRequest, LimitOrderRequest, MarketOrderRequest, TakeProfitRequest, StopLossRequest, GetOrdersRequest, GetOrderByIdRequest
from alpaca.trading.enums import OrderSide, OrderType, TimeInForce, QueryOrderStatus, OrderClass, AccountStatus
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import StockLatestQuoteRequest
from alpaca.data.enums import DataFeed
from alpaca.common.exceptions import APIError

from money_mintter.config import Settings
from money_mintter.core.logging_storage import create_logging_file_handlers
from money_mintter.core.sip_quote_stream import SIPQuoteStream
from money_mintter.core.order_journal import FillReportingLag, OrderLifecycleJournal, snapshot_order, PROTECTION_RESOLUTIONS
from money_mintter.core.killswitch import KillSwitch
from money_mintter.core.risk import Capacity, allocate, route_cost
from money_mintter.strategy.morning import TradePlan, VERSION, on_grid
from money_mintter.strategy.structure import tick
from money_mintter.core.session_lock import SessionLock
from money_mintter.core.http_timeout import apply_default_timeout
from money_mintter.core.profit_review import ProfitReview, split_sizes, structural_stop, minute, MINUTE
from money_mintter.core.panel import read_sip
from money_mintter.core.morning_session import MorningSession, capacity_from_snapshot
from money_mintter.strategy.morning import NY
from money_mintter.domain import Side
from money_mintter.strategy.structure import plan_valid, quote_spread, reprice_plan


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


def _paper_route(client, settings):
    endpoint = "https://paper-api.alpaca.markets"
    return (settings.trading_mode=="paper" and settings.alpaca_base_url.rstrip("/")==endpoint
            and getattr(client,"_sandbox",False) is True
            and str(getattr(client,"_base_url","")).rstrip("/")==endpoint
            and settings.alpaca_realtime_feed==settings.alpaca_historical_feed=="sip"
            and not settings.alpaca_allow_historical_feed_fallback)


def _create_trading_client(settings: Settings, api_key: str, secret_key: str) -> TradingClient:
    """Create the Alpaca trading client for the explicitly selected account mode."""
    return TradingClient(
        api_key=api_key,
        secret_key=secret_key,
        paper=settings.trading_mode == "paper",
        url_override=settings.alpaca_base_url,
    )


BAR_CLOSE_DELAY_SECONDS = 20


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
        self.setup_states: dict[str, str] = {}
        self.filled_sweeps = set()  # Previous journal format, restart checks only.
        self.runners = {}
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

    def _confirm_exit_group(self, order, client_id, symbol, side, quantity, target, stop, *, split=False):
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
                if split:
                    # The other group can still hold shares on this symbol.
                    legs = _broker_order_field(order,"legs") or []
                    closed = status == "filled" or any(_broker_order_text(x,"status")=="filled" for x in legs)
                    if not closed:
                        expected = quantity - float(_broker_order_field(order,"filled_qty") or 0)
                        if not 0 < expected <= abs(signed):
                            return order, False, "Split exit exceeds remaining position"
                else:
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
        had_inventory = bool(self.verified_positions) or getattr(self,"_has_positions",False)
        self.verified_exits.clear()
        self.verified_positions.clear()
        self.runners.clear()
        try:
            events = journal.read_events()
            # Resolve a crash after PATCH but before its journal acknowledgement,
            # including when the new stop has already closed the position.
            linked = {e["replacement_of"] for e in events if e.get("replacement_of")}
            linked.update(e["old_stop_id"] for e in events if e["event_type"]=="stop_unchanged_closed")
            acknowledged_closes = {e["client_order_id"] for e in events
                                   if e["event_type"] == "unprotected_position_emergency_flatten_submitted"
                                   and e.get("client_order_id")}
            recovered = False
            for item in events:
                if (item["event_type"] == "emergency_close_intent"
                        and item["client_order_id"] not in acknowledged_closes):
                    # Restart recovery is read-only at the broker, even if the POST was lost.
                    close = self.trading_client.get_order_by_client_id(item["client_order_id"])
                    self._record_unwind_ack(close, item)
                    recovered = True
                if (item["event_type"]=="stop_replace_intent" and item["old_stop_id"] not in linked
                        and self._recover_stop(item)):
                    recovered = True
            if recovered:
                events = journal.read_events()
        except Exception as exc:
            self.order_journal_healthy = False
            self.last_order_journal_reconciliation_error = exc
            if self.on_unprotected and had_inventory:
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
                            str(event.get("strategy") or "").strip().lower() in {"ict_v106", VERSION}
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

    def _recover_stop(self, intent):
        """A replacement is real only after a nested read proves the new linkage."""
        prior = intent["previous"]
        pid = prior["protective_order"]["order_id"]
        old = prior["child_orders"][0]["order_id"]
        price = intent["stop_price"]
        symbol = prior["symbol"]
        parent = self.trading_client.get_order_by_id(pid, filter=GetOrderByIdRequest(nested=True))
        children = _broker_order_field(parent,"legs") or []
        if (str(_broker_order_field(parent,"id"))!=pid or len(children)!=1
                or str(_broker_order_field(parent,"group_id"))!=prior["protective_order"]["group_id"]
                or _broker_order_field(parent,"client_order_id")!=prior["client_order_id"]):
            raise ValueError("Runner identity changed")
        child = children[0]
        new = str(_broker_order_field(child,"id"))
        if new==old:
            if not _broker_order_price_matches(child,"stop_price",prior["child_orders"][0]["stop_price"]):
                raise ValueError("Unexpected in-place change to linked stop")
            if (_broker_order_text(child,"status") in ("filled","canceled","expired")
                    and _broker_order_text(parent,"status") in ("filled","canceled","expired")):
                self.order_journal.append("stop_unchanged_closed",symbol=symbol,old_stop_id=old)
            return False
        if str(_broker_order_field(child,"replaces"))!=old:
            raise ValueError("Unproven stop replacement chain")
        if not _broker_order_price_matches(parent,"qty",intent["size"]):
            raise ValueError("Runner quantity changed")
        closed = "filled" in (_broker_order_text(parent,"status"),_broker_order_text(child,"status"))
        remaining = intent["size"]-float(_broker_order_field(parent,"filled_qty") or 0)
        ok, why = _verify_oco_protection_order(
            parent,symbol=symbol,side=prior["protective_order"]["side"],
            quantity=intent["size"] if closed else remaining,closed=closed,
            take_profit_price=prior["protective_order"]["limit_price"],stop_loss_price=price)
        if not ok:
            raise ValueError(why)
        # One durable snapshot makes restart recovery idempotent, even if the
        # response was lost or the new order filled before the next cycle.
        self.order_journal.append("protective_order_submitted",
            **{k:prior[k] for k in ("entry_order","entry_order_id","client_order_id","symbol","portion","setup_id")},
            protective_order=snapshot_order(parent,role_hint="take_profit"),
            child_orders=[snapshot_order(child,parent_order_id=pid,role_hint="stop_loss")],
            effective_stop=price, replacement_of=old)
        self.logger.info("Confirmed structural stop %s %s -> %s at %s",symbol,old,new,price)
        return True

    def manage_runners(self, data, now, settings):
        """Tighten a linked stop only after a fully reconciled first profit."""
        client = self.trading_client
        if (not self.runners or not self.order_journal_healthy or not self.on_unprotected
                or not _paper_route(client,settings)):
            return
        end = minute(now)
        for sym,(prior,first,active,qty) in self.runners.items():
            entry = prior["entry_order"]
            if not entry.get("filled_at"):
                continue
            start = minute(datetime.fromisoformat(entry["filled_at"]))+MINUTE
            if start+3*MINUTE>end or start.astimezone(NY).date()!=end.astimezone(NY).date():
                continue
            d = 1 if entry["side"]=="buy" else -1
            try:
                path = sorted(read_sip(data,[sym],start,end).get(sym,()),key=lambda b:b.timestamp)
                if (len(path)!=(end-start)//MINUTE or
                        any(b.timestamp!=start+i*MINUTE or not isfinite(b.volume) or b.volume<=0
                            for i,b in enumerate(path))):
                    self.logger.info("Runner %s waiting for contiguous SIP bars",sym)
                    continue
                quote = self._get_execution_quote(sym,Side.BUY if d>0 else Side.SELL,path[-1].close,settings)
                if not quote:
                    continue
                _,bid,ask = quote
                move = structural_stop(path,d,float(entry["filled_avg_price"]),first,
                        float(prior["protective_order"]["limit_price"]),active,qty,bid,ask,settings)
                if not move:
                    self.logger.info("Runner %s retaining %s, no defended pivot clears costs and T1",sym,active)
                    continue
                clock = client.get_clock()
                if (not clock.is_open or minute(clock.timestamp)!=end or
                        clock.timestamp>=clock.next_close-timedelta(minutes=settings.flatten_minutes_before_close)):
                    continue
                if self._broker_inventory().get(sym)!=d*qty:
                    continue
            except Exception as exc:
                self.logger.warning("Runner evaluation for %s deferred (%s)",sym,type(exc).__name__)
                continue
            old = prior["child_orders"][0]["order_id"]
            # No cancel/resubmit. Never retry a PATCH against the same child.
            try:
                request = ReplaceOrderRequest(stop_price=move["stop_price"])
                intent = self.order_journal.append("stop_replace_intent",symbol=sym,
                    old_stop_id=old,previous=prior,size=qty,bid=bid,ask=ask,**move)
                self.runners = {}
                try:
                    client.replace_order_by_id(old,request)
                except Exception as exc:
                    self.logger.warning("Rechecking %s stop after %s",sym,type(exc).__name__)
                for attempt in range(4):
                    if attempt:
                        time.sleep(.12)
                    if self._recover_stop(intent):
                        break
                else:
                    self.logger.warning("No new linked stop confirmed for %s, no retry",sym)
                if not self.reconcile_order_journal():
                    return
            except Exception as exc:
                self.order_journal_healthy=False
                self.on_unprotected(f"{sym}: cannot verify structural stop: {exc}")
            return  # Rebuild the inventory and candidate snapshot for the next move.

    def _verify_portions(self, symbol, quantity, entry, groups, intents):
        """Read-only recovery of independently linked protections, counted once per group."""
        side = "sell" if quantity > 0 else "buy"
        first = runner = None
        active = []
        occupied_ids, group_ids = set(), set()
        total = Decimal(0)
        for parent_id, event in groups.items():
            saved = event["protective_order"]
            intent = intents[event["client_order_id"]]
            if event.get("effective_stop") is not None:
                intent = dict(intent,stop_loss_price=event["effective_stop"])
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
            if event.get("portion") in ("first","runner") and (
                    _broker_order_field(order,"client_order_id")!=event["client_order_id"]
                    or event["portion"]!=intent.get("portion")):
                raise ValueError("Exit allocation does not match saved intent")
            if not closed:
                active.append((remaining,float(intent["stop_loss_price"]),float(intent["take_profit_price"])))
                if event.get("portion")=="runner" and remaining==size:
                    runner = event
            elif event.get("portion")=="first" and _broker_order_text(order,"status")=="filled":
                first = (parent_id,size,float(intent["take_profit_price"]))
        if (total != Decimal(str(entry["filled_qty"])) or not active
                or sum(x[0] for x in active) != abs(Decimal(str(quantity)))):
            raise ValueError("Group coverage does not match signed inventory")
        conservative = min if quantity > 0 else max
        stop = conservative(x[1] for x in active)
        self.verified_positions[normalize_symbol(symbol)] = (float(quantity), stop)
        self.verified_exits[symbol] = (stop, conservative(x[2] for x in active))
        if first and runner and len(groups)==2 and self.order_journal:
            events = self.order_journal.read_events()
            reported = sum(Decimal(str(e["qty"])) for e in events
                           if e["event_type"]=="fill" and e.get("order_id")==first[0])
            old = runner["child_orders"][0]["order_id"]
            if reported==first[1] and not any(e.get("old_stop_id")==old for e in events):
                self.runners[symbol]=(runner,first[2],stop,int(abs(quantity)))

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

    @staticmethod
    def _unwind_state(order, intent, expected_id=None, previous=0):
        """A cancel acknowledgement is not proof that a market order stopped filling."""
        oid = str(_broker_order_field(order, "id") or "")
        qty = intent["requested_qty"]
        status = _broker_order_text(order, "status")
        filled = Decimal(str(_broker_order_field(order, "filled_qty")))
        if (not oid or (expected_id is not None and oid != expected_id)
                or _broker_order_field(order, "client_order_id") != intent["client_order_id"]
                or _broker_order_text(order, "symbol").upper() != intent["symbol"]
                or _broker_order_text(order, "side") != intent["side"]
                or _broker_order_text(order, "type") != "market"
                or _broker_order_text(order, "time_in_force") != "day"
                or not _broker_order_price_matches(order, "qty", qty)
                or not filled.is_finite() or not previous <= filled <= qty
                or filled != filled.to_integral_value()
                or (status == "filled") != (filled == qty)
                or status not in {"accepted", "pending_new", "new", "partially_filled",
                                  "pending_cancel", "filled", "canceled", "expired", "rejected"}):
            raise ValueError("Unverifiable market close response")
        return oid, status, int(filled)

    def _record_unwind_ack(self, order, intent):
        state = self._unwind_state(order, intent)
        self.order_journal.append(
            "unprotected_position_emergency_flatten_submitted",
            client_order_id=intent["client_order_id"], symbol=intent["symbol"],
            entry_order_id=intent["entry_order_id"], requested_qty=intent["requested_qty"],
            reason="uneconomic fill",
            emergency_close_order=snapshot_order(order, role_hint="emergency_cleanup"),
        )
        return state

    def _unwind_matches(self, symbol, expected):
        # Order and position endpoints can briefly disagree after an execution.
        for attempt in range(5):
            inventory = self._broker_inventory()
            if (inventory is not None and inventory.get(symbol, 0) == expected
                    and normalize_symbol(symbol) not in self.fetch_open_order_symbols()):
                return True
            if attempt < 4:
                time.sleep(.1)
        return False

    def _unwind_entry(self, symbol, entry_id, size, sign):
        """Close an uneconomic IOC fill. Only terminal, partial progress permits one residual."""
        client = self.trading_client
        side = OrderSide.SELL if sign > 0 else OrderSide.BUY
        remaining = size
        for leg in range(2):
            if not self._unwind_matches(symbol, sign * remaining):
                return False
            cid = "mm-morning-emergency-" + uuid4().hex[:20]
            request = MarketOrderRequest(symbol=symbol, qty=remaining, side=side,
                                         time_in_force=TimeInForce.DAY, client_order_id=cid)
            intent = self.order_journal.append(
                "emergency_close_intent", client_order_id=cid, symbol=symbol,
                entry_order_id=entry_id, requested_qty=remaining, side=side.value,
            )
            try:
                order = client.submit_order(request)
            except Exception:
                # The broker may have accepted the request. Never repeat the POST.
                for attempt in range(3):
                    try:
                        order = client.get_order_by_client_id(cid)
                        break
                    except Exception:
                        if attempt == 2:
                            raise
                        time.sleep(.1)
            oid, status, filled = self._record_unwind_ack(order, intent)
            cancel_sent = False
            poll = 0
            limit = 12
            while poll < limit and status not in {"filled", "canceled", "expired", "rejected"}:
                if (leg == 0 and poll >= 5 and not cancel_sent
                        and status == "partially_filled" and filled):
                    cancel_sent = True
                    limit = max(limit, poll + 6)
                    try:
                        client.cancel_order_by_id(oid)
                    except Exception:
                        # A late fill can win the cancellation race. Read its result.
                        self.logger.warning("Checking uncertain cancellation of %s", oid)
                time.sleep(.1)
                poll += 1
                order = client.get_order_by_id(oid)
                _, status, filled = self._unwind_state(order, intent, oid, filled)
            self.order_journal.append("order_state", order=snapshot_order(
                order, role_hint="emergency_cleanup"))
            if status == "filled":
                return self._unwind_matches(symbol, 0)
            if status not in {"canceled", "expired"} or not filled:
                return False
            remaining -= filled
        return False

    def _attach_exit(self, entry, plan, qty, target, portion):
        """Persist a distinct allocation before a single linked exit request."""
        cid = "mm-morning-oco-"+uuid4().hex[:24]
        side = OrderSide.SELL if plan.side is Side.BUY else OrderSide.BUY
        order = LimitOrderRequest(symbol=plan.symbol,qty=qty,side=side,type=OrderType.LIMIT,
             time_in_force=TimeInForce.DAY, order_class=OrderClass.OCO, client_order_id=cid,
             take_profit=TakeProfitRequest(limit_price=target),
             stop_loss=StopLossRequest(stop_price=plan.stop))
        info = dict(client_order_id=cid, symbol=plan.symbol, entry_order_id=entry["order_id"],
                    entry_order=entry, portion=portion, setup_id=plan.signal.key)
        journal = self.order_journal
        journal.append("protective_order_intent",**info,requested_qty=qty,
                       take_profit_price=target,stop_loss_price=plan.stop)
        try:
            parent = self.trading_client.submit_order(order)
        except Exception as exc:
            if is_broker_rejection(exc):
                journal.append("protective_order_rejected",**info,error=str(exc))
                raise
            # A lost acknowledgement may already have created two working legs.
            journal.append("protective_order_status_uncertain",**info,error=str(exc))
            parent = self.trading_client.get_order_by_client_id(cid)
        parent, ok, why = self._confirm_exit_group(parent,cid,plan.symbol,side,qty,target,plan.stop,
                                                  split=portion!="full")
        snap = snapshot_order(parent,role_hint="take_profit",client_order_id=cid)
        legs = [snapshot_order(x,parent_order_id=snap["order_id"]) for x in
                (_broker_order_field(parent,"legs") or [])]
        journal.append("protective_order_submitted" if ok else "protective_order_status_uncertain",
                       **info,protective_order=snap,child_orders=legs,filled_qty=qty,
                       filled_avg_price=entry["filled_avg_price"],target_source=plan.target_source,
                       error=why)
        if not ok:
            raise RuntimeError(f"Unverified {portion} protection for {plan.symbol}: {why}")
        self.logger.info("Verified %s protection for %s shares=%s target=%s stop=%s",
                         portion,plan.symbol,qty,target,plan.stop)
        return parent

    def submit_morning(self, plan: TradePlan, capacity: Capacity, settings, now):
        """Only for an explicitly armed, reconciled Alpaca paper supervisor."""
        client = self.trading_client
        started = time.monotonic()
        if (not _paper_route(client,settings) or not isinstance(plan,TradePlan)
                or self.order_journal is None or not self.order_journal_healthy
                or self.entry_cutoff is None or self.on_unprotected is None
                or not on_grid(plan.signal.at) or now.utcoffset() is None
                or plan.confirmed.utcoffset() is None or plan.side not in (Side.BUY, Side.SELL)
                or not plan.signal.at < plan.confirmed <= now < plan.signal.expires
                or plan.signal.key in self.order_journal.setup_states()):
            return 0
        account = client.get_account()
        if (account.status != AccountStatus.ACTIVE or account.account_blocked
                or account.trading_blocked or account.trade_suspended_by_user):
            return 0
        equity,power = float(account.equity),float(account.buying_power)
        if not isfinite(equity) or not isfinite(power) or min(equity,power)<=0:
            return 0
        if self.last_equity and equity<=self.last_equity*(1-settings.max_daily_loss_pct):
            self.on_unprotected("Daily loss ceiling reached before submission")
            return 0
        capacity = replace(capacity,equity=min(equity,capacity.equity),
                           buying_power=min(power,capacity.buying_power))
        sym, side_val = plan.symbol, plan.side
        norm_sym = normalize_symbol(sym)
        try:
            inventory = self._broker_inventory()
        except (ValueError, InvalidOperation):
            self.logger.warning("Incomplete broker inventory, refusing new risk")
            return 0
        if inventory is None or set(inventory)!=set(capacity.occupied) or sym in inventory:
            return 0
        if any(self.verified_positions.get(s,(None,))[0]!=q for s,q in inventory.items()):
            return 0
        if self.fetch_open_order_symbols()-capacity.occupied:
            return 0
        asset = client.get_asset(sym)
        if asset.tradable is not True or (side_val is Side.SELL and
                (asset.shortable is not True or asset.easy_to_borrow is not True or account.shorting_enabled is not True)):
            self.logger.info("Skipping %s due to tradability or unavailable borrow",sym)
            return 0
        clock=client.get_clock()
        received=time.monotonic()
        cutoff=min(clock.next_close,self.entry_cutoff,plan.signal.expires,plan.confirmed+timedelta(minutes=1))

        def fresh():
            elapsed=time.monotonic()
            return (clock.is_open and clock.timestamp>=plan.confirmed
                    and max(now+timedelta(seconds=elapsed-started),
                            clock.timestamp+timedelta(seconds=elapsed-received)) < cutoff)

        if not fresh():
            return 0
        alpaca_side = OrderSide.BUY if side_val is Side.BUY else OrderSide.SELL
        client_order_id = "mm-morning-"+uuid4().hex
        journal = self.order_journal
        self.last_submit_failures = 0
        info = dict(client_order_id=client_order_id,symbol=sym)
        original = plan
        quote = self._get_execution_quote(sym,side_val,original.entry,settings)
        # The first intent reserves the setup. Price revisions use that same ID
        # and are durable before the only POST, never a cancel-and-resubmit.
        reserved = False
        for revision in range(3):
            if not quote or not fresh():
                reason = "missing_or_late_quote"
                break
            executable,bid,ask = quote
            spread = quote_spread(bid,ask)
            plan, reason = reprice_plan(original,spread,settings)
            if plan is None:
                break
            entry_limit_price = tick(executable,plan.signal.sign)
            tp_price,sl_price = plan.target,plan.stop
            if (tick(sl_price,1)!=sl_price or tick(tp_price,1)!=tp_price
                    or (side_val is Side.BUY and sl_price>bid-.01+1e-9)
                    or (side_val is Side.SELL and sl_price<ask+.01-1e-9)):
                reason = "stop_clearance"
                break
            decision = allocate(plan,entry_limit_price,spread,capacity,settings,ask=ask)
            if not decision.approved:
                reason = decision.reason
                break
            qty = int(decision.quantity)
            request = LimitOrderRequest(symbol=sym,qty=qty,side=alpaca_side,type=OrderType.LIMIT,
                                        time_in_force=TimeInForce.IOC,limit_price=entry_limit_price,
                                        client_order_id=client_order_id)
            try:
                journal.append("entry_repriced" if revision else "entry_intent",
                    **info,strategy=VERSION,plan_version=1,origin="paper",revision=revision,
                    setup_id=plan.signal.key,pattern=plan.signal.pattern.value,side=side_val.value,
                    observed_at=plan.signal.at.isoformat(),signal_timestamp=plan.confirmed.isoformat(),
                    expires=cutoff.isoformat(),quantity=qty,signal_entry_price=plan.entry,
                    buying_power_required=decision.buying_power_required,
                    executable_reference_price=entry_limit_price,limit_price=entry_limit_price,bid=bid,ask=ask,
                    stop_price=sl_price,stop_source=plan.invalidation_source,target_price=tp_price,
                    target_source=plan.target_source,extension=plan.extension,
                    reward_risk=abs(tp_price-entry_limit_price)/abs(entry_limit_price-sl_price),
                    estimated_round_trip_cost_per_share_usd=route_cost(settings,qty,max(tp_price,sl_price),spread)/qty,
                    estimated_commission_per_order_usd=settings.commission_per_order_usd,
                    estimated_commission_per_share_usd=settings.commission_per_share_usd,
                    estimated_exit_spread_per_share_usd=spread/2,
                    estimated_exit_slippage_per_share_usd=max(tp_price,sl_price)*settings.paper_slippage_bps/10000)
            except Exception:
                self.order_journal_healthy = False
                self.logger.exception("Cannot persist entry terms. No order submitted")
                if not revision:
                    return 0
                reason = "revision_write_failed"
                break
            reserved = True
            current = self._get_execution_quote(sym,side_val,original.entry,settings)
            if not current or not fresh():
                reason = "missing_or_late_quote"
                break
            if current == quote:
                reason = None
                break
            quote,reason = current,"unstable_quote"
        if reason is not None:
            self.logger.info("Skipping %s at final quote: %s",sym,reason)
            if reserved:
                journal.append("entry_submission_aborted",**info,reason=reason)
            return 0

        acknowledged=False
        try:
            submitted_order=client.submit_order(request)
            acknowledged=True
            entry_order_id=getattr(submitted_order,"id",None)
            if not entry_order_id:
                raise RuntimeError("IOC missing order ID")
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

            def _append_unprotected(reason):
                self.order_journal_healthy=False
                self.last_submit_failures+=1
                self.logger.critical("Unresolved %s: %s",sym,reason)
                self.on_unprotected(reason)

            final_entry_order, entry_terminal = _wait_for_ioc_terminal(submitted_order)
            if (not entry_order_id or str(getattr(final_entry_order,"id",None))!=str(entry_order_id)
                    or not _broker_order_price_matches(final_entry_order,"qty",qty)
                    or getattr(final_entry_order,"symbol",None)!=sym
                    or getattr(final_entry_order,"side",None)!=alpaca_side
                    or getattr(final_entry_order,"client_order_id",None)!=client_order_id):
                raise RuntimeError("IOC response identity mismatch")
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

            if not entry_terminal or not isfinite(filled_quantity) or not 0<=filled_quantity<=qty:
                _append_unprotected("Unresolved order status or invalid fill size")
                return 0
            if not filled_quantity:
                journal.append("entry_order_unfilled",**info,status=entry_status,requested_qty=qty)
                return 0
            price=fill_average_price
            if (not filled_quantity.is_integer() or not isfinite(price) or price<=0
                    or plan.signal.sign*(price-entry_limit_price)>1e-8
                    or not plan_valid(plan,price,settings)):
                _append_unprotected("Unexpected fill quantity, price or geometry")
                return 0
            size=int(filled_quantity)
            cost=route_cost(settings,size,max(tp_price,sl_price),spread)
            budget=min(capacity.equity*settings.risk_per_trade_pct,
                       capacity.equity*settings.max_portfolio_risk_pct-capacity.open_risk)
            if (size*abs(tp_price-price)<cost*settings.min_gross_to_cost_multiple
                    or size*abs(price-sl_price)+cost>budget):
                if not self._unwind_entry(sym, str(entry_order_id), size, plan.signal.sign):
                    _append_unprotected("Economic unwind still unverified")
                return 0
            entry=snapshot_order(final_entry_order,role_hint="entry",client_order_id=client_order_id)
            parts, reason = split_sizes(plan,size,price,spread,settings,budget)
            protection_started = time.monotonic()
            if len(parts)==1:
                self._attach_exit(entry,plan,size,tp_price,"full")
            else:
                # Protect the larger allocation first. Never submit a second
                # full-size order, even if an acknowledgement is lost.
                first, runner = parts
                far = self._attach_exit(entry,plan,runner,plan.extension,"runner")
                near = self._attach_exit(entry,plan,first,tp_price,"first")
                if any(str(_broker_order_field(far,k)) == str(_broker_order_field(near,k))
                       for k in ("id","group_id")):
                    raise RuntimeError("Broker reused a split exit group")
                inventory = self._broker_inventory()
                if inventory is None:
                    raise RuntimeError("Missing signed inventory after split")
                remaining = inventory.get(sym,0)
                if remaining:
                    if remaining*plan.signal.sign <= 0:
                        raise RuntimeError("Inventory reversed during split")
                    self._check_open_ioc_protection(journal)
                elif norm_sym in self.fetch_open_order_symbols():
                    raise RuntimeError("Orphan orders after split")
            journal.append("exit_allocation",**info,entry_order_id=entry["order_id"],
                           sizes=parts, policy=reason, first_fraction=parts[0]/size,
                           protection_check_ms=round(1000*(time.monotonic()-protection_started),1))
            return 1
        except Exception as exc:
            if not acknowledged and is_broker_rejection(exc):
                journal.append("entry_submission_rejected",**info,error=str(exc))
                return 0
            self.order_journal_healthy=False
            self.on_unprotected(f"{sym}: order outcome uncertain: {exc}")
            journal.append("protection_incident" if acknowledged else "entry_submission_uncertain",
                           **info,error=str(exc))
            return 0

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
    """Master Supervise the dedicated paper account and run the morning strategy."""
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

        if self.settings.trading_mode != "paper" or self.settings.alpaca_base_url.rstrip("/") != "https://paper-api.alpaca.markets":
            raise ValueError("Only Alpaca paper sessions are supported")
        self.logger.info("Morning session %s, paper only. No leverage. Maximum positions %s",
                         VERSION,self.settings.max_open_positions)
        api_key = self.settings.alpaca_api_key or os.getenv("APCA_API_KEY_ID", "") or os.getenv("APCA_API_KEY", "")
        secret_key = self.settings.alpaca_secret_key or os.getenv("APCA_SECRET_KEY", "") or os.getenv("APCA_API_SECRET", "")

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

        self.morning = None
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

        self._outage_start: datetime | None = None
        self._last_outage_log_time: datetime | None = None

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

        reconciled = self.portfolio_manager.reconcile_order_journal()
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


        manager = self.portfolio_manager
        empty = dict(evaluated=0,signals=0,orders_sent=0)
        if not reconciled or not manager.order_journal_healthy:
            return empty
        if getattr(manager,"runners",None):
            manager.manage_runners(self.stock_client,now_utc,self.settings)
            if self.kill_switch.tripped or not manager.order_journal_healthy:
                return dict(empty,halted=self.kill_switch.tripped)
        if monitor_only:
            return empty
        local = now_utc.astimezone(NY)
        if local.hour>=12:
            return empty  # Protection and account checks above continue through flatten.
        if self.morning is None:
            if open_positions or locked_normalized:
                return empty
            self.morning = MorningSession.start(self.trading_client,self.stock_client,self.settings,self.logger)
            # Never trade an old snapshot after lengthy monthly discovery.
            refreshed = self.trading_client.get_clock()
            if not refreshed.is_open or refreshed.timestamp.replace(second=0,microsecond=0)!=now_utc.replace(second=0,microsecond=0):
                return empty
            now_utc = refreshed.timestamp
        if now_utc < self.morning.window.opening+timedelta(minutes=30):
            return empty

        def refresh():
            _,equity,power,positions,_,locked=manager.fetch_account_and_positions()
            self.kill_switch.check_daily_loss(manager.last_equity,equity)
            if self.kill_switch.tripped or not manager.reconcile_order_journal():
                return None
            return capacity_from_snapshot(manager,self.settings,equity,power,positions,
                                          set(locked)|manager.fetch_open_order_symbols())

        capacity=capacity_from_snapshot(manager,self.settings,account_equity,buying_power,
                                        open_positions,locked_normalized)
        if capacity is None:
            self.logger.warning("Working orders or quantity changes awaiting broker reconciliation")
            return empty
        return self.morning.cycle(manager,self.stock_client,now_utc,capacity,refresh,
                                  lambda:self.kill_switch.tripped)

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
                    clk = None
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
                if isinstance(getattr(self, "quote_stream", None), SIPQuoteStream):
                    stamp = getattr(clk, "timestamp", None) if clk is not None else None
                    if isinstance(stamp, datetime) and stamp.utcoffset() is not None:
                        now = max(now, stamp)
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
    if settings.trading_mode!="paper" or settings.alpaca_base_url.rstrip("/")!="https://paper-api.alpaca.markets":
        print("Only the Alpaca paper endpoint is supported.")
        return 2
    print(f" ALPACA PAPER SESSION | {VERSION} | 500-stock panel")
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
