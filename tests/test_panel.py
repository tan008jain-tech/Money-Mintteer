from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from money_mintter.core.panel import (MINUTE, NY, Panel, SessionBars, observations,
                                      panel_for, read_sip)
from money_mintter.strategy.candles import Candle

AT = datetime(2026, 12, 1, 10, tzinfo=NY)


def bars(s, at=AT):
    return [Candle(s, at-i*MINUTE, 99, 105, 98, 100, 200, 99, 10) for i in range(15, 0, -1)]


def test_month_only_correlations_and_full_panel():
    names = {"A"+chr(65+i//26)+chr(65+i%26): "Common" for i in range(550)}
    history = {s: [Candle(s, AT-timedelta(days=30-i), 20, 40, 18, 20+i%3, 100)
                   for i in range(16)] for s in [*names, "XLK", "XLI", "XYZ"]}
    names["XYZ"] = "Example ETF"
    p = panel_for(AT.date(), names, history)
    assert len(p.members) == 500 and p.members == tuple(sorted(names)[:500])
    assert set(p.proxies.values()) == {"XLK"}
    history["AAA"].extend(bars("AAA"))
    assert panel_for(AT.date(), names, history) == p


@pytest.mark.parametrize("at", [AT, AT.replace(month=6), AT.replace(month=3, day=9)])
def test_session_snapshot_causal_and_gap_sensitive(at):
    p = Panel(at.date().replace(day=1), ("AAA","BBB"), {"AAA":"XLK"}, {})
    x = {s: bars(s, at) for s in ["AAA","BBB","SPY","XLK"]}
    x["BBB"][0] = replace(x["BBB"][0], open=100)
    a,b = observations(p, x, at)
    assert a.breadth == .5 and b.direction == 0
    assert a.move15 == a.move5 == a.spy == a.proxy == a.vwap_distance
    assert b.proxy is None
    x["AAA"].extend([replace(x["AAA"][-1], timestamp=at, close=101)])
    assert observations(p,x,at) == [a,b]
    for i in range(15):
        result = observations(p, {**x,"AAA":x["AAA"][:i]+x["AAA"][i+1:]}, at)
        assert len(result) == 1 and result[0].breadth == 0
    x["AAA"].append(replace(x["AAA"][0], close=104))
    assert len(observations(p,x,at)) == 1


def test_refresh_removes_omitted_symbol_and_late_batch_does_not_publish():
    class API:
        calls=0
        def get_stock_bars(self, req):
            assert req.feed.value=="sip" and req.limit is None
            self.calls += 1
            return SimpleNamespace(data={"A":bars("A")} if self.calls==1 else {})
    c = API()
    cache = SessionBars(Panel(AT.date(), ("A",), {}, {}))
    assert len(cache.update(c, AT)["A"]) == 15
    assert cache.update(c, AT+MINUTE)["A"] == []
    assert len(cache.series["A"]) == 0
    with pytest.raises(TimeoutError):
        cache.update(c, AT+2*MINUTE, deadline=0)
    assert cache.through == AT+MINUTE
    read_sip(c, map(str,range(501)), AT, AT+MINUTE)
    assert c.calls==8


def test_cache_frozen_until_next_month(tmp_path):
    from money_mintter.core.panel import monthly_panel

    class Client:
        def get_stock_bars(self, req):
            return SimpleNamespace(data={
                s: [Candle(s, AT-timedelta(days=30-i), 20, 40, 18, 20+i%3, 100)
                    for i in range(16)] for s in req.symbol_or_symbols})
    names = {"A"+chr(65+i//26)+chr(65+i%26): "Common" for i in range(550)}
    a = monthly_panel(AT.date(), names, Client(), tmp_path)
    assert monthly_panel(AT.date(), {}, None, tmp_path) == a
    f = next(tmp_path.glob("*.json"))
    f.write_text(f.read_text().replace('"sip"', '"iex"'))
    with pytest.raises(ValueError):
        monthly_panel(AT.date(), names, None, tmp_path)
