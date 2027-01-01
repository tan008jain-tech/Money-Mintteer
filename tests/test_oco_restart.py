"""Synthetic broker responses only. No paper credentials or captured order IDs."""
from copy import deepcopy
from datetime import datetime, timezone
import logging
from types import SimpleNamespace

import pytest
from alpaca.trading.enums import OrderSide, OrderStatus

from money_mintter.config import Settings
from money_mintter.core.live_bot import LivePortfolioManager, _verify_oco_protection_order
from money_mintter.core.order_journal import OrderLifecycleJournal, snapshot_order
from money_mintter.domain import Side
from money_mintter.main import reconcile_for_restart


def group(side="buy"):
    common = dict(symbol="XYZ", side=side, qty="1", filled_qty="0", group_id="group",
                  order_class="oco", time_in_force="day")
    stop = dict(common, id="stop", type="stop", group_role="stop_loss",
                stop_price="102" if side == "buy" else "98", status=OrderStatus.HELD)
    return dict(common, id="parent", client_order_id="mm-ict-oco-a", type="limit",
                group_role="take_profit", limit_price="95" if side == "buy" else "105",
                status="new", legs=[stop])


@pytest.mark.parametrize("side", [OrderSide.BUY, OrderSide.SELL])
@pytest.mark.parametrize("change", [
    {}, {"group_id": "wrong"}, {"status": "rejected"}, {"order_class": "simple"},
    {"qty": "2"}, {"filled_qty": None}, {"filled_qty": "1"}, {"stop_price": "103"},
    {"parent_order_id": "other"}, {"group_role": "entry"}, {"type": "limit"}, {"id": "different"},
])
def test_held_needs_verified_nested_stop(side, change):
    first = group(side.value)
    nested = deepcopy(first)
    nested["legs"][0].update(change)
    reads = []

    def read(order_id, filter):
        reads.append((order_id, filter.nested))
        return nested

    manager = LivePortfolioManager(SimpleNamespace(get_order_by_id=read), logging.getLogger())
    _, ok, _ = manager._confirm_exit_group(
        first, first["client_order_id"], "XYZ", side, 1, first["limit_price"], first["legs"][0]["stop_price"]
    )
    assert ok == (not change)
    assert reads == [("parent", True)]


class Broker:
    def __init__(self):
        self.positions, self.open_orders = [], []
        self.parent = group()
        self.parent["status"] = self.parent["legs"][0]["status"] = "canceled"
        common = dict(symbol="XYZ", qty="1", filled_qty="1", status="filled", order_class="simple")
        self.entry = dict(common, id="entry", client_order_id="mm-ict-a", side="sell",
                          type="limit", time_in_force="ioc")
        self.close = dict(common, id="exit", client_order_id="broker-close", side="buy",
                          type="market", time_in_force="day")

    def get_order_by_client_id(self, client_id):
        assert client_id == self.parent["client_order_id"]
        return self.parent

    def get_order_by_id(self, oid, filter=None):
        return {"parent": self.parent, "exit": self.close, "entry": self.entry}[oid]

    def get_orders(self, request):
        return self.open_orders

    def get_all_positions(self):
        return self.positions

    def get(self, endpoint, params):
        assert endpoint == "/account/activities/FILL"
        return []  # Missing executions must remain unresolved.

    def submit_order(self, *args, **kwargs):
        pytest.fail("unexpected broker write")

    close_all_positions = cancel_order_by_id = submit_order


def journal_for(tmp_path, broker, *, missing=False, owner="money_mintter"):
    journal = OrderLifecycleJournal(tmp_path / "order_lifecycle.jsonl")
    entry = snapshot_order(broker.entry, role_hint="entry")
    first = group()
    cid = first["client_order_id"]
    journal.append("entry_intent", symbol="XYZ", client_order_id="mm-ict-a", sweep_ns=123)
    journal.append("entry_order_finalized", client_order_id="mm-ict-a", entry_order=entry, terminal=True)
    journal.append("protective_order_intent", symbol="XYZ", client_order_id=cid, entry_order_id="entry",
                   entry_order=entry, requested_qty=1, take_profit_price=95, stop_loss_price=102)
    journal.append("protective_order_status_uncertain", client_order_id=cid, entry_order_id="entry",
                   entry_order=entry, protective_order=snapshot_order(first),
                   child_orders=[snapshot_order(first["legs"][0], parent_order_id="parent")])
    journal.append("flatten_close_order_submitted", owner=owner, symbol="XYZ", order_id="exit",
                   order_role="emergency_cleanup", time_in_force="day")
    for order in (broker.parent, broker.parent["legs"][0], broker.close):
        journal.append("order_state", order=snapshot_order(order, role_hint="emergency_cleanup"))
    journal.append("fill", fill_id="a", symbol="XYZ", side="sell_short", qty=1, price=100,
                   order_id="entry", transaction_time="2025-03-12T14:02:03Z")
    if not missing:
        journal.append("fill", fill_id="b", symbol="XYZ", side="buy", qty=1, price=101,
                       order_id="exit", transaction_time="2025-03-12T14:02:06Z")
    return journal


