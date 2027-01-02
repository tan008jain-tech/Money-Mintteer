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
from money_mintter.strategy.morning import Pattern, Signal
from money_mintter.strategy.structure import confirmed_plan
from money_mintter.strategy.candles import Candle
from test_execution_contract import FakeExecutionTradingClient, FakeQuoteClient

NOW = datetime(2026, 12, 1, 15, 1, 5, tzinfo=timezone.utc)
CAP = Capacity(2500, 5000, 0, 0, frozenset())


def fixture(tmp_path, d=1, **kwargs):
    settings = Settings()
    client = FakeExecutionTradingClient(**kwargs)
    client._sandbox = True
    client._base_url = settings.alpaca_base_url
    def positions():
        entry = client.orders.get("entry-order-1")
        shares = float(entry.filled_qty) if entry else 0
        shares -= sum(float(o.filled_qty or 0) for o in client.orders.values()
                      if o.order_class=="oco")
        return [SimpleNamespace(symbol="ABC",qty=d*shares)] if shares else []
    client.get_all_positions = positions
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
    bars = []
    for i in range(31):
        base = 100-.20*d if i<30 else 100.
        outer = 100+3*d if i==12 else base+.10*d
        inner = 100-.98*d if i==26 else base-.10*d
        high,low = max(outer,inner),min(outer,inner)
        bars.append(Candle("ABC",signal.at+timedelta(minutes=i-30),base,high,low,base,100))
    plan,reason=confirmed_plan(signal,bars,(105,95),NOW.replace(second=0),.02,settings)
    assert reason=="confirmed" and plan.stop==100-d
    return pm, client, alarms, (plan,CAP,settings,NOW)


@pytest.mark.parametrize("d", [1,-1])
@pytest.mark.parametrize("qty", ["1","2","3",None])
def test_protect_actual_and_reserve_through_restart(tmp_path,d,qty):
    pm,b,alarms,args = fixture(tmp_path,d,filled_qty=qty, entry_status="canceled" if qty else "filled")
    assert pm.submit_morning(*args) == 1
    size = float(qty or b.requests[0].qty)
    assert not alarms and b.entry_count == 1
    assert b.oco_count == (1 if size==1 else 2)
    assert sum(float(o.qty) for o in b.requests[1:]) == size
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
            pm.stock_client.prices["ABC"] = 98.7  # outside the permitted deviation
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
    assert not hasattr(pm,"submit_ict_instructions")


@pytest.mark.parametrize("fault", ["second_rejected","wrong_id","bad_group_id","bad_child_side",
                                    "bad_child_qty","bad_child_stop","bad_parent_target",
                                    "bad_child_role","bad_child_type","bad_parent_role",
                                    "missing_ack","late_ack","journal","duplicate_group","instant_fill"])
def test_independent_groups_failure_and_fill_races(tmp_path, fault):
    pm,b,alarms,args = fixture(tmp_path)
    submit = b.submit_order
    def send(request):
        if len(b.requests)==2:
            if fault=="second_rejected":
                b.protection_mode="reject"
            if fault.startswith("bad_"):
                b.protection_mode=fault
        order = submit(request)
        if len(b.requests)==1 and fault=="wrong_id":
            order.client_order_id="wrong"
        if len(b.requests)==3:
            if fault=="duplicate_group":
                order.group_id=order.legs[0].group_id="oco-group-1"
            if fault=="instant_fill":
                order.status,order.filled_qty,order.legs[0].status="filled",order.qty,"canceled"
            if fault in ("missing_ack","late_ack"):
                raise TimeoutError()
        return order
    b.submit_order=send
    if fault=="late_ack":
        b.get_order_by_client_id=lambda cid:b.orders["oco-order-2"]
    if fault=="journal":
        pm.order_journal.append=lambda *a,**kw: (_ for _ in ()).throw(OSError())
    ok = fault in ("late_ack","instant_fill")
    assert pm.submit_morning(*args)==int(ok)
    assert bool(alarms)==(not ok and fault!="journal")
    assert not b.cancelled and not b.emergency_count
    assert len(b.requests)==(0 if fault=="journal" else 1 if fault=="wrong_id" else 3)
    if ok:
        assert not pm.order_journal.has_unresolved_protection_intents()
        assert len(pm.order_journal.owned_order_records())==5


def test_sdk_paper_client_matches_execution_guard():
    from money_mintter.core.live_bot import _create_trading_client
    client = _create_trading_client(Settings(),"test","test")
    assert client._sandbox is True
    assert str(client._base_url).rstrip("/")=="https://paper-api.alpaca.markets"
