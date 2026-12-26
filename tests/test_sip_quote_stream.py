from __future__ import annotations

import asyncio
import logging
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from alpaca.data.enums import DataFeed

from money_mintter.core.sip_quote_stream import SIPQuoteStream


class FakeStream:
    def __init__(self, api_key, secret_key, *, feed, data_timeout):
        self.api_key = api_key
        self.secret_key = secret_key
        self.feed = feed
        self.data_timeout = data_timeout
        self.handler = None
        self.symbols: list[str] = []
        self.started = threading.Event()
        self.stop_event = threading.Event()

    def subscribe_quotes(self, handler, *symbols):
        self.handler = handler
        new_symbols = [symbol for symbol in symbols if symbol not in self.symbols]
        self.symbols.extend(new_symbols)
        if self.started.is_set() and new_symbols:
            asyncio.run(self._emit(new_symbols))

    async def _emit(self, symbols):
        now = datetime.now(timezone.utc)
        for symbol in symbols:
            await self.handler(
                SimpleNamespace(
                    symbol=symbol,
                    timestamp=now,
                    bid_price=100.00,
                    ask_price=100.02,
                    bid_size=10,
                    ask_size=12,
                )
            )

    def run(self):
        self.started.set()
        asyncio.run(self._emit(list(self.symbols)))
        self.stop_event.wait(timeout=10)

    def stop(self):
        self.stop_event.set()


def test_sip_quote_stream_subscribes_only_requested_symbols_and_caches_quotes():
    created = {}

    def factory(api_key, secret_key, *, feed, data_timeout):
        stream = FakeStream(
            api_key,
            secret_key,
            feed=feed,
            data_timeout=data_timeout,
        )
        created["stream"] = stream
        return stream

    client = SIPQuoteStream(
        "paper-key",
        "paper-secret",
        logging.getLogger("test_sip_quote_stream"),
        data_timeout_seconds=45,
        stream_factory=factory,
    )
    client.subscribe(["aapl", "AAPL"])

    quote = client.get_latest_quote(
        "AAPL",
        max_age_seconds=10,
        max_future_skew_seconds=2,
        wait_seconds=1,
    )
    assert quote is not None
    assert quote.symbol == "AAPL"
    assert quote.bid_price == 100.00
    assert quote.ask_price == 100.02
    assert created["stream"].feed is DataFeed.SIP
    assert created["stream"].data_timeout == 45
    assert client.subscribed_symbols == ("AAPL",)

    client.subscribe(["MSFT"])
    msft = client.get_latest_quote(
        "MSFT",
        max_age_seconds=10,
        max_future_skew_seconds=2,
        wait_seconds=1,
    )
    assert msft is not None
    assert client.subscribed_symbols == ("AAPL", "MSFT")

    client.stop()
    assert created["stream"].stop_event.is_set()


def test_sip_quote_stream_rejects_stale_quotes():
    class StaleStream(FakeStream):
        async def _emit(self, symbols):
            old_time = datetime.now(timezone.utc) - timedelta(seconds=60)
            for symbol in symbols:
                await self.handler(
                    SimpleNamespace(
                        symbol=symbol,
                        timestamp=old_time,
                        bid_price=100.00,
                        ask_price=100.02,
                        bid_size=1,
                        ask_size=1,
                    )
                )

    created = {}

    def factory(api_key, secret_key, *, feed, data_timeout):
        stream = StaleStream(api_key, secret_key, feed=feed, data_timeout=data_timeout)
        created["stream"] = stream
        return stream

    client = SIPQuoteStream(
        "paper-key",
        "paper-secret",
        logging.getLogger("test_sip_quote_stream_stale"),
        stream_factory=factory,
    )
    quote = client.get_latest_quote(
        "AAPL",
        max_age_seconds=10,
        max_future_skew_seconds=2,
        wait_seconds=0.02,
    )
    assert quote is None
    client.stop()


