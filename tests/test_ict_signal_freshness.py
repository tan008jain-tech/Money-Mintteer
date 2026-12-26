from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from money_mintter.config import Settings
from money_mintter.core.live_bot import LivePortfolioManager
from money_mintter.domain import Side
from money_mintter.strategy.ict.integration import (
    ICTExecutionInstruction,
    ICTDeduplicationTracker,
    MAX_ICT_SIGNAL_AGE_SECONDS,
)


class QuoteClient:
    def __init__(self) -> None:
        self.calls = 0

    def get_stock_latest_quote(self, request):
        self.calls += 1
        now = datetime.now(timezone.utc)
        return {
            symbol: SimpleNamespace(
                timestamp=now,
                bid_price=99.99,
                ask_price=100.01,
            )
            for symbol in request.symbol_or_symbols
        }


class Broker:
    def __init__(self) -> None:
        self.submissions = 0
        self.requests = []
        self.oco_submissions = 0

    def submit_order(self, request):
        self.requests.append(request)
        order_class = getattr(request, "order_class", None)
        order_class_value = (
            order_class.value if hasattr(order_class, "value") else str(order_class or "")
        ).lower()
        if order_class_value == "oco":
            self.oco_submissions += 1
            order_id = f"protective-order-{self.oco_submissions}"
            group_id = f"oco-group-{self.oco_submissions}"
            return SimpleNamespace(
                id=order_id,
                status="new",
                group_id=group_id,
                group_role="take_profit",
                symbol=request.symbol,
                side=request.side,
                type="limit",
                qty=str(request.qty),
                limit_price=str(request.take_profit.limit_price),
                time_in_force=request.time_in_force,
                order_class="oco",
                legs=[
                    SimpleNamespace(
                        id=f"{order_id}-sl",
                        status="new",
                        group_id=group_id,
                        group_role="stop_loss",
                        symbol=request.symbol,
                        side=request.side,
                        type="stop",
                        qty=str(request.qty),
                        stop_price=str(request.stop_loss.stop_price),
                        time_in_force=request.time_in_force,
                    )
                ],
            )

        self.submissions += 1
        return SimpleNamespace(
            id=f"parent-order-{self.submissions}",
            client_order_id=getattr(request, "client_order_id", None),
            status="filled",
            filled_qty=str(request.qty),
            filled_avg_price=str(request.limit_price),
            order_class="simple",
            legs=None,
        )


def _instruction(
    timestamp: datetime,
    *,
    entry: float = 100.0,
    stop: float = 98.0,
    target: float = 105.0,
    zone_top: float = 101.0,
    zone_bot: float = 99.0,
) -> ICTExecutionInstruction:
    return ICTExecutionInstruction(
        symbol="AAPL",
        side=Side.BUY,
        entry_price=entry,
        stop_price=stop,
        target_price=target,
        risk_pts=abs(entry - stop),
        timestamp=timestamp,
        timestamp_ns=1_000_000,
        zone_type="disp_fvg",
        score=4,
        zone_top=zone_top,
        zone_bot=zone_bot,
        reason="signal_freshness_test",
    )


def _manager():
    quotes = QuoteClient()
    broker = Broker()
    manager = LivePortfolioManager(
        broker,
        logging.getLogger("ict_signal_freshness"),
        stock_client=quotes,
    )
    return manager, quotes, broker


@pytest.mark.parametrize("age_seconds", [0.0, 120.0, 299.9])
def test_fresh_ict_instruction_can_reach_broker(age_seconds: float, monkeypatch) -> None:
    monkeypatch.setenv("MAX_PORTFOLIO_RISK_PCT", "3")
    now = datetime.now(timezone.utc)
    manager, quotes, broker = _manager()

    sent = manager.submit_ict_instructions(
        [_instruction(now - timedelta(seconds=age_seconds))],
        set(),
        100_000.0,
        Settings(),
        execution_time_utc=now,
    )

    assert sent == 1
    assert quotes.calls == 1
    assert broker.submissions == 1


@pytest.mark.parametrize(
    "age_seconds",
    [MAX_ICT_SIGNAL_AGE_SECONDS, 301.0, 900.0, 3600.0, 14_400.0],
)
def test_expired_ict_instruction_is_rejected_before_quote_or_submit(
    age_seconds: float,
    monkeypatch,
) -> None:
    monkeypatch.setenv("MAX_PORTFOLIO_RISK_PCT", "3")
    now = datetime.now(timezone.utc)
    manager, quotes, broker = _manager()

    sent = manager.submit_ict_instructions(
        [_instruction(now - timedelta(seconds=age_seconds))],
        set(),
        100_000.0,
        Settings(),
        execution_time_utc=now,
    )

    assert sent == 0
    assert quotes.calls == 0
    assert broker.submissions == 0


def test_newest_valid_instruction_for_symbol_is_selected_first(monkeypatch) -> None:
    monkeypatch.setenv("MAX_PORTFOLIO_RISK_PCT", "3")
    now = datetime.now(timezone.utc)
    manager, _quotes, broker = _manager()
    older = _instruction(
        now - timedelta(seconds=180), target=105.0, zone_top=101.0, zone_bot=99.0
    )
    newer = _instruction(
        now - timedelta(seconds=30), target=106.0, zone_top=102.0, zone_bot=100.0
    )

    sent = manager.submit_ict_instructions(
        [older, newer],
        set(),
        100_000.0,
        Settings(),
        execution_time_utc=now,
    )

    assert sent == 1
    assert broker.submissions == 1
    assert broker.requests[1].take_profit.limit_price == pytest.approx(106.0)


