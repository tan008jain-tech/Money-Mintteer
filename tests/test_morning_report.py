from datetime import datetime, timedelta, timezone
from dataclasses import replace
from types import SimpleNamespace
import json
import pytest

from money_mintter.core.morning_report import build, save_report
from money_mintter.core.panel import Panel, MINUTE as M
from money_mintter.core.risk import Capacity
from money_mintter.strategy.candles import Candle
from test_observation import window, T, S
from test_structure import scenario

CAP = Capacity(2500,5000,0,0,frozenset())


def series(s):
    _,bars = scenario()
    bars = [replace(b,symbol=s,vwap=99.9) for b in bars]
    bars[15] = replace(bars[15],open=99,low=98.6)
    bars[25] = replace(bars[25],open=100.1)
    bars.extend(replace(bars[-1],timestamp=T+i*M) for i in range(2,180))
    bars[45] = replace(bars[45],high=104)
    return bars


def test_no_label_leakage_and_recompute_rank(tmp_path):
    names = tuple("ABCDEFGH")
    p = Panel(T.date(),names,{s:"XLK" for s in names},{})
    paths = {s:series(s) for s in (*names,"XLK","SPY")}
    def run(through):
        return build(window(through),p,paths,{s:(105,95) for s in names},
                     {s:{"shortable":True} for s in names},CAP,S)
    partial = run(T+3*M)
    complete = run(T+180*M)
    assert len(complete["grid"])==8 and complete["direction"]["reference"]==5
    assert complete["first_touch"]=={"target":5}
    assert partial["first_touch"]=={"unknown":5}
    assert partial["reasons"]=={"modeled":5,"occupied":3}
    assert all(t["timed_bp"] is None for t in partial["predictions"])
    ignore = {"timed_bp","spy_timed_bp","comparison"}
    def inputs(report):
        return [{k:v for k,v in t.items() if k not in ignore} for t in report["predictions"]]
    assert inputs(partial)==inputs(complete)
    for path in paths.values():
        path[45]=replace(path[45],high=100.3,low=95)
    other = run(T+180*M)
    assert other["first_touch"]=={"stop":5} and inputs(other)==inputs(complete)
    first = save_report(complete,tmp_path)
    second = save_report(other,tmp_path)
    assert first!=second and json.loads(first.read_text())["first_touch"]=={"target":5}


def test_read_only_cli_and_incomplete_run(tmp_path,monkeypatch):
    import money_mintter.main as launcher
    import money_mintter.core.observation as obs

    inputs = (window(T),Panel(T.date(),("A",),{},{}),{}, {}, {})
    b = SimpleNamespace(get_account=lambda:SimpleNamespace(status=launcher.AccountStatus.ACTIVE,
        account_blocked=False,trading_blocked=False,trade_suspended_by_user=False,
        equity=2500,buying_power=5000),get_all_positions=lambda:[],get_orders=lambda req:[])
    for key in ("APCA_API_KEY_ID","APCA_API_SECRET_KEY"):
        monkeypatch.setenv(key,"private_dummy")
    monkeypatch.setenv("MM_LOG_DIR",str(tmp_path))
    monkeypatch.setattr("sys.argv",["mm","--observe"])
    monkeypatch.setattr(launcher,"StockHistoricalDataClient",lambda *args: object())
    monkeypatch.setattr(launcher.live_bot,"_create_trading_client",lambda *args:b)
    monkeypatch.setattr(launcher,"apply_default_timeout",lambda *args:None)
    monkeypatch.setattr(obs,"collect",lambda *args:inputs)
    assert launcher.main()==1
    def timeout(*args):
        raise TimeoutError("private_dummy")
    monkeypatch.setattr(obs,"collect",timeout)
    assert launcher.main()==1
    paths = list(tmp_path.glob("morning-*.json"))
    assert len(paths)==2 and all("private_dummy" not in f.read_text() for f in paths)
    monkeypatch.setattr("sys.argv",["mm","--observe","--session"])
    with pytest.raises(SystemExit):
        launcher.main()


def test_collect_full_session_with_read_methods_only(monkeypatch,tmp_path):
    import money_mintter.core.observation as obs
    names = ["A"+chr(65+i//26)+chr(65+i%26) for i in range(500)]
    class Broker:
        def get_clock(self):
            return SimpleNamespace(timestamp=T+180*M)
        def get_all_assets(self,req):
            return [dict(symbol=s, status="active",asset_class="us_equity",
                         name="Common",exchange="NASDAQ",tradable=True,shortable=True) for s in names]
        def get_calendar(self,req):
            return [SimpleNamespace(open=day.replace(hour=9,minute=30,tzinfo=None),
                                    close=day.replace(hour=16,tzinfo=None))
                    for day in [T-timedelta(days=1),T]]
    class Data:
        def get_stock_bars(self,req):
            assert req.feed.value=="sip"
            if str(req.timeframe)=="1Day":
                return SimpleNamespace(data={s:[Candle(s,T-timedelta(days=16-i),100,105,95,100+i%3,20)
                    for i in range(16)] for s in req.symbol_or_symbols})
            return SimpleNamespace(data={s:series(s) for s in req.symbol_or_symbols})
    class Clock(datetime):
        @classmethod
        def now(cls,tz=timezone.utc):
            return (T+180*M).astimezone(tz)
    monkeypatch.setattr(obs,"datetime",Clock)
    args=obs.collect(Broker(),Data(),S,tmp_path)
    assert len(args[1].members)==len(args[3])==500
    result = build(*args,CAP,S)
    assert result["orders_sent"]==0
    assert len(result["predictions"])==500
    assert result["first_touch"]=={"target":5}
