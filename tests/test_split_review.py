from datetime import datetime, timedelta, timezone
from dataclasses import replace
import pytest

from money_mintter.config import Settings
from money_mintter.core.profit_review import compare_exits, exposure_windows, split_sizes
from money_mintter.domain import Side
from money_mintter.strategy.candles import Candle
from money_mintter.strategy.morning import Pattern, Signal, TradePlan

S = Settings()
M = timedelta(minutes=1)
T = datetime(2026,12,1,15,1,tzinfo=timezone.utc)


def make(d):
    signal = Signal("ABC",T-M,Pattern.PULLBACK,Side.BUY if d==1 else Side.SELL,20)
    return TradePlan(signal,T,100,100-d,100+2*d,"level","low",100+4*d)


def analyze(d, prices):
    bars = []
    for i,(lo,hi) in enumerate(prices):
        mid = 100+d*(lo+hi)/2
        a,b = sorted([100+d*lo,100+d*hi])
        bars.append(Candle("ABC",T+i*M,mid,b,a,mid,10))
    return compare_exits(make(d),bars,10,100,.02,S,20,T,T+len(prices)*M)


@pytest.mark.parametrize("d",[1,-1])
def test_compare(d):
    p = [(1.1,1.6),(.7,1.7),(1.4,2.1)]
    hit = analyze(d,p)
    assert hit["first"] == "target"
    assert not hit["adverse_first"]["structural"]["moves"]
    early = analyze(d,p+[(.1,1.6),(1.2,4.2)])
    alt = early["adverse_first"]
    move, = alt["structural"]["moves"]
    assert move["effective"] == (T+3*M).isoformat() == move["breach"]
    assert move["t2_again"] and move["exceeded_again"]
    assert alt["unchanged"]["net"] > alt["full_net"] > alt["structural"]["net"]
    assert 0 < d*(move["stop"]-100) < 2
    amb = analyze(d,[(-1,3)])
    assert amb["first"]=="ambiguous"
    assert amb["adverse_first"]["full_net"] < 0 < amb["favorable_first"]["full_net"]
    assert analyze(d,[(-1.5,-1.1)])["adverse_first"]["full_net"] < -12.9
    lost = analyze(d,[(.3,2.1),(-1,1)])
    assert lost["adverse_first"]["structural"]["net"] < 0
    assert not lost["adverse_first"]["structural"]["moves"]
    assert compare_exits(make(d),[],10,100,.02,S,20,T,T+M)["first"]=="unknown"


def test_split_caps():
    plan = make(1)
    for qty in range(1,10001):
        parts,_ = split_sizes(plan,qty,100,.02,S,1e8)
        assert sum(parts)==qty and min(parts)>=1
        assert parts[0]==max(1,(3*qty+5)//10)
    assert split_sizes(plan,10,100,.02,S,10)[0] == (10,)
    assert split_sizes(replace(plan,extension=None),10,100,.02,S,20)[0] == (10,)
    with pytest.raises(ValueError):
        split_sizes(plan,3.5,100,.02,S,20)


def test_partial_exit_keeps_window_open():
    intent = dict(event_type="protective_order_intent",entry_order_id="a",stop_loss_price=99)
    sent = dict(event_type="protective_order_submitted",entry_order_id="a",
                protective_order=dict(order_id="t"),child_orders=[dict(order_id="s")],
                entry_order=dict(symbol="ABC",filled_at=T.isoformat(),filled_qty="10"))
    first = dict(event_type="fill",order_id="t",qty="3",fill_id="1",transaction_time=(T+4*M).isoformat())
    last = dict(first,order_id="s",qty="7",fill_id="2",transaction_time=(T+10*M).isoformat())
    events = [intent,sent,last,first,first]
    assert list(exposure_windows(events,T+7*M))[0][-2:] == (T+7*M,False)
    assert list(exposure_windows(events,T+15*M))[0][-2:] == (T+10*M,True)
    with pytest.raises(ValueError):
        list(exposure_windows(events+[dict(last,fill_id="3")],T+15*M))