def test_sip_quote_stream_does_not_cache_crossed_quotes():
    class CrossedStream(FakeStream):
        async def _emit(self, symbols):
            now = datetime.now(timezone.utc)
            for symbol in symbols:
                await self.handler(
                    SimpleNamespace(
                        symbol=symbol,
                        timestamp=now,
                        bid_price=100.03,
                        ask_price=100.02,
                        bid_size=1,
                        ask_size=1,
                    )
                )

    def factory(api_key, secret_key, *, feed, data_timeout):
        return CrossedStream(api_key, secret_key, feed=feed, data_timeout=data_timeout)

    client = SIPQuoteStream(
        "paper-key",
        "paper-secret",
        logging.getLogger("test_sip_quote_stream_crossed"),
        stream_factory=factory,
    )
    quote = client.get_latest_quote(
        "AAPL",
        max_age_seconds=10,
        max_future_skew_seconds=2,
        wait_seconds=0.02,
    )
    assert quote is None
    client.stop()


def test_portfolio_execution_quote_uses_stream_cache_instead_of_rest():
    from money_mintter.config import Settings
    from money_mintter.core.live_bot import LivePortfolioManager
    from money_mintter.core.sip_quote_stream import SIPQuote
    from money_mintter.domain import Side

    now = datetime.now(timezone.utc)
    calls = {}

    class FakeQuoteStream:
        def get_latest_quote(
            self,
            symbol,
            *,
            max_age_seconds,
            max_future_skew_seconds,
            wait_seconds,
        ):
            calls["args"] = (
                symbol,
                max_age_seconds,
                max_future_skew_seconds,
                wait_seconds,
            )
            return SIPQuote(
                symbol=symbol,
                timestamp=now,
                bid_price=100.00,
                ask_price=100.02,
                bid_size=10,
                ask_size=10,
            )

    class RestClient:
        def get_stock_latest_quote(self, request):
            raise AssertionError("production stream path must not fall back to REST")

    manager = LivePortfolioManager(
        object(),
        logging.getLogger("portfolio_uses_sip_stream"),
        stock_client=RestClient(),
        quote_stream=FakeQuoteStream(),
    )
    result = manager._get_execution_quote(
        "AAPL",
        Side.BUY,
        100.01,
        Settings(),
    )
    assert result == (100.02, 100.00, 100.02)
    assert calls["args"] == ("AAPL", 10.0, 2.0, 5.0)


def test_dynamic_subscription_can_receive_concurrent_quote():
    class ConcurrentStream(FakeStream):
        def subscribe_quotes(self, handler, *symbols):
            if self.started.is_set():
                callback = threading.Thread(target=asyncio.run, args=(self._emit(["AAA"]),))
                callback.start()
                callback.join(1)
                assert not callback.is_alive(), "SDK loop blocked on the cache lock"
            super().subscribe_quotes(handler, *symbols)

    client = SIPQuoteStream("x", "y", logging.getLogger(), stream_factory=ConcurrentStream)
    try:
        client.subscribe(["AAA"])
        assert client._stream.started.wait(1)
        client.subscribe(["BBB"])
        assert client.subscribed_symbols == ("AAA", "BBB")
    finally:
        client.stop()


def test_unresponsive_subscription_fails_closed():
    import pytest
    gate = threading.Event()

    class BlockedStream(FakeStream):
        def subscribe_quotes(self, handler, *symbols):
            gate.wait(2)

    client = SIPQuoteStream("x", "y", logging.getLogger(),
                            data_timeout_seconds=.05, stream_factory=BlockedStream)
    try:
        with pytest.raises(RuntimeError):
            client.subscribe(["ABC"])
        assert isinstance(client.last_error, TimeoutError)
        with pytest.raises(RuntimeError):
            client.subscribe(["XYZ"])
    finally:
        gate.set()
        client.stop()


def test_newer_bad_markets_invalidate_and_require_fresh_recovery():
    client = SIPQuoteStream("x", "y", logging.getLogger())
    client._subscribed.add("ABC")
    now = datetime.now(timezone.utc)

    def push(ts, bid, ask):
        asyncio.run(client._handle_quote(dict(symbol="ABC", timestamp=ts,
                                               bid_price=bid, ask_price=ask)))

    def read():
        return client.get_latest_quote("ABC", max_age_seconds=10, wait_seconds=0)

    for bid, ask in [(101, 100), (100, 100), (0, 0), ("bad", 101), (99, float("nan"))]:
        push(now, 99, 100)
        assert read() is not None
        push(now, bid, ask)
        push(now - timedelta(seconds=1), 99, 100)
        assert read() is None

    push(now, 99, 100)
    push(now + timedelta(hours=1), 99, 100)
    assert read() is None
    push(now, 100, 101)
    assert read().bid_price == 100
    push(now - timedelta(seconds=1), 0, 0)
    assert read().bid_price == 100
