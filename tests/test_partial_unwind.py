"""A small IOC fill may need two distinct, broker-confirmed cleanup executions."""
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest

from money_mintter.strategy.candles import Candle
from money_mintter.strategy.structure import confirmed_plan
from test_morning_execution import fixture, NOW


def tiny_fill(tmp_path, monkeypatch, d=-1, other=True, first=3):
    pm, b, alerts, (plan, cap, settings, now) = fixture(
        tmp_path, d, filled_qty="9", entry_status="canceled")
    signal = replace(plan.signal, symbol="BB")
    bars = []
    for i in range(31):
        base = round(14.675-.015*d, 2) if i<30 else 14.675
        outer = round(14.675+.135*d, 2) if i==12 else round(base+.01*d, 2)
        inner = round(14.675-.065*d, 2) if i==26 else round(base-.01*d, 2)
        bars.append(Candle("BB", signal.at+timedelta(minutes=i-30), base,
                           max(outer,inner), min(outer,inner), base, 100))
    plan, reason = confirmed_plan(signal, bars, (16,13), now.replace(second=0), .01, settings)
    assert reason == "confirmed"
    pm.stock_client.quote_overrides["BB"] = (14.67,14.68)
    cap = replace(cap, equity=2485)
    if other:
        cap = replace(cap, occupied=frozenset({"MP"}), exposure=168.24, open_risk=2.)
        pm.verified_positions["MP"] = (4,41.72)
    monkeypatch.setattr("money_mintter.core.live_bot.time.sleep", lambda seconds: None)

    def positions():
        result = [SimpleNamespace(symbol="MP",qty=4)] if other else []
        net = sum(int(o.filled_qty)*(-1 if o.side.value=="sell" else 1)
                  for o in b.orders.values())
        if net:
            result.append(SimpleNamespace(symbol="BB",qty=net))
        return result

    submit = b.submit_order
    def execute(req):
        o = submit(req)
        if o.id.startswith("emergency"):
            qty = first if b.emergency_count==1 else int(req.qty)
            o.client_order_id = req.client_order_id
            o.symbol, o.qty, o.side = req.symbol, req.qty, req.side
            o.type, o.time_in_force = req.type, req.time_in_force
            o.filled_qty = str(qty)
            o.status = "filled" if qty==req.qty else "partially_filled"
            o.filled_avg_price = "14.68" if qty else None
            o.filled_at = NOW+timedelta(seconds=b.emergency_count+1) if qty else None
        return o

    b.submit_order = execute
    b.get_all_positions = positions
    b.get_orders = lambda req: ([SimpleNamespace(symbol="MP")] if other else [])+[
        o for o in b.orders.values() if o.status not in {"filled","canceled","expired"}]
    b.get_order_by_client_id = lambda cid: next(o for o in b.orders.values() if o.client_order_id==cid)
    return pm, b, alerts, (plan, cap, settings, now)


@pytest.mark.parametrize("d", [-1,1])
@pytest.mark.parametrize("first", range(1,10))
def test_partial_close_only_unwinds_verified_remainder(tmp_path, monkeypatch, d, first):
    pm, b, alerts, args = tiny_fill(tmp_path,monkeypatch,d,first=first)
    assert pm.submit_morning(*args)==0
    assert b.requests[0].qty==33
    assert [o.qty for o in b.requests[1:]] == ([9,9-first] if first<9 else [9])
    assert all(o.side != b.requests[0].side and o.symbol=="BB" for o in b.requests[1:])
    assert len({o.client_order_id for o in b.requests})==len(b.requests)
    assert b.cancelled==(["emergency-close-1"] if first<9 else [])
    assert pm._broker_inventory()=={"MP":4} and not alerts
    assert not pm.order_journal.has_unresolved_protection_intents()


