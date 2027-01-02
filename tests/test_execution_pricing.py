"""Reproduce quote changes between confirmation, ranking and paper submission."""
from dataclasses import replace

import pytest
from test_morning_execution import fixture
from test_structure import AT, M, scenario

from money_mintter.strategy.structure import confirmed_plan
from money_mintter.core.risk import allocate


def example(d, distance=1.10, spread=.02):
    sig, bars = scenario(d)
    sig = replace(sig, symbol="ABC")
    bars = [replace(b, symbol="ABC", open=round(b.open-50,2), close=round(b.close-50,2),
                    high=50+distance if b.high==103 else round(b.high-50,2),
                    low=50-distance if b.low==97 else round(b.low-50,2)) for b in bars]
    from money_mintter.config import Settings
    plan, reason = confirmed_plan(sig,bars,(55,45),AT+M,spread,Settings())
    assert reason == "confirmed"
    return plan


@pytest.mark.parametrize("d", (1,-1))
def test_final_spread_invalidates_marginal_entry(tmp_path,d):
    pm,broker,alerts,(_,cap,s,now)=fixture(tmp_path,d)
    original=example(d)
    current=example(d,spread=.30)
    assert current.stop==50-d*.50
    assert allocate(original,50+d*.30,.30,cap,s).approved
    assert not allocate(current,50+d*.30,.30,cap,s).approved
    pm.stock_client.quote_overrides["ABC"]=(50,50.30) if d>0 else (49.70,50)
    assert pm.submit_morning(original,cap,s,now)==0
    assert not broker.requests and not alerts


@pytest.mark.parametrize("d", (1,-1))
def test_final_spread_resizes_and_protects_eligible_trade(tmp_path,d):
    pm,broker,alerts,(_,cap,s,now)=fixture(tmp_path,d)
    cap=replace(cap,open_risk=44)
    original=example(d,2.50)
    current=example(d,2.50,.30)
    price=50+d*.30
    expected=allocate(current,price,.30,cap,s)
    assert 0<expected.quantity<allocate(original,price,.30,cap,s).quantity
    pm.stock_client.quote_overrides["ABC"]=(50,50.30) if d>0 else (49.70,50)
    assert pm.submit_morning(original,cap,s,now)==1
    entry,*groups=broker.requests
    assert not alerts and entry.qty==expected.quantity==sum(g.qty for g in groups)
    assert entry.limit_price==price
    assert all(g.stop_loss.stop_price==current.stop for g in groups)
    intent=pm.order_journal.read_events()[0]
    assert intent["stop_price"]==current.stop
    assert intent["reward_risk"]==pytest.approx(abs(price-current.target)/.80)


@pytest.mark.parametrize("power,shares",[(500,4),(514.27,4),(514.28,5),(102.85,0)])
def test_short_uses_ask_and_broker_buying_power(tmp_path,power,shares):
    pm,b,alerts,(plan,cap,s,now)=fixture(tmp_path,-1)
    account=b.get_account()
    account.buying_power=power
    b.get_account=lambda:account
    pm.stock_client.quote_overrides["ABC"]=(99.84,99.86)
    assert pm.submit_morning(plan,cap,s,now)==int(shares>0)
    assert not alerts
    if shares:
        assert b.requests[0].qty==shares
        assert pm.order_journal.read_events()[0]["buying_power_required"]==pytest.approx(102.8558*shares)
    else:
        assert not b.requests


def test_buying_power_reservations_and_long_control(tmp_path):
    from money_mintter.core.risk import rank_plans
    _,_,_,(plan,cap,s,_)=fixture(tmp_path,-1)
    cap=replace(cap,buying_power=550,reserved_cash=50)
    ready,_=rank_plans([(plan,99.84,.02)],cap,s)
    decision=ready[0][1]
    assert decision.quantity==4
    reserved=cap.take("ABC",4,99.84,decision.capital_at_risk,decision.buying_power_required)
    assert reserved.buying_power==pytest.approx(550-4*102.8558)
    assert reserved.exposure==pytest.approx(4*99.84)
    _,_,_,(long,*_)=fixture(tmp_path,1)
    assert allocate(long,99.84,.02,cap,s).quantity==5


@pytest.mark.parametrize("d", (1,-1))
@pytest.mark.parametrize("outcome", ("valid","wide","missing","unstable","write_failure","opposite"))
def test_reprice_after_durable_intent(tmp_path,d,outcome):
    pm,b,alerts,(_,cap,s,now)=fixture(tmp_path,d)
    plan=example(d,1.1 if outcome=="wide" else 2.5)
    mid=plan.entry
    pm.stock_client.prices["ABC"]=mid
    original=pm.order_journal.append
    def append(kind,**fields):
        if kind=="entry_repriced" and outcome=="write_failure":
            raise OSError("failed to record new terms")
        event=original(kind,**fields)
        if kind=="entry_intent":
            gap=.30 if outcome=="wide" else .10
            bid,ask=round(mid-gap/2,2),round(mid+gap/2,2)
            if outcome=="missing":
                ask=bid
            if outcome=="opposite":
                if d>0: ask=round(mid+.01,2)
                else: bid=round(mid-.01,2)
            pm.stock_client.quote_overrides["ABC"]=(bid,ask)
        if outcome=="unstable" and kind=="entry_repriced":
            bid,ask=pm.stock_client.quote_overrides["ABC"]
            pm.stock_client.quote_overrides["ABC"]=(bid+.01,ask+.01)
        return event
    pm.order_journal.append=append
    ok=outcome in ("valid","opposite")
    assert pm.submit_morning(plan,cap,s,now)==int(ok)
    assert not alerts
    events=pm.order_journal.read_events()
    assert sum(e["event_type"]=="entry_intent" for e in events)==1
    if ok:
        entry,*groups=b.requests
        assert b.entry_count==1 and entry.client_order_id==events[0]["client_order_id"]
        changed=next(e for e in events if e["event_type"]=="entry_repriced")
        assert entry.limit_price==changed["limit_price"]==pytest.approx(mid+d*(.01 if outcome=="opposite" else .05))
        assert all(g.stop_loss.stop_price==changed["stop_price"] for g in groups)
        assert changed["stop_price"]!=events[0]["stop_price"]
        assert pm.order_journal.setup_states()[plan.signal.key]=="filled"
    else:
        assert not b.requests and not pm.order_journal.has_unresolved_entry_intents()
    assert pm.submit_morning(plan,cap,s,now)==0


def test_dead_stream_honors_repeated_valid_sip_snapshot_through_session(tmp_path):
    from test_morning_session import session,Data
    from money_mintter.core.sip_quote_stream import SIPQuoteStream
    from datetime import datetime,timezone
    from types import SimpleNamespace
    pm,b,alerts,args=fixture(tmp_path)
    item=SimpleNamespace(symbol="ABC",timestamp=datetime.now(timezone.utc),bid_price=100.14,ask_price=100.16)
    snapshots=[]
    def quote(req):
        snapshots.append(req.feed.value)
        return {"ABC":item}
    stream=SIPQuoteStream("x","y",pm.logger,snapshot_client=SimpleNamespace(get_stock_latest_quote=quote))
    stream._run_finished=True
    pm.quote_stream=stream
    study=session()
    run=lambda t:study.cycle(pm,Data(),t,args[1],lambda:args[1],lambda:False)
    assert run(AT)["signals"]==1 and run(AT+M)["orders_sent"]==1
    assert len(snapshots)>=3 and set(snapshots)=={"sip"}
    assert b.entry_count==1 and not alerts
