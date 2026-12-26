from dataclasses import replace
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from money_mintter.strategy.candles import Candle
from money_mintter.strategy.ict.adapter import _create_verified_acquisition_result
from money_mintter.strategy.ict.integration import generate_production_ict_signals, select_opposing_liquidity_target
from money_mintter.strategy.ict.v106_dynamic_rr_zone_entry import detect_sweep_at, get_liquidity_levels

START = datetime(2026, 12, 22, 10, tzinfo=ZoneInfo("America/Chicago"))


def candle(m, o, h, low, c):
    return Candle("ABC", START+timedelta(minutes=m), o, h, low, c, 1000)


def replay(*, through=20, breach=None, gap=False, short=False, close=103):
    one = [candle(-1440+i, 100, 111, 99, 100) for i in range(5)]
    one.extend(candle(i, 99.8, 100, 99.5, 99.8) for i in range(-70, 5))
    one.append(candle(5, 99, 105, 98, 104))
    shift = 5 if gap else 0
    one.extend(candle(i + (shift if i >= 10 else 0), 104, 105, 103, 104) for i in range(6, 15))
    one.append(candle(15+shift, 104, 105, 101, close))
    for minute in range(16, through):
        one.append(candle(minute+shift, 103, 112 if breach in ("target", "both") else 104,
                          97 if breach in ("stop", "both") else 98.8 if breach == "zone" else 102,
                          99 if breach == "zone" else 103))
    if short:
        one = [Candle(b.symbol, b.timestamp, 200-b.open, 200-b.low, 200-b.high, 200-b.close, b.volume)
               for b in one]
    five = []
    for i in range(0, len(one)-4, 5):
        bars = one[i:i+5]
        five.append(Candle("ABC", bars[0].timestamp, bars[0].open, max(x.high for x in bars),
                           min(x.low for x in bars), bars[-1].close, 5000))
    prior = (five[0],)
    data = _create_verified_acquisition_result(
        "ABC", tuple(one), tuple(five), "sip", True, True, daily_candles=prior,
        one_hour_candles=prior, four_hour_candles=prior,
        higher_timeframes_requested=True, higher_timeframes_success=True)
    at = START + timedelta(minutes=through+shift, seconds=20)
    return generate_production_ict_signals(data, at)[1]


@pytest.mark.parametrize("short", [False, True])
def test_confirmation_is_stable_until_consumed(short):
    initial, = replay(through=16, short=short)
    later, = replay(short=short)
    assert initial.checked_through == START + timedelta(minutes=16)
    assert later.checked_through == START + timedelta(minutes=20)
    assert initial == replace(later, checked_through=initial.checked_through)
    assert initial.stop_price > 102 if short else initial.stop_price < 98
    assert initial.target_price == (89 if short else 111)
    for breach in ("stop", "target", "both"):
        assert not replay(short=short, breach=breach)
    # Only a completed 5m close through the zone invalidates it before the stop.
    assert replay(short=short, breach="zone", through=19)
    assert not replay(short=short, breach="zone", through=20)
    assert not replay(short=short, gap=True)
    assert not replay(short=short, close=104.50, through=16)
    # A later, genuine inside close is a new confirmation.
    assert replay(short=short, close=104.50)[0].timestamp.minute == 17


def test_direction_and_rr_boundary():
    assert select_opposing_liquidity_target([(100.5, "daily_low"), (101.10, "pdh")],
                                            "bull", 100, 99) == (101.10, "pdh", 1.1)
    assert select_opposing_liquidity_target([(99.5, "daily_high"), (98.90, "pdl")],
                                            "bear", 100, 101) == (98.90, "pdl", 1.1)
    assert select_opposing_liquidity_target([(101.09, "pdh")], "bull", 100, 99) is None
    levels = [(99, "pdl"), (101, "pdh")]
    bars = [dict(open=100, high=102, low=98, close=100)]
    assert detect_sweep_at(bars, 0, levels) == detect_sweep_at(bars, 0, levels[::-1]) == (None, None, None)


def test_monday_uses_regular_friday_and_final_premarket_half_hour():
    bars = [dict(hour=h, minute=m, high=p, low=p-1) for h,m,p in
            [(14, 0, 112), (17, 0, 150), (8, 25, 109), (8, 30, 119)]]
    levels = get_liquidity_levels(bars, {1: (0, 2), 2: (2, 4)}, 2, [1, 2], dedup_distance=.01)
    assert (112, "pdh") in levels and (109, "premarket_h") in levels


def test_later_pivot_cannot_validate_an_earlier_sweep():
    bars = [dict(time_ns=0, open=100, low=98, high=101, close=100),
            dict(time_ns=300_000_000_000, open=100, low=100, high=101, close=100)]
    assert detect_sweep_at(bars, 1, [(99, "ses_sl", 1)]) == (None, None, None)
    assert detect_sweep_at(bars, 1, [(99, "ses_sl", 0)]) == ("bull", 99, 0)
    assert detect_sweep_at([dict(bars[0], open=98)], 0, [(99, "pdl")]) == (None, None, None)


def test_incremental_refresh_replaces_window_and_never_hides_gaps():
    from money_mintter.strategy.ict.acquisition import refresh_ict_market_data
    bars = tuple(candle(i, 100, 101, 99, 100) for i in range(20))
    old = _create_verified_acquisition_result("ABC", bars, bars[::5], "sip", True, True,
                                               higher_timeframes_requested=True, higher_timeframes_success=True)
    fresh = bars[5:10] + bars[11:] + (candle(20, 100, 101, 99, 100),)
    update = _create_verified_acquisition_result("ABC", fresh, bars[5::5], "sip", True, True)
    calls = []

    def refresh(delta, end=21):
        def fetch(client, symbol, start, until, *, feed, include_higher_timeframes):
            calls.append((start, include_higher_timeframes))
            return old if include_higher_timeframes else delta

        return refresh_ict_market_data(fetch, None, "ABC", START, START+timedelta(minutes=end),
                                       "sip", (START+timedelta(minutes=20), old))

    assert refresh(update).b1_candles == bars[:5] + fresh
    assert calls == [(START+timedelta(minutes=5), False)]
    for invalid in [replace(update, b1_success=False), replace(update, feed="iex"),
                    replace(update, symbol="XYZ"), replace(update, _token=None)]:
        with pytest.raises(ValueError):
            refresh(invalid)
    assert refresh(update, end=60) is old
    assert calls[-1] == (START, True)


def test_shortlist_mirrored_moves():
    from money_mintter.core.selector import select_layer4_candidates

    def trend(symbol, direction):
        return [replace(candle(i, p, p+.5, p-.5, p), symbol=symbol)
                for i in range(35) for p in [100 + (i-20) * direction * .05]]

    up, down = sorted(select_layer4_candidates(
        ["ABC", "DEF"], {"ABC": trend("ABC", 1), "DEF": trend("DEF", -1)},
        spy_bars=trend("SPY", 0)), key=lambda item: item.symbol)
    assert up.s_rs_spy > .5 > down.s_rs_spy
    assert up.score == pytest.approx(down.score)