def test_rejected_newest_instruction_does_not_consume_symbol_opportunity(monkeypatch) -> None:
    monkeypatch.setenv("MAX_PORTFOLIO_RISK_PCT", "3")
    now = datetime.now(timezone.utc)
    manager, _quotes, broker = _manager()
    older = _instruction(
        now - timedelta(seconds=120), entry=100.0, stop=98.0, target=105.0,
        zone_top=101.0, zone_bot=99.0,
    )
    newer = _instruction(
        now - timedelta(seconds=20), entry=110.0, stop=108.0, target=115.0,
        zone_top=111.0, zone_bot=109.0,
    )

    sent = manager.submit_ict_instructions(
        [older, newer],
        set(),
        100_000.0,
        Settings(),
        execution_time_utc=now,
    )

    assert sent == 1
    assert broker.submissions == 1
    assert broker.requests[1].take_profit.limit_price == pytest.approx(105.0)


def test_future_ict_instruction_is_rejected_before_quote_or_submit() -> None:
    now = datetime.now(timezone.utc)
    manager, quotes, broker = _manager()

    sent = manager.submit_ict_instructions(
        [_instruction(now + timedelta(seconds=1))],
        set(),
        100_000.0,
        Settings(),
        execution_time_utc=now,
    )

    assert sent == 0
    assert quotes.calls == 0
    assert broker.submissions == 0


def test_naive_ict_instruction_timestamp_is_rejected_before_quote_or_submit() -> None:
    now = datetime.now(timezone.utc)
    manager, quotes, broker = _manager()

    sent = manager.submit_ict_instructions(
        [_instruction(now.replace(tzinfo=None))],
        set(),
        100_000.0,
        Settings(),
        execution_time_utc=now,
    )

    assert sent == 0
    assert quotes.calls == 0
    assert broker.submissions == 0


def test_naive_execution_time_fails_closed() -> None:
    manager, quotes, broker = _manager()

    sent = manager.submit_ict_instructions(
        [_instruction(datetime.now(timezone.utc))],
        set(),
        100_000.0,
        Settings(),
        execution_time_utc=datetime.now(),
    )

    assert sent == 0
    assert quotes.calls == 0
    assert broker.submissions == 0


def test_fresh_signal_still_fails_when_live_quote_exceeds_price_deviation() -> None:
    now = datetime.now(timezone.utc)
    manager, quotes, broker = _manager()
    tracker = ICTDeduplicationTracker()

    # The quote is valid but too far from the signal's reference price.
    manager.stock_client.get_stock_latest_quote = lambda request: {
        "AAPL": SimpleNamespace(
            timestamp=datetime.now(timezone.utc),
            bid_price=120.0,
            ask_price=120.01,
        )
    }

    sent = manager.submit_ict_instructions(
        [_instruction(now - timedelta(seconds=60))],
        set(),
        100_000.0,
        Settings(),
        dedup_tracker=tracker,
        execution_time_utc=now,
    )

    assert sent == 0
    assert broker.submissions == 0
    assert not tracker.is_executed("AAPL", "bull", "disp_fvg", 101.0, 99.0)
    assert not tracker.is_pending("AAPL", "bull", "disp_fvg", 101.0, 99.0)


def test_fresh_instruction_still_requires_a_fresh_execution_quote() -> None:
    now = datetime.now(timezone.utc)
    manager, _quotes, broker = _manager()
    manager.stock_client.get_stock_latest_quote = lambda request: {
        "AAPL": SimpleNamespace(
            timestamp=now - timedelta(seconds=11),
            bid_price=99.99,
            ask_price=100.01,
        )
    }

    sent = manager.submit_ict_instructions(
        [_instruction(now - timedelta(seconds=60))],
        set(),
        100_000.0,
        Settings(),
        execution_time_utc=now,
    )

    assert sent == 0
    assert broker.submissions == 0


def test_signal_expires_while_waiting_for_quote(monkeypatch):
    now = datetime.now(timezone.utc)
    manager, quotes, broker = _manager()
    clock = [0.]
    monkeypatch.setattr("money_mintter.core.live_bot.time.monotonic", lambda: clock[0])
    def delayed_quote(*args):
        clock[0] += 2
        return 100., 99.99, 100.
    manager._get_execution_quote = delayed_quote
    manager.submit_ict_instructions([_instruction(now - timedelta(seconds=299))], set(),
                                    100000., Settings(), execution_time_utc=now)
    assert not broker.requests


def test_expired_after_intent_write_does_not_leave_pending_order(monkeypatch, tmp_path):
    from money_mintter.core.order_journal import OrderLifecycleJournal

    manager, _, broker = _manager()
    manager.order_journal = journal = OrderLifecycleJournal(tmp_path / "expiry.jsonl")
    clock = [0.]
    monkeypatch.setattr("money_mintter.core.live_bot.time.monotonic", lambda: clock[0])
    append = journal.append

    def slow_write(kind, **payload):
        result = append(kind, **payload)
        if kind == "entry_intent":
            clock[0] += 2
        return result

    monkeypatch.setattr(journal, "append", slow_write)
    tracker = ICTDeduplicationTracker()
    now = datetime.now(timezone.utc)
    manager.submit_ict_instructions([_instruction(now - timedelta(seconds=299))], set(),
                                    100000., Settings(), execution_time_utc=now, dedup_tracker=tracker)
    assert not broker.requests
    assert not tracker.pending_symbols
    assert not journal.has_unresolved_entry_intents()
    assert [e["event_type"] for e in journal.read_events()] == ["entry_intent", "entry_submission_aborted"]
