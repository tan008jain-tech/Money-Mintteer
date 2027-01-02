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


def test_repeat_snapshot_is_fresh_only_under_original_timestamp(monkeypatch):
    now = datetime.now(timezone.utc)
    item = NS(timestamp=now, symbol="ABC", bid_price=14.67, ask_price=14.68)
    stream = SIPQuoteStream("x","y",logging.getLogger(),
                            snapshot_client=NS(get_stock_latest_quote=lambda r: {"ABC": item}))
    stream._run_finished=True
    read=lambda:stream.get_latest_quote("ABC",max_age_seconds=10,wait_seconds=0)
    first=read()
    assert first and read()==first
    item.ask_price=14.69
    assert read() is None  # conflicting values for one timestamp
    item.ask_price=14.68
    assert read() is None
    item.timestamp=now+timedelta(milliseconds=100)
    assert read()
    item.timestamp=now
    assert read() is None
    item.timestamp=now+timedelta(milliseconds=100)
    monkeypatch.setattr(stream,"age_bounds",lambda _: (11.,11.))
    assert read() is None