@pytest.mark.parametrize("fault", [
    "pending", "stale", "reversed", "working", "wrong_id", "wrong_side",
    "wrong_symbol", "wrong_qty", "wrong_cid", "wrong_type", "wrong_tif",
    "rejection", "regression", "fractional", "overfill", "no_progress",
    "second_partial", "missing_ack", "journal", "false_flat",
])
def test_no_guesses_when_partial_close_is_unproven(tmp_path,monkeypatch,fault):
    pm,b,alerts,args = tiny_fill(tmp_path,monkeypatch)
    execute = b.submit_order
    cancel = b.cancel_order_by_id
    def submit(req):
        o = execute(req)
        if b.emergency_count==1:
            if fault=="missing_ack":
                b.get_order_by_client_id = lambda cid: None
                raise TimeoutError()
            if fault=="no_progress":
                o.status, o.filled_qty = "canceled", "0"
            if fault=="rejection":
                o.status, o.filled_qty = "rejected", "0"
        if b.emergency_count==2:
            if fault=="second_partial":
                o.status, o.filled_qty = "canceled", "1"
            if fault=="false_flat":
                b.get_all_positions = lambda: [SimpleNamespace(symbol="BB",qty=-1)]
        return o
    def interrupt(oid):
        o = cancel(oid)
        if fault in {"stale","reversed"}:
            qty = -9 if fault=="stale" else 6
            b.get_all_positions = lambda: [SimpleNamespace(symbol="BB",qty=qty)]
        if fault=="working":
            b.get_orders = lambda req: [SimpleNamespace(symbol="BB")]
        if fault=="pending":
            o.status = "pending_cancel"
        if fault=="regression":
            o.filled_qty = "2"
        if fault=="fractional":
            o.filled_qty = "3.5"
        if fault=="overfill":
            o.filled_qty = "10"
        if fault.startswith("wrong_"):
            key = {"cid":"client_order_id", "tif":"time_in_force"}.get(fault[6:],fault[6:])
            setattr(o,key,"changed")
    b.submit_order = submit
    b.cancel_order_by_id = interrupt
    append = pm.order_journal.append
    def write(event, **kw):
        if event=="emergency_close_intent" and fault=="journal":
            raise OSError("disk full")
        return append(event,**kw)
    pm.order_journal.append = write
    assert pm.submit_morning(*args)==0
    assert alerts and not pm.order_journal_healthy
    assert b.entry_count==1
    assert b.emergency_count=={"journal":0, "second_partial":2, "false_flat":2}.get(fault,1)
    assert all(o.symbol=="BB" for o in b.requests)


@pytest.mark.parametrize("mode", ["late_fill", "late_error", "more_fills", "expired",
                                  "lost_ack", "slow_inventory", "pending_then_canceled"])
def test_cancel_race_and_lost_close_ack(tmp_path,monkeypatch,mode):
    pm,b,alerts,args = tiny_fill(tmp_path,monkeypatch)
    execute, cancel, positions, get = b.submit_order, b.cancel_order_by_id, b.get_all_positions, b.get_order_by_id
    def submit(req):
        o = execute(req)
        if b.emergency_count and mode=="lost_ack":
            raise TimeoutError()
        return o
    def interrupt(oid):
        o = cancel(oid)
        if mode in {"late_fill","late_error"}:
            o.status,o.filled_qty = "filled","9"
            if mode=="late_error":
                raise RuntimeError("too late")
        if mode=="more_fills":
            o.filled_qty = "5"
        if mode=="expired":
            o.status = "expired"
        if mode=="pending_then_canceled":
            o.status = "pending_cancel"
            def read(oid):
                current=get(oid)
                b.get_order_by_id = get
                current.status="canceled"
                return SimpleNamespace(**{**vars(current),"status":"pending_cancel"})
            b.get_order_by_id = read
        if mode=="slow_inventory":
            def delayed():
                b.get_all_positions = positions
                return [SimpleNamespace(symbol="BB",qty=-9)]
            b.get_all_positions = delayed
    b.submit_order = submit
    b.cancel_order_by_id = interrupt
    assert pm.submit_morning(*args)==0
    assert not alerts and pm._broker_inventory()=={"MP":4}
    expected = [] if mode.startswith("late") else [4 if mode=="more_fills" else 6]
    assert [o.qty for o in b.requests]==[33,9]+expected


