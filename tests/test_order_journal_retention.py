from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from money_mintter.core.order_journal import OrderLifecycleJournal


def _append_closed_trade(
    journal: OrderLifecycleJournal,
    label: str,
    symbol: str,
    trade_time: datetime,
) -> None:
    entry_id = f"entry-{label}"
    take_profit_id = f"tp-{label}"
    stop_loss_id = f"sl-{label}"
    client_order_id = f"mm-ict-{label}"

    journal.append(
        "entry_order_submitted",
        client_order_id=client_order_id,
        symbol=symbol,
        parent_order={
            "order_id": entry_id,
            "client_order_id": client_order_id,
            "symbol": symbol,
            "side": "buy",
            "order_role": "entry",
            "status": "filled",
            "qty": "1",
            "filled_qty": "1",
            "time_in_force": "day",
        },
        child_orders=[
            {
                "order_id": take_profit_id,
                "symbol": symbol,
                "side": "sell",
                "order_role": "take_profit",
                "status": "filled",
                "qty": "1",
                "filled_qty": "1",
                "time_in_force": "day",
            },
            {
                "order_id": stop_loss_id,
                "symbol": symbol,
                "side": "sell",
                "order_role": "stop_loss",
                "status": "canceled",
                "qty": "1",
                "filled_qty": "0",
                "time_in_force": "day",
            },
        ],
    )
    journal.append(
        "fill",
        fill_id=f"fill-entry-{label}",
        order_id=entry_id,
        symbol=symbol,
        side="buy",
        qty="1",
        price="100",
        transaction_time=trade_time.isoformat(),
    )
    journal.append(
        "fill",
        fill_id=f"fill-exit-{label}",
        order_id=take_profit_id,
        symbol=symbol,
        side="sell",
        qty="1",
        price="101",
        transaction_time=(trade_time + timedelta(minutes=5)).isoformat(),
    )


def _age_submission_event(path, client_order_id: str, timestamp: datetime) -> None:
    lines = path.read_text(encoding="utf-8").splitlines()
    rewritten = []
    for line in lines:
        event = json.loads(line)
        if event.get("client_order_id") == client_order_id:
            event["recorded_at"] = timestamp.isoformat()
        rewritten.append(json.dumps(event, separators=(",", ":")))
    path.write_text("\n".join(rewritten) + "\n", encoding="utf-8")


def test_compaction_keeps_recent_history_and_prunes_expired_closed_sessions(tmp_path):
    journal_path = tmp_path / "order_lifecycle.jsonl"
    journal = OrderLifecycleJournal(journal_path)
    old_time = datetime(2026, 10, 1, 14, 0, tzinfo=timezone.utc)
    recent_time = datetime(2026, 11, 20, 14, 0, tzinfo=timezone.utc)

    _append_closed_trade(journal, "old", "OLD", old_time)
    _append_closed_trade(journal, "recent", "NEW", recent_time)
    _age_submission_event(journal_path, "mm-ict-old", old_time)

    removed = journal.compact_expired_events(
        retention_days=30,
        now=datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc),
    )

    assert removed == 3
    events = journal.read_events()
    assert len(events) == 3
    assert {event.get("fill_id") for event in events if event["event_type"] == "fill"} == {
        "fill-entry-recent",
        "fill-exit-recent",
    }
    assert all(event.get("client_order_id") != "mm-ict-old" for event in events)
    assert not list(tmp_path.glob("*.tmp"))


def test_compaction_preserves_history_when_money_mintter_position_is_open(tmp_path):
    journal_path = tmp_path / "order_lifecycle.jsonl"
    journal = OrderLifecycleJournal(journal_path)
    old_time = datetime(2026, 10, 1, 14, 0, tzinfo=timezone.utc)
    journal.append(
        "entry_order_submitted",
        client_order_id="mm-ict-open",
        parent_order={
            "order_id": "entry-open",
            "client_order_id": "mm-ict-open",
            "symbol": "OPEN",
            "side": "buy",
            "order_role": "entry",
            "status": "filled",
            "qty": "1",
            "filled_qty": "1",
            "time_in_force": "day",
        },
        child_orders=[],
    )
    journal.append(
        "fill",
        fill_id="fill-open",
        order_id="entry-open",
        symbol="OPEN",
        side="buy",
        qty="1",
        price="100",
        transaction_time=old_time.isoformat(),
    )
    _age_submission_event(journal_path, "mm-ict-open", old_time)
    before = journal_path.read_bytes()

    removed = journal.compact_expired_events(
        retention_days=30,
        now=datetime(2026, 12, 3, tzinfo=timezone.utc),
    )

    assert removed is None
    assert journal_path.read_bytes() == before
    assert journal.owned_position_quantities()


def test_compaction_preserves_history_when_entry_intent_is_unresolved(tmp_path):
    journal_path = tmp_path / "order_lifecycle.jsonl"
    journal = OrderLifecycleJournal(journal_path)
    journal.append(
        "entry_intent",
        client_order_id="mm-ict-uncertain",
        symbol="UNCERTAIN",
    )
    before = journal_path.read_bytes()

    removed = journal.compact_expired_events(
        retention_days=30,
        now=datetime(2026, 12, 3, tzinfo=timezone.utc),
    )

    assert removed is None
    assert journal_path.read_bytes() == before


def test_compaction_preserves_history_when_order_is_not_terminal(tmp_path):
    journal_path = tmp_path / "order_lifecycle.jsonl"
    journal = OrderLifecycleJournal(journal_path)
    journal.append(
        "entry_order_submitted",
        client_order_id="mm-ict-pending",
        parent_order={
            "order_id": "entry-pending",
            "client_order_id": "mm-ict-pending",
            "symbol": "PENDING",
            "side": "buy",
            "order_role": "entry",
            "status": "new",
            "qty": "1",
            "filled_qty": "0",
            "time_in_force": "day",
        },
        child_orders=[],
    )
    before = journal_path.read_bytes()

    removed = journal.compact_expired_events(
        retention_days=30,
        now=datetime(2026, 12, 3, tzinfo=timezone.utc),
    )

    assert removed is None
    assert journal_path.read_bytes() == before
