from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace

import pytest

from test_morning_execution import NOW, fixture
from money_mintter.core.profit_review import structural_stop
from money_mintter.strategy.candles import Candle

M = timedelta(minutes=1)
END = NOW+5*M


def bars(d, lows=(1.2,1.,1.4,1.8,2.4)):
    result=[]
    for i,x in enumerate(lows):
        t = NOW.replace(second=0)+(i+1)*M
        lo,hi=sorted([100+d*x,100+d*(x+.5)])
        result.append(Candle("ABC",t,lo,hi,lo,100+d*(x+.3),1000))
    return result


@pytest.mark.parametrize("d",[1,-1])
@pytest.mark.parametrize("fault",["normal","lost","crash","rejected","wrong_chain","gap","delayed",
                                  "stopped","wrong_group","changed_qty","live","no_profit"])
def test_first_to_runner_to_restart(tmp_path,d,fault):
    pm,b,alerts,args=fixture(tmp_path,d)
    settings=args[2]
    assert pm.submit_morning(*args)==1
    entry,near,far=[b.orders[s] for s in ("entry-order-1","oco-order-2","oco-order-1")]
    stop=far.legs[0]
    filled=near.legs[0] if fault=="stopped" else near
    other=near if fault=="stopped" else near.legs[0]
    filled.status,filled.filled_qty,other.status="filled",filled.qty,"canceled"
    def fills(endpoint,params):
        o=b.orders[params["order_id"]]
        if fault=="delayed" and o==filled:
            return []
        return [dict(id="fill-"+o.id,order_id=o.id,symbol="ABC",qty=o.filled_qty,side=o.side.value,
                     price=o.filled_avg_price if o==entry else getattr(o,"stop_price",None) or o.limit_price,
                     transaction_time=(NOW if o==entry else END-M).isoformat())]
    b.get=fills
    assert pm.reconcile_order_journal()==(fault!="delayed")
    candles=bars(d)
    if fault=="gap":
        del candles[2]
    if fault=="no_profit":
        candles=bars(d,[.2,.1,.3,.5,.6])
    data=SimpleNamespace(get_stock_bars=lambda r:SimpleNamespace(data={"ABC":candles}))
    b.get_clock=lambda:SimpleNamespace(timestamp=END,is_open=True,next_close=END+120*M)
    pm.stock_client.prices["ABC"]=candles[-1].close
    calls=[]
    def patch(oid,request):
        calls.append(oid)
        assert oid==stop.id and 0<d*(request.stop_price-100)<3
        if fault=="rejected":
            raise ValueError("declined")
        new=deepcopy(stop)
        new.id,new.replaces,new.stop_price="updated",oid,request.stop_price
        stop.status,stop.replaced_by="replaced",new.id
        b.orders[new.id]=far.legs[0]=new
        if fault=="wrong_chain":
            new.replaces="someone-else"
        if fault=="wrong_group":
            new.group_id="other"
        if fault=="changed_qty":
            new.qty="50"
        if fault=="lost":
            raise TimeoutError()
        if fault=="crash":
            raise KeyboardInterrupt()
        return new
    b.replace_order_by_id=patch
    if fault=="live":
        b._sandbox=False
    if fault=="crash":
        with pytest.raises(KeyboardInterrupt):
            pm.manage_runners(data,END,settings)
    else:
        pm.manage_runners(data,END,settings)
    assert len(calls)==int(fault not in ("live","gap","delayed","stopped","no_profit"))
    assert len(b.requests)==3 and not b.cancelled
    if fault in ("wrong_group","wrong_chain","changed_qty"):
        assert alerts and not pm.order_journal_healthy
        return
    assert not alerts
    if fault in ("normal","lost","crash","rejected"):
        fresh,_,alarms,_=fixture(tmp_path,d)
        fresh.trading_client=b
        fresh.stock_client=pm.stock_client
        assert fresh.reconcile_order_journal()
        fresh.manage_runners(data,END,settings)
        assert len(calls)==1 and not alarms
        if fault=="rejected":
            assert fresh.verified_positions["ABC"][1]==100-d
            return
        assert fresh.verified_positions["ABC"][1]==far.legs[0].stop_price
        far.status="canceled"
        update=far.legs[0]
        update.status,update.filled_qty="filled",update.qty
        assert fresh.reconcile_order_journal()
        assert fresh.order_journal.settled()
        assert len(fresh.order_journal.closed_trade_outcomes(require_reconciled=True))==1


@pytest.mark.parametrize("d",[1,-1])
def test_pivots_only_tighten(tmp_path,d):
    *_,args=fixture(tmp_path,d)
    def choose(lows,active):
        p=bars(d,lows)
        mid=p[-1].close
        return structural_stop(p,d,100,100+d*3,100+d*5,active,4,mid-.01,mid+.01,args[2])
    assert not choose([1.2,1.0],100-d)
    assert not choose([1.2,1.,1.2,.9,.8],100-d)
    assert not choose([1.2,1.,1.2],100+1.1*d)
    assert not choose([4.2,4,4.3],100-d)
    first=choose([1.2,1.,1.2],100-d)
    assert first
    next_move=choose([1.2,1.,2.,1.6,2.4],first["stop_price"])
    assert d*(next_move["stop_price"]-first["stop_price"])>0
