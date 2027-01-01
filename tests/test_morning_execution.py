"""Offline broker contract checks. Nothing here connects to an account."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import logging

import pytest
from alpaca.trading.enums import AccountStatus

from money_mintter.config import Settings
from money_mintter.core.live_bot import LivePortfolioManager
from money_mintter.core.order_journal import OrderLifecycleJournal
from money_mintter.core.risk import Capacity
from money_mintter.domain import Side
from money_mintter.strategy.morning import Pattern, Signal, TradePlan
from test_ict_production_integration import FakeExecutionTradingClient, FakeQuoteClient

NOW = datetime(2026, 12, 1, 15, 1, 5, tzinfo=timezone.utc)
CAP = Capacity(2500, 5000, 0, 0, frozenset())


def fixture(tmp_path, d=1, **kwargs):
    settings = Settings()
    client = FakeExecutionTradingClient(**kwargs)
    client._sandbox = True
    client._base_url = settings.alpaca_base_url
    client.get_all_positions = lambda: []
    client.get_orders = lambda req: []
    client.get_clock = lambda: SimpleNamespace(timestamp=NOW, is_open=True,
                                                next_close=NOW+timedelta(hours=5))
    client.get_account = lambda: SimpleNamespace(
        status=AccountStatus.ACTIVE, equity=2500, buying_power=5000,
        account_blocked=False, trading_blocked=False, trade_suspended_by_user=False,
        shorting_enabled=True)
    journal = OrderLifecycleJournal(tmp_path/'journal')
    pm = LivePortfolioManager(client, logging.getLogger(), FakeQuoteClient(), journal)
    alarms = []
    pm.on_unprotected = alarms.append
    pm.entry_cutoff = NOW+timedelta(hours=2)
    side = Side.BUY if d > 0 else Side.SELL
    signal = Signal("ABC", NOW.replace(minute=0,second=0), Pattern.PULLBACK, side, 100)
    plan = TradePlan(signal,NOW.replace(second=0),100,100-d,100+3*d,"pivot","low",100+5*d)
    return pm, client, alarms, (plan,CAP,settings,NOW)


@pytest.mark.parametrize("d", [1,-1])
@pytest.mark.parametrize("qty", ["1","2","3",None])
def test_protect_actual_and_reserve_through_restart(tmp_path,d,qty):
    pm,b,alarms,args = fixture(tmp_path,d,filled_qty=qty, entry_status="canceled" if qty else "filled")
    assert pm.submit_morning(*args) == 1
    assert not alarms and b.entry_count == b.oco_count == 1
    assert float(b.requests[-1].qty) == float(qty or b.requests[0].qty)
    assert b.requests[-1].side != b.requests[0].side
    restored,other,_,args = fixture(tmp_path,d)
    assert restored.submit_morning(*args) == 0 and not other.requests
    assert restored.order_journal.setup_states()[args[0].signal.key] == "filled"


@pytest.mark.parametrize("fault", ["live","late","unknown","old","changed","occupied","blocked","zero","locked","borrow"])
def test_no_retry_or_cross_mode(tmp_path,fault):
    pm,b,alarms,args = fixture(tmp_path,-1)
    if fault == "live":
        b._sandbox = False
    elif fault == "blocked":
        b.get_account = lambda: SimpleNamespace(status="INACTIVE")
    elif fault == "late":
        pm.entry_cutoff = NOW
    elif fault == "unknown":
        def timeout(req):
            b.requests.append(req)
            raise TimeoutError("lost ack")
        b.submit_order = timeout
    elif fault == "old":
        pm.stock_client.age_seconds = 16
    elif fault == "changed":
        prior = pm.order_journal.append
        def write(*a, **kw):
            result = prior(*a, **kw)
            pm.stock_client.prices["ABC"] = 99.8
            return result
        pm.order_journal.append = write
    elif fault == "occupied":
        b.get_all_positions = lambda: [SimpleNamespace(symbol="ABC")]
    elif fault == "locked":
        pm.stock_client.quote_overrides["ABC"] = (100,100)
    elif fault == "borrow":
        b.get_asset = lambda symbol: SimpleNamespace(tradable=True, shortable=False)
    elif fault == "zero":
        b.entry_status = "canceled"
    pm.submit_morning(*args)
    assert len(b.requests) == int(fault in ("unknown","zero"))
    if fault in ("unknown","changed","zero"):
        assert bool(alarms) == (fault == "unknown")
        states = pm.order_journal.setup_states()
        assert states[args[0].signal.key] == ("reserved" if fault == "unknown" else "empty")
        restored,other,_,args = fixture(tmp_path,-1)
        assert restored.submit_morning(*args) == 0 and not other.requests
    with pytest.raises(ValueError):
        pm.submit_ict_instructions([args[0]])
