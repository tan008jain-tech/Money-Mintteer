from __future__ import annotations

import logging
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace
import pytest

from money_mintter.core.live_bot import LivePortfolioManager


class FakeQuoteClient:
    def __init__(self, prices=None, *, age_seconds=0.0, quote_overrides=None):
        self.prices = prices or {}
        self.age_seconds = age_seconds
        self.quote_overrides = quote_overrides or {}

    def get_stock_latest_quote(self, request):
        timestamp = datetime.now(timezone.utc) - timedelta(seconds=self.age_seconds)
        quotes = {}
        for symbol in request.symbol_or_symbols:
            if symbol in self.quote_overrides:
                bid, ask = self.quote_overrides[symbol]
            else:
                mid = self.prices.get(symbol, 100.0)
                bid, ask = mid - 0.01, mid + 0.01
            quotes[symbol] = SimpleNamespace(
                timestamp=timestamp,
                bid_price=bid,
                ask_price=ask,
            )
        return quotes


class FakeExecutionTradingClient:
    """Minimal broker fake for terminal IOC entries and filled-quantity OCO protection."""

    def __init__(
        self,
        *,
        entry_status: str = "filled",
        filled_qty: str | None = None,
        filled_avg_price: str | None = None,
        protection_mode: str = "verified",
    ) -> None:
        self.entry_status = entry_status
        self.filled_qty = filled_qty
        self.filled_avg_price = filled_avg_price
        self.protection_mode = protection_mode
        self.requests = []
        self.orders = {}
        self.cancelled = []
        self.entry_count = 0
        self.oco_count = 0
        self.emergency_count = 0

    def get_asset(self, symbol):
        return SimpleNamespace(tradable=True, shortable=True, easy_to_borrow=True)

    def get_account(self):
        return SimpleNamespace(shorting_enabled=True)

    def submit_order(self, request):
        self.requests.append(request)
        order_class = getattr(request, "order_class", None)
        order_class_value = (
            order_class.value if hasattr(order_class, "value") else str(order_class or "")
        ).lower()
        client_order_id = str(getattr(request, "client_order_id", "") or "")

        if order_class_value == "oco":
            self.oco_count += 1
            order_id = f"oco-order-{self.oco_count}"
            group_id = f"oco-group-{self.oco_count}"
            if self.protection_mode == "reject":
                raise ValueError("Order rejected by broker: OCO not accepted")

            request_side = str(getattr(request.side, "value", request.side)).lower()
            child_side = request.side
            child_qty = float(request.qty)
            child_stop = float(request.stop_loss.stop_price)
            child_group_id = group_id
            child_role = "stop_loss"
            child_type = "stop"
            parent_role = "take_profit"
            parent_target = float(request.take_profit.limit_price)

            if self.protection_mode == "bad_child_side":
                child_side = "buy" if request_side == "sell" else "sell"
            elif self.protection_mode == "bad_child_qty":
                child_qty += 1.0
            elif self.protection_mode == "bad_group_id":
                child_group_id = f"{group_id}-mismatch"
            elif self.protection_mode == "bad_child_stop":
                child_stop += 0.01
            elif self.protection_mode == "bad_child_type":
                child_type = "limit"
            elif self.protection_mode == "bad_child_role":
                child_role = "take_profit"
            elif self.protection_mode == "bad_parent_role":
                parent_role = "stop_loss"
            elif self.protection_mode == "bad_parent_target":
                parent_target += 0.01

            legs = []
            if self.protection_mode != "unverified":
                legs = [
                    SimpleNamespace(
                        id=f"{order_id}-sl", order_class="oco", filled_qty="0",
                        status="new",
                        group_id=child_group_id,
                        group_role=child_role,
                        symbol=request.symbol,
                        side=child_side,
                        type=child_type,
                        qty=str(child_qty),
                        stop_price=str(child_stop),
                        time_in_force=request.time_in_force,
                    )
                ]
            protection = SimpleNamespace(
                id=order_id, client_order_id=client_order_id, filled_qty="0",
                status="new",
                group_id=group_id,
                group_role=parent_role,
                symbol=request.symbol,
                side=request.side,
                type="limit",
                qty=str(request.qty),
                limit_price=str(parent_target),
                time_in_force=request.time_in_force,
                order_class="oco",
                legs=legs,
            )
            for leg in legs or []:
                self.orders[leg.id] = leg
            self.orders[order_id] = protection
            return protection

        if client_order_id.startswith("mm-morning-emergency-"):
            self.emergency_count += 1
            order_id = f"emergency-close-{self.emergency_count}"
            emergency = SimpleNamespace(
                id=order_id,
                status="accepted",
                filled_qty="0",
                order_class="simple",
                legs=None,
            )
            self.orders[order_id] = emergency
            return emergency

        self.entry_count += 1
        order_id = f"entry-order-{self.entry_count}"
        fill_qty = self.filled_qty
        if fill_qty is None:
            fill_qty = str(request.qty) if self.entry_status == "filled" else "0"
        avg_price = self.filled_avg_price
        if avg_price is None and float(fill_qty) > 0:
            avg_price = str(getattr(request, "limit_price", 100.0))
        entry = SimpleNamespace(
            id=order_id, symbol=request.symbol, side=request.side, qty=request.qty,
            client_order_id=client_order_id, type="limit", time_in_force="ioc",
            filled_at=datetime(2026,12,1,15,1,6,tzinfo=timezone.utc) if float(fill_qty) else None,
            status=self.entry_status,
            filled_qty=fill_qty,
            filled_avg_price=avg_price if float(fill_qty) > 0 else None,
            order_class="simple",
            legs=None,
        )
        self.orders[order_id] = entry
        return entry

    def get_order_by_id(self, order_id, filter=None):
        return self.orders[order_id]

    def cancel_order_by_id(self, order_id):
        self.cancelled.append(order_id)
        order = self.orders[order_id]
        order.status = "canceled"
        return order


def test_open_order_reconciliation_fails_closed_on_missing_symbol() -> None:
    logger = logging.getLogger("missing_open_order_symbol")
    client = SimpleNamespace(
        get_orders=lambda request: [
            SimpleNamespace(id="unknown-order", symbol=None)
        ]
    )
    pm = LivePortfolioManager(client, logger)

    with pytest.raises(RuntimeError, match="missing or invalid symbol"):
        pm.fetch_open_order_symbols()
