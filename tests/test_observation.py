from datetime import datetime, timedelta
from types import SimpleNamespace
from dataclasses import replace
import pytest

from money_mintter.config import Settings
from money_mintter.core.observation import calendar_window, confirmation, decisions
from money_mintter.core.panel import Panel, MINUTE as M
from money_mintter.strategy.candles import Candle
from money_mintter.strategy.morning import NY
from test_structure import scenario

S = Settings()
T = datetime(2026,12,1,10,tzinfo=NY)


def window(t=T,close=16):
    def session(day):
        return SimpleNamespace(open=day.replace(hour=9, minute=30,tzinfo=None),
                               close=day.replace(hour=close, minute=0,tzinfo=None))
    return calendar_window([session(t-timedelta(days=1)),session(t)],t,S)


@pytest.mark.parametrize("month",[3,6,11,12])
def test_schedule(month):
    t = T.replace(month=month,day=10,hour=17)
    for close in (13,16):
        w = window(t,close)
        assert w.through.hour==13 and w.close.hour==close
        assert w.flatten < w.close and w.cutoff < w.flatten
        assert len(list(w.grid()))==8 and list(w.grid())[-1].hour==11
    assert not list(window(t.replace(hour=9,minute=59)).grid())
    with pytest.raises(ValueError):
        calendar_window([],t,S)


def test_confirmation_cutoff_and_pending():
    sig,bars = scenario()
    w = window()
    check = lambda w: confirmation(w,sig,bars,(105,95),.02,S)
    assert check(w)[1]=="pending"
    assert check(replace(w,through=T+M))[1]=="confirmed"
    assert check(replace(w,through=T+M,cutoff=T+2*M))[1]=="expired"
    assert check(replace(w,cutoff=T))[1]=="outside_grid"


def test_restart_observes_failed_extreme_no_retroactive_entry():
    p = Panel(T.date(),("A",),{}, {})
    def path(sym,sign):
        return [Candle(sym,T+i*M,100,104,96,100+3*(sign if i<0 or sym=="A" else 1),100)
                for i in range(-15,15)]
    series = {"A":path("A",-1),"SPY":path("SPY",-1)}
    w = window(T+15*M)
    samples = list(decisions(w,p,series))
    assert len(samples)==2 and not any(x[2] for x in samples)
    series["SPY"] = path("SPY",1)
    assert len(list(decisions(w,p,series))[0][2])==1
    assert list(decisions(w,p,series)) == list(decisions(w,p,series))