@pytest.mark.parametrize("mode", ["normal", "crash", "missing"])
def test_reconcile_unwind_by_id_on_restart_without_reposting(tmp_path,monkeypatch,mode):
    pm,b,alerts,args = tiny_fill(tmp_path,monkeypatch,other=False)
    execute = b.submit_order
    def submit(req):
        o = execute(req)
        if b.emergency_count==2:
            raise KeyboardInterrupt()
        return o
    if mode=="normal":
        assert pm.submit_morning(*args)==0 and not alerts
    else:
        b.submit_order = submit
        with pytest.raises(KeyboardInterrupt):
            pm.submit_morning(*args)
        assert pm.order_journal.has_unresolved_protection_intents()
    def fills(endpoint,params):
        o=b.orders[params["order_id"]]
        return [dict(id="fill-"+o.id,order_id=o.id,symbol="BB",qty=o.filled_qty,side=o.side.value,
                     price=o.filled_avg_price,transaction_time=o.filled_at.isoformat())]
    b.get = fills
    fresh,_,_,_ = fixture(tmp_path,-1)
    fresh.trading_client = b
    if mode=="missing":
        b.get_order_by_client_id = lambda cid: None
        assert not fresh.reconcile_order_journal()
        assert fresh.order_journal.has_unresolved_protection_intents()
    else:
        for _ in range(2):
            assert fresh.reconcile_order_journal()
            journal = fresh.order_journal
            assert not journal.has_unresolved_protection_intents()
            assert not any(journal.owned_position_quantities().values())
            assert len(journal.closed_trade_outcomes(require_reconciled=True))==1
            assert len([e for e in journal.read_events() if e["event_type"]=="fill"])==3
    assert [o.qty for o in b.requests]==[33,9,6]


@pytest.mark.parametrize("d", (-1,1))
def test_sdk_cleanup_serialization_and_order_parsing(tmp_path,monkeypatch,d):
    """Use the installed Alpaca SDK with the network transport replaced."""
    from json import dumps, loads
    from uuid import UUID
    from alpaca.trading.client import TradingClient

    pm,b,alerts,args = tiny_fill(tmp_path,monkeypatch,d,other=False)
    sdk = TradingClient("offline", "offline", paper=True)
    payloads = []
    responses = {}
    def post(path,data):
        assert path=="/orders"
        fields = loads(dumps(data))
        payloads.append(fields)
        n = len(payloads)
        oid = str(UUID(int=n))
        result = dict(fields, id=oid, order_class="simple", extended_hours=False,
                      created_at=NOW, updated_at=NOW, submitted_at=NOW,
                      status="partially_filled" if n==1 else "filled",
                      filled_qty="3" if n==1 else "6", filled_avg_price="14.68")
        responses[oid] = result
        return result
    def read(path, *args, **kwargs):
        return responses[path.split("/")[-1]]
    def delete(path):
        assert path=="/orders/"+str(UUID(int=1))
        read(path)["status"]="canceled"
    sdk.post, sdk.get, sdk.delete = post, read, delete
    send = b.submit_order
    def submit(req):
        if req.time_in_force.value=="ioc":
            return send(req)
        return sdk.submit_order(req)
    b.submit_order = submit
    b.get_order_by_id = sdk.get_order_by_id
    b.cancel_order_by_id = sdk.cancel_order_by_id
    def positions():
        qty = (9 if b.entry_count else 0)-sum(int(o["filled_qty"]) for o in responses.values())
        return [SimpleNamespace(symbol="BB",qty=d*qty)] if qty else []
    b.get_all_positions = positions
    assert pm.submit_morning(*args)==0 and not alerts
    assert [p["qty"] for p in payloads]==[9,6]
    for p in payloads:
        assert p==dict(symbol="BB", side="buy" if d<0 else "sell", qty=p["qty"],
                       type="market", time_in_force="day", client_order_id=p["client_order_id"])
    assert len(pm.order_journal.owned_order_records())==3


def test_partial_first_visible_after_initial_wait(tmp_path,monkeypatch):
    pm,b,alerts,args = tiny_fill(tmp_path,monkeypatch)
    submit, get = b.submit_order, b.get_order_by_id
    reads = 0
    def initial(req):
        o = submit(req)
        if b.emergency_count==1:
            o.status,o.filled_qty = "new","0"
        return o
    def late(oid):
        nonlocal reads
        reads += 1
        o = get(oid)
        if reads==7:
            o.status,o.filled_qty = "partially_filled","3"
        return o
    b.submit_order, b.get_order_by_id = initial, late
    assert pm.submit_morning(*args)==0
    assert not alerts and b.cancelled==["emergency-close-1"]
    assert [r.qty for r in b.requests]==[33,9,6]
