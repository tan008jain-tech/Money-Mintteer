from datetime import datetime, timezone
from dataclasses import replace
import random

from money_mintter.config import Settings
from money_mintter.core.risk import Capacity, allocate, downside, rank_plans, route_cost
from money_mintter.domain import Side
from money_mintter.strategy.morning import Pattern, Signal, TradePlan

T = datetime(2026,12,1,15,tzinfo=timezone.utc)
S = Settings()
C = Capacity(2500,5000,0,0,frozenset())


def make(s="A", p=100, d=1, risk=1, reward=3):
    signal = Signal(s,T,Pattern.PULLBACK,Side.BUY if d>0 else Side.SELL,12)
    return TradePlan(signal,T,p,p-d*risk,p+d*reward,"pivot","pullback")


def test_ranking_and_reservations():
    a,b,c=make("A"),make("B",reward=5),make("C",p=501)
    results, reject=rank_plans([(x,x.entry,.02) for x in [a,b,c]],C,S)
    assert reject[0][0] == c
    assert results[0][0]==b and results[0][1].quantity==5
    assert allocate(a,100,.02,replace(C,reserved_cash=2200),S).quantity==3
    assert not allocate(a,100,.02,C.take("A",2,100,3),S).approved
    assert downside(3,10,11,.05)==downside(-3,10,9,.05)==3*.05
    assert route_cost(S,10,100,.02,portions=(3,7)) > route_cost(S,10,100,.02)


def test_capital_and_loss_bounds_after_each_choice():
    rng=random.Random(5)
    for _ in range(500):
        c=replace(C,buying_power=rng.uniform(1,5000))
        for i in range(10):
            p=rng.uniform(5,510)
            d=rng.choice([-1,1])
            risk=p*rng.uniform(.001,.07)
            t=make(str(i),p,d,risk,risk*2)
            result=allocate(t,p,.01,c,S)
            if not result.approved:
                continue
            assert isinstance(result.quantity,int)
            assert result.capital_at_risk<=12.5 and result.quantity*p<=500
            q=rng.randint(1,result.quantity)
            c=c.take(str(i),q,p,q*risk+route_cost(S,q,max(t.stop,t.target),.01))
            assert c.open_risk<=50 and c.exposure<=2500 and c.buying_power>=0
            assert len(c.occupied)<=5
