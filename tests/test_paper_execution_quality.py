import asyncio
from datetime import datetime, timedelta, timezone
import logging
import time
from types import SimpleNamespace as NS

from alpaca.data.enums import DataFeed
from money_mintter.core.sip_quote_stream import SIPQuoteStream


def test_same_feed_recovery_only_after_miss_and_never_behind_invalid_market():
    now = datetime.now(timezone.utc)
    item = NS(timestamp=now, symbol="ABC", bid_price=12, ask_price=12.01)
    requests = []

    def snapshot(request):
        requests.append(request)
        return {"ABC": item}

    stream = SIPQuoteStream("x", "y", logging.getLogger(),
                            snapshot_client=NS(get_stock_latest_quote=snapshot))
    stream._subscribed.add("ABC")

    def read():
        return stream.get_latest_quote("ABC", max_age_seconds=10, wait_seconds=0)

    assert read().source == "REST"
    assert requests[0].feed == DataFeed.SIP
    asyncio.run(stream._handle_quote(item))
    assert read().source == "WebSocket" and len(requests) == 1
    asyncio.run(stream._handle_quote(dict(symbol="ABC", timestamp=now, bid_price=12, ask_price=12)))
    assert read() is None
    item.timestamp = now + timedelta(seconds=3)
    assert read() is None
    item.timestamp = now + timedelta(milliseconds=50)
    item.symbol = "XYZ"
    assert read() is None
    item.symbol = "ABC"
    assert read().bid_price == 12


def test_broker_time_handles_local_clock_lag_but_not_future_ticks():
    now = datetime.now(timezone.utc) + timedelta(seconds=3)
    stream = SIPQuoteStream("x", "y", logging.getLogger())
    stream._subscribed.add("ABC")
    stream.observe_clock(now, time.monotonic()-.1)
    for seconds, expected in [(0, True), (3, False), (-12, False)]:
        asyncio.run(stream._handle_quote(dict(symbol="ABC", timestamp=now+timedelta(seconds=seconds),
                                               bid_price=12, ask_price=12.01)))
        assert bool(stream.get_latest_quote("ABC", max_age_seconds=10, wait_seconds=0)) == expected


def test_same_time_volume_uses_prior_sessions_not_local_surge():
    from money_mintter.core.opportunity import NY, relative_volume
    from money_mintter.strategy.candles import Candle

    # Compare across the US clock change. No premarket data or missing minutes.
    end = datetime(2026, 3, 9, 9, 34, tzinfo=NY)
    bars = [Candle("ABC", (end-timedelta(days=d, minutes=m)).astimezone(timezone.utc),
                   12, 13, 11, 12, 300 if d == 0 else 100)
            for d in (7, 6, 5, 4, 3, 0) for m in range(4, -1, -1)]
    assert relative_volume(bars) == 3
    assert relative_volume(bars[1:]) is None
    assert relative_volume(bars[:-1]) is None


def test_retest_focus_expires_after_first_close_inside_zone():
    from money_mintter.core.opportunity import developing_retest
    from money_mintter.strategy.candles import Candle

    start = datetime(2026, 12, 30, 15, tzinfo=timezone.utc)
    bars = [Candle("ABC", start+timedelta(minutes=k), price, price+.1, price-.1, price, 100)
            for k, price in enumerate([10]*5+[10.2,10.4,10.6,10.8,11]+[12]*5+[11,11])]
    assert not developing_retest(bars[:14])
    assert developing_retest(bars[:16])
    assert not developing_retest(bars)
    assert not developing_retest(bars[1:16])


def test_follow_up_keeps_leaders_and_only_promotes_current_reserves():
    from money_mintter.core.opportunity import follow_up
    ranked = [NS(symbol=s) for s in "ABCDEFGHI"]
    assert "".join(r.symbol for r in follow_up(ranked, {"F","H","I"}, 5)) == "ABCFHDEGI"


def test_evidence_can_promote_a_break_or_demote_nested_sweeps():
    from money_mintter.core.opportunity import paper_score, paper_wait
    from money_mintter.domain import Side

    for d in (1, -1):
        c = dict(stock=-d*.005, rs=.5-d*.1, sector_rs=.5+d*.1, close=100,
                 prior_high=101, prior_low=99, vwap=100-d, open=100-d, last_open=100+d)
        i = NS(side=Side.BUY if d>0 else Side.SELL, score=4, context=c,
               confirmations=("sweep", "sw15"), zone_type="disp_fvg", zone_top=101,
               zone_bot=99, sweep_ns=1, timestamp_ns=10)
        assert paper_score(i) == 3
        assert paper_wait(i)
        c.update(close=100+2*d, stock=.01*d, rs=.5+.1*d)
        i.score, i.confirmations = 2, ("sw15",)
        assert paper_score(i) == 4
        assert not paper_wait(i)
        i.timestamp_ns += 121*60*10**9
        c.update(close=100)
        assert "old sweep" in paper_wait(i)


def test_shadow_trail_accounts_for_filled_size_and_giveback():
    from money_mintter.core.profit_review import cost_floor, review
    model = dict(estimated_commission_per_order_usd=.35, estimated_commission_per_share_usd=.0035,
                 estimated_exit_spread_per_share_usd=.025, estimated_exit_slippage_per_share_usd=.075)
    partial = cost_floor(model, {"filled_qty": "1"})
    full = cost_floor(model, {"filled_qty": "3"})
    assert abs(partial-.8) < 1e-8 and full < .34
    assert cost_floor(None, {"filled_qty": "1"}) is None
    start = datetime(2026, 12, 29, 18, tzinfo=timezone.utc)
    step = timedelta(minutes=1)
    for d in (-1, 1):
        bars = [NS(timestamp=start+i*step, close=100+d*x, low=100+d*x-.05, high=100+d*x+.05)
                for i,x in enumerate((.55, .6, .65, .20))]
        args = (bars, 100, 100-d, d, start)
        assert review(*args, start+4*step, cost=partial)["proposed_stop"] is None
        assert review(*args, start+3*step, cost=full)["shadow_exit"] is None
        assert review(*args, start+4*step, cost=full)["shadow_exit"]["net_at_close_per_share"] < 0
        assert review(bars[1:], *args[1:], start+4*step, cost=full)["shadow_exit"] is None


def test_newer_locked_snapshot_invalidates_concurrent_older_stream_quote():
    now = datetime.now(timezone.utc)

    def snapshot(request):
        asyncio.run(stream._handle_quote(dict(symbol="ABC", timestamp=now-timedelta(seconds=1),
                                               bid_price=10, ask_price=11)))
        return {"ABC": NS(symbol="ABC", timestamp=now, bid_price=11, ask_price=11)}

    stream = SIPQuoteStream("x", "y", logging.getLogger(),
                            snapshot_client=NS(get_stock_latest_quote=snapshot))
    stream._subscribed.add("ABC")
    for _ in range(2):
        assert stream.get_latest_quote("ABC", max_age_seconds=10, wait_seconds=0) is None
    assert "ABC" not in stream._quotes
