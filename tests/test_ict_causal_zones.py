from money_mintter.strategy.ict.backtest_entry_modes import gen_sweep_entries_enriched, NS_MIN
from money_mintter.strategy.ict.thresholds import ICTEquityThresholdProfile


def bar(m, o, h, l, c):
    return dict(time_ns=m*NS_MIN, open=o, high=h, low=l, close=c, hour=10, minute=m)


def signals(five, one, kind):
    rows = gen_sweep_entries_enriched(five, one, 0, len(five), None, [(99, "sweep")],
                                      slip=0, max_risk=float("inf"),
                                      thresholds=ICTEquityThresholdProfile(1, 5))
    return [row["ns"] // NS_MIN for row in rows if row["zt"] == kind]


def test_disp_fvg_waits_for_third_candle():
    five = [bar(0,99.5,100,99.5,99.8), bar(5,99,105,98,104), bar(10,104,105,103,104)]
    one = [bar(i,104,105,103,104) for i in range(10,15)]
    assert signals(five, one, "disp_fvg") == []
    assert signals(five, one + [bar(15,104,105,102,103)], "disp_fvg") == [16]


def test_ifvg_requires_post_displacement_bar():
    five = [bar(0,104,105,98,100.2), bar(5,100.2,105,100.1,104.5)]
    one = [bar(0,104,105,103,103.5), bar(1,103,103,101,101.5), bar(2,100,100,99.5,99.8),
           bar(3,100.3,101,100,100.5), bar(4,100.5,101,98,100.2), bar(5,100.2,105,100.1,104.5),
           *[bar(i,104.5,105,104,104.5) for i in range(6,10)]]
    assert signals(five, one, "ifvg") == []
    assert signals(five, one + [bar(10,102,105,102,104.5)], "ifvg") == [11]