def test_restart_reconciles_once_and_blocks_same_sweep(tmp_path, monkeypatch):
    broker = Broker()
    journal = journal_for(tmp_path, broker)
    monkeypatch.setenv("MM_LOG_DIR", str(tmp_path))
    assert not _verify_oco_protection_order(
        broker.parent, symbol="XYZ", side="buy", quantity=1, take_profit_price=95,
        stop_loss_price=102, closed=True,
    )[0]
    for _ in range(2):
        reconcile_for_restart(broker)
        manager = LivePortfolioManager(broker, logging.getLogger(), order_journal=journal)
        assert manager.reconcile_order_journal()
        assert manager.filled_sweeps == {("XYZ", 123)}
        assert journal.closed_trade_outcomes(require_reconciled=True)[0]["realized_gross_pnl_usd"] == -1
        assert len(journal.read_events()) == 11
        assert journal.read_events()[-1]["event_type"] == "protective_order_closed_by_emergency"
        signal = SimpleNamespace(symbol="XYZ", sweep_ns=123, timestamp=datetime.now(timezone.utc),
                                 side=Side.SELL, score=6)
        monkeypatch.setattr(manager, "_get_execution_quote", lambda *args: pytest.fail("duplicate setup"))
        assert manager.submit_ict_instructions([signal], set(), 2500, Settings()) == 0


@pytest.mark.parametrize("fault", ["missing", "owner", "position", "open", "stop", "group",
                                   "qty", "side", "identifier", "status", "filled_stop"])
def test_ambiguous_cleanup_stays_blocked(tmp_path, fault):
    broker = Broker()
    journal = journal_for(tmp_path, broker, missing=fault == "missing",
                          owner="other" if fault == "owner" else "money_mintter")
    if fault == "position":
        broker.positions = [dict(symbol="XYZ", qty="-1")]
    elif fault == "open":
        broker.open_orders = [dict(symbol="XYZ")]
    elif fault == "stop":
        broker.parent["legs"][0]["status"] = "held"
    elif fault == "group":
        broker.parent["legs"][0]["group_id"] = "wrong"
    elif fault == "qty":
        broker.close["filled_qty"] = "0.5"
    elif fault == "side":
        broker.close["side"] = "sell"
    elif fault == "identifier":
        broker.close["client_order_id"] = "different"
    elif fault == "status":
        broker.close["status"] = "pending_new"
    elif fault == "filled_stop":
        broker.parent["legs"][0]["filled_qty"] = "1"
    manager = LivePortfolioManager(broker, logging.getLogger(), order_journal=journal)
    assert not manager.reconcile_order_journal()
    assert journal.has_unresolved_protection_intents()


def test_restart_check_rejects_empty_history(tmp_path, monkeypatch):
    monkeypatch.setenv("MM_LOG_DIR", str(tmp_path))
    with pytest.raises(ValueError, match="empty journal"):
        reconcile_for_restart(Broker())


def test_setup_ownership_survives_uncertain_and_delayed_events(tmp_path):
    journal = OrderLifecycleJournal(tmp_path/"events.jsonl")
    key = "morning.v1/ABC/pullback/BUY"
    journal.append("entry_intent", setup_id=key, plan_version=1, client_order_id="mm-ict-1")
    journal.append("entry_submission_uncertain", client_order_id="mm-ict-1")
    assert journal.setup_states() == {key:"reserved"}
    journal.append("entry_order_finalized", client_order_id="mm-ict-1", entry_order={"filled_qty":"1"})
    for _ in range(3):
        assert journal.setup_states() == {key:"filled"}
    journal.append("entry_intent", setup_id=key, plan_version=1, client_order_id="mm-ict-2")
    with pytest.raises(ValueError):
        journal.setup_states()


@pytest.mark.parametrize("side", ["sell","buy"])
@pytest.mark.parametrize("done", [False,True])
def test_multiple_protections_are_not_overwritten(side,done):
    groups, intents, orders = {}, {}, {}
    entry = {"order_id":"E","filled_qty":10}
    broker = SimpleNamespace(get_order_by_id=lambda oid,filter: orders[oid])
    manager = LivePortfolioManager(broker, logging.getLogger())
    for name,qty in (("first",3),("rest",7)):
        order = group(side)
        leg = order["legs"][0]
        for o in (order,leg):
            o.update(group_id="G"+name,id=o["id"]+name,qty=qty)
        if name=="first" and done:
            order.update(status="filled",filled_qty=qty)
            leg["status"]="canceled"
        oid=order["id"]
        orders[oid]=order
        groups[oid]=dict(client_order_id=name,protective_order=snapshot_order(order),
                         child_orders=[snapshot_order(leg)])
        intents[name]=dict(entry_order_id="E",requested_qty=qty,
                           take_profit_price=order["limit_price"],stop_loss_price=leg["stop_price"])
    amount=(7 if done else 10)*(1 if side=="sell" else -1)
    for _ in range(2):
        manager._verify_portions("XYZ",amount,entry,groups,intents)
        assert manager.verified_positions["XYZ"][0]==amount
    with pytest.raises(ValueError):
        manager._verify_portions("XYZ",amount+1,entry,groups,intents)
    leg["group_id"]="different"
    with pytest.raises(ValueError):
        manager._verify_portions("XYZ",amount,entry,groups,intents)
