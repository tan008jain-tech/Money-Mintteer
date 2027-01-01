import logging
from time import monotonic
from types import SimpleNamespace
import pytest

from money_mintter.core.morning_session import MorningSession, capacity_from_snapshot
from money_mintter.core.panel import Panel
from test_morning_report import series,CAP
from test_observation import S,T,M,window
from test_morning_execution import fixture


class Data:
    def get_stock_bars(self, request):
        return SimpleNamespace(data={s:series(s) for s in request.symbol_or_symbols})


def session(names=("ABC",)):
    p=Panel(T.date(),names,{s:"XLK" for s in names},{})
    return MorningSession(S,logging.getLogger(),(window(),p,{s:(105,95) for s in names},
                                                 {s:{} for s in names}))


def test_grid_to_paper_order_and_restart(tmp_path):
    pm,b,alarms,_=fixture(tmp_path)
    pm.stock_client.prices["ABC"]=100.15
    study=session()
    run=lambda s,at:s.cycle(pm,Data(),at,CAP,lambda:CAP,lambda:False)
    assert run(study,T)["signals"]==1 and not b.requests
    assert run(study,T+M)["orders_sent"]==1
    assert b.entry_count==1 and b.oco_count==2 and not alarms
    for other in (study,session()):
        assert run(other,T+M)["orders_sent"]==0
    assert b.entry_count==1


def test_skip_missed_grid_and_no_future_analysis():
    s=session()
    s.sample(Data(),T+M,monotonic()+3)
    assert not s.pending and T in s.grids
    s.sample(Data(),T,monotonic()+3)
    assert not s.pending
    s.sample(Data(),T+14*M,monotonic()+3)
    assert not s.pending


@pytest.mark.parametrize("side",[-1,1])
def test_cash_and_coverage(side):
    pm=SimpleNamespace(verified_positions={"ABC":(side*2,100+side)})
    p=dict(symbol="ABC",quantity=2,entry_price=100,current_price=100,side="BUY" if side>0 else "SELL")
    cap=lambda:capacity_from_snapshot(pm,S,2500,5000,[p],{"ABC"})
    assert cap().exposure==200 and cap().open_risk>0
    pm.verified_positions["ABC"]=(side*2,100-side)
    assert cap().open_risk>2
    p["quantity"]=3
    assert cap() is None


def test_replay_missed_grid_under_load():
    names=tuple("A"+chr(65+i//26)+chr(65+i%26) for i in range(500))
    s=session(names)
    s.sample(Data(),T+120*M,monotonic()+30)
    assert len(s.grids)==8 and not s.pending


def test_supervisor_to_real_paper_request_path(tmp_path):
    from money_mintter.core.live_bot import LiveMarketBot
    bot=LiveMarketBot(settings=S)
    pm,b,alerts,_=fixture(tmp_path)
    account=b.get_account()
    account.cash=account.last_equity=2500
    b.get_account=lambda:account
    pm.stock_client.prices["ABC"]=100.15
    bot.portfolio_manager,bot.trading_client,bot.stock_client=pm,b,Data()
    bot.morning=session()
    assert bot.run_cycle(T)["signals"]==1
    assert bot.run_cycle(T+M)["orders_sent"]==1
    entry=b.orders["entry-order-1"]
    b.get_all_positions=lambda:[SimpleNamespace(symbol="ABC",qty=entry.filled_qty,
                                                avg_entry_price=entry.filled_avg_price)]
    b.get=lambda url,params:[dict(id="1",order_id=entry.id,symbol="ABC",qty=entry.filled_qty,
                                  side=entry.side.value,price=entry.filled_avg_price,
                                  transaction_time=entry.filled_at.isoformat())]
    assert bot.run_cycle(T+150*M)["orders_sent"]==0
    assert not alerts and "ABC" in pm.verified_positions and pm.order_journal_healthy
    assert b.entry_count==1 and b.oco_count==2
    assert all(o.client_order_id.startswith("mm-morning-") for o in b.requests)
    assert bot.latest_state["open_positions"][0]["target_price"]==b.requests[-1].take_profit.limit_price


@pytest.mark.parametrize("late",[False, True])
def test_spy_coverage_reason_and_recovery(late):
    import json
    class Feed(Data):
        def get_stock_bars(self,request):
            result=super().get_stock_bars(request)
            if not late or len(request.symbol_or_symbols)>1:
                result.data.pop("SPY",None)
            return result
    s=session()
    s.sample(Feed(),T,monotonic()+12)
    event=json.loads(s.file.read_text())
    assert event["reason"]==("current" if late else "no_spy")
    assert bool(s.pending)==late
