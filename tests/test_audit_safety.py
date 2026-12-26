from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
import logging

import pytest
from alpaca.trading.enums import AssetExchange

from money_mintter.core.eligibility import StructuralEligibilityEngine
from money_mintter.core.live_bot import LivePortfolioManager, LiveMarketBot
from money_mintter.core.order_journal import OrderLifecycleJournal
from money_mintter.strategy.candles import Candle

LOG = logging.getLogger(__name__)


def test_negative_prices_and_enum_otc():
    with pytest.raises(ValueError):
        Candle("ABC", datetime.now(timezone.utc), -1, -1, -2, -2, 100)
    asset = NS(symbol="ABC", status="active", tradable=True, asset_class="us_equity",
               exchange=AssetExchange.OTC)
    assert StructuralEligibilityEngine().evaluate_asset(asset)[:2] == (False, "otc_exchange")


def test_one_read_failure_does_not_abandon_flatten():
    calls = []
    def positions():
        calls.append("read")
        if len(calls) == 1:
            raise TimeoutError("transient")
        return [] if "close" in calls else [NS(symbol="ABC", qty=1)]
    closed = NS(id="x", symbol="ABC", status="filled", qty="1", filled_qty="1")
    result = NS(symbol="ABC", status=200, order_id="x", body=closed)
    broker = NS(get_all_positions=positions, get_orders=lambda req: [],
                get_order_by_id=lambda oid: closed,
                close_all_positions=lambda **kw: calls.append("close") or [result])
    manager = LivePortfolioManager(broker, LOG)
    assert manager.flatten_all(sleep_fn=lambda _: None) == []
    assert calls == ["read", "read", "close", "read"]


@pytest.mark.parametrize("hour", [18, 21])
def test_post_cutoff_monitoring_and_interrupt(hour):
    close = datetime(2026, 12, 21, hour, tzinfo=timezone.utc)
    now = close - timedelta(minutes=15)
    bot = LiveMarketBot(defer_discovery=True)
    broker = NS(get_clock=lambda: NS(is_open=True, next_close=close),
                get_all_positions=lambda: [], get_orders=lambda req: [],
                get_account=lambda: NS(cash=2600, equity=2600, buying_power=2600))
    bot.trading_client = bot.portfolio_manager.trading_client = broker
    calls = []
    bot.portfolio_manager.reconcile_order_journal = lambda: calls.append("check") or True
    bot.portfolio_manager.flatten_all = lambda *a, **kw: calls.append("close") or []
    bot._log_session_summary = lambda *a: None
    def interrupt(_):
        raise KeyboardInterrupt
    result = bot.run_session(lambda: now, interrupt)
    assert result["status"] == "interrupted"
    assert calls == ["check", "close"]


def test_empty_journal_cannot_clear_broker_exposure(tmp_path):
    broker = NS(get_all_positions=lambda: [NS(symbol="XYZ", qty="5", avg_entry_price="100")],
                get_account=lambda: NS(cash=2100, equity=2600, buying_power=2100),
                get_order_by_id=lambda *a: None)
    manager = LivePortfolioManager(broker, LOG, order_journal=OrderLifecycleJournal(tmp_path / "journal"))
    alarms = []
    manager.on_unprotected = alarms.append
    dashboard = manager.fetch_account_and_positions()[4]
    assert dashboard[0]["stop_price"] is dashboard[0]["target_price"] is None
    assert not manager.reconcile_order_journal()
    assert alarms and "XYZ" in alarms[0]


@pytest.mark.parametrize("mode", ["open", "partial", "closed", "delayed", "missing_stop", "race"])
def test_reconcile_actual_protection(tmp_path, mode):
    from money_mintter.core.order_journal import snapshot_order
    j = OrderLifecycleJournal(tmp_path / "journal")
    filled = {"partial": 2, "closed": 5, "race": 5}.get(mode, 0)
    common = dict(symbol="XYZ", group_id="group", side="sell", time_in_force="day")
    stop = NS(**common, id="SL", group_role="stop_loss", type="stop", stop_price=99,
              status="canceled" if mode in {"closed", "race", "missing_stop"} else "new",
              qty=5-filled or 5, filled_qty=0)
    tp = NS(**common, id="TP", group_role="take_profit", type="limit", limit_price=103,
            status={"partial": "partially_filled", "closed": "filled", "race": "filled"}.get(mode, "new"),
            qty=5, filled_qty=filled, order_class="oco", client_order_id="mm-ict-oco-x", legs=[stop])
    entry = dict(order_id="E", symbol="XYZ", qty=5, filled_qty=5, side="buy", order_role="entry",
                 status="filled", order_class="simple", time_in_force="ioc", client_order_id="mm-ict-e")
    j.append("entry_intent", client_order_id="mm-ict-e", symbol="XYZ", sweep_ns=123)
    j.append("entry_order_finalized", entry_order=entry, client_order_id="mm-ict-e", symbol="XYZ")
    j.append("protective_order_intent", client_order_id=tp.client_order_id, symbol="XYZ",
             entry_order_id="E", entry_order=entry, requested_qty=5, take_profit_price=103, stop_loss_price=99)
    if mode != "closed":
        j.append("protective_order_submitted", client_order_id=tp.client_order_id, symbol="XYZ",
                 entry_order_id="E", entry_order=entry, protective_order=snapshot_order(tp),
                 child_orders=[snapshot_order(stop, parent_order_id="TP")], filled_qty=5)
    if mode != "delayed":
        j.append("fill", fill_id="1", symbol="XYZ", side="buy", price="100", qty="5", order_id="E",
                 transaction_time="2026-12-21T15:30:00Z")
    fills = [dict(id="2", symbol="XYZ", side="sell", price="103", qty=filled, order_id="TP",
                  transaction_time="2026-12-21T15:31:00Z")] if filled else []
    lookup = {"E": NS(**entry, id="E"), "TP": tp, "SL": stop}
    broker = NS(get_all_positions=lambda: [] if filled == 5 else [NS(symbol="XYZ", qty=5-filled)],
                get_order_by_id=lambda oid, **k: lookup[oid], get_order_by_client_id=lambda cid: tp,
                get=lambda path, params: fills if params["order_id"] == "TP" else [])
    if mode == "race":
        snapshots = iter([[NS(symbol="XYZ", qty=5)], []])
        broker.get_all_positions = lambda: next(snapshots)
    manager = LivePortfolioManager(broker, LOG, order_journal=j)
    alarms = []
    manager.on_unprotected = alarms.append
    assert manager.reconcile_order_journal() == (mode not in {"delayed", "missing_stop", "race"})
    assert bool(alarms) == (mode == "missing_stop")
    assert not j.has_unresolved_protection_intents()
    if mode == "closed":
        assert manager.filled_sweeps == {("XYZ", 123)}
        restarted = LivePortfolioManager(broker, LOG, order_journal=OrderLifecycleJournal(j.path))
        assert restarted.reconcile_order_journal()
        assert restarted.filled_sweeps == {("XYZ", 123)}
