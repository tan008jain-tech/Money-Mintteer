from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from money_mintter.config import Settings
from money_mintter.domain import Side
from money_mintter.strategy.candles import Candle
from money_mintter.strategy.morning import NY, Signal, Pattern
from money_mintter.strategy.structure import confirmed_plan, plan_valid

AT = datetime(2026, 12, 1, 10, tzinfo=NY)
M = timedelta(minutes=1)


def scenario(d=1):
    sig = Signal("A", AT, Pattern.PULLBACK, Side.BUY if d>0 else Side.SELL, 10)
    def candle(i):
        p = 100 if i < 30 else 100.15
        h = 103 if i==12 else p+.1
        prices = (p,h,99.80,p) if d>0 else (200-p,100.20,200-h,200-p)
        return Candle("A", AT+(i-30)*M,*prices,50)
    return sig, [candle(i) for i in range(32)]


@pytest.mark.parametrize("d", [-1,1])
def test_structure(d):
    sig, bars = scenario(d)
    def check(b, delay=1, quotes=.02):
        return confirmed_plan(sig,b,(105,95),AT+delay*M,quotes,Settings())
    plan,reason=check(bars)
    assert reason=="confirmed"
    assert check(bars[:-1])[0]==plan
    assert plan.extension==100+5*d and plan.target==100+3*d
    assert plan.stop == pytest.approx(100-d*.23)
    assert not plan_valid(plan,100+d*2,Settings())
    assert check(bars,2)[1]=="missed_confirmation"
    assert check(bars,15)[1]=="expired"
    assert check(bars[:12]+bars[13:])[1]=="missing_path"
    altered = bars[:30]+[replace(bars[30],high=104,low=96)]
    assert check(altered)[0] is None
    assert check(bars,quotes=4)[1]=="insufficient_room"
    for n in range(30):
        assert check(bars[:n]+bars[n+1:])[0] is None


def test_reversal_requires_failed_extension_and_reclaim():
    sig,bars=scenario()
    sig=replace(sig,pattern=Pattern.REVERSAL)
    assert confirmed_plan(sig,bars,(105,95),AT+M,.02,Settings())[1]=="no_breach"
    bars[25]=replace(bars[25],low=99)
    assert confirmed_plan(sig,bars,(105,95),AT+M,.02,Settings())[0].stop==98.97
