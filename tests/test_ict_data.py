from __future__ import annotations

from datetime import datetime, timezone, timedelta, date as dt_date
from types import SimpleNamespace
from unittest.mock import MagicMock
import pytest

from alpaca.data.enums import DataFeed
from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
from money_mintter.strategy.candles import Candle
from money_mintter.strategy.ict.acquisition import fetch_ict_market_data, ICTAcquisitionResult
from money_mintter.strategy.ict.integration import run_ict_integration
from money_mintter.strategy.ict.adapter import (
    adapt_market_data,
    _previous_session_higher_timeframe_levels,
)


class MockBar:
    def __init__(self, timestamp: datetime, open: float, high: float, low: float, close: float, volume: float):
        self.timestamp = timestamp
        self.open = open
        self.high = high
        self.low = low
        self.close = close
        self.volume = volume


def test_default_sip_feed_and_identical_requests(monkeypatch) -> None:
    from zoneinfo import ZoneInfo
    client = MagicMock()

    class CapturedRequest:
        def __init__(self, symbol_or_symbols, timeframe, start, end, feed, page_token=None):
            self.symbol_or_symbols = symbol_or_symbols
            self.timeframe = timeframe
            self.start = start
            self.end = end
            self.feed = feed
            self.page_token = page_token

    monkeypatch.setattr("money_mintter.strategy.ict.acquisition.StockBarsRequest", CapturedRequest)

    kolkata_tz = ZoneInfo("Asia/Kolkata")
    start_local = datetime(2026, 10, 1, 20, 0, tzinfo=kolkata_tz)
    end_local = datetime(2026, 10, 1, 21, 30, tzinfo=kolkata_tz)

    start_utc = start_local.astimezone(timezone.utc)
    end_utc = end_local.astimezone(timezone.utc)

    b1_bar = MockBar(start_utc, 100.0, 101.0, 99.0, 100.5, 1000.0)
    b5_bar = MockBar(start_utc, 100.0, 102.0, 98.0, 101.0, 5000.0)

    resp_b1 = MagicMock(data={"AAPL": [b1_bar]}, next_page_token=None)
    resp_b5 = MagicMock(data={"AAPL": [b5_bar]}, next_page_token=None)
    client.get_stock_bars.side_effect = [resp_b1, resp_b5]

    result = fetch_ict_market_data(client, "AAPL", start_local, end_local)

    assert result.b1_success is True
    assert result.b5_success is True
    assert result.feed == "sip"

    calls = client.get_stock_bars.call_args_list
    assert len(calls) == 2

    req1 = calls[0][0][0]
    req2 = calls[1][0][0]

    assert req1.timeframe.amount == 1
    assert req1.timeframe.unit == TimeFrameUnit.Minute
    assert req2.timeframe.amount == 5
    assert req2.timeframe.unit == TimeFrameUnit.Minute
    assert req1.symbol_or_symbols == "AAPL"
    assert req2.symbol_or_symbols == "AAPL"

    assert req1.start == start_utc
    assert req2.start == start_utc
    assert req1.end == end_utc
    assert req2.end == end_utc

    assert req1.feed == DataFeed.SIP
    assert req2.feed == DataFeed.SIP


def test_naive_timestamp_rejected() -> None:
    client = MagicMock()
    start = datetime(2026, 10, 1, 14, 30, tzinfo=timezone.utc)
    end = datetime(2026, 10, 1, 16, 0, tzinfo=timezone.utc)

    naive_dt = datetime(2026, 10, 1, 14, 30)
    b1_bar = MockBar(naive_dt, 100.0, 101.0, 99.0, 100.5, 1000.0)
    resp_b1 = MagicMock(data={"AAPL": [b1_bar]}, next_page_token=None)
    resp_b5 = MagicMock(data={"AAPL": []}, next_page_token=None)
    client.get_stock_bars.side_effect = [resp_b1, resp_b5]

    with pytest.raises(ValueError, match="naive timestamp"):
        fetch_ict_market_data(client, "AAPL", start, end)


def test_duplicate_and_out_of_order_timestamps_rejected() -> None:
    client = MagicMock()
    start = datetime(2026, 10, 1, 14, 30, tzinfo=timezone.utc)
    end = datetime(2026, 10, 1, 16, 0, tzinfo=timezone.utc)

    t1 = start
    t2 = start + timedelta(minutes=1)

    # Duplicate timestamps
    b1_bars = [
        MockBar(t1, 100.0, 101.0, 99.0, 100.5, 1000.0),
        MockBar(t1, 100.5, 101.5, 100.0, 101.0, 1200.0),
    ]
    resp_b1 = MagicMock(data={"AAPL": b1_bars}, next_page_token=None)
    resp_b5 = MagicMock(data={"AAPL": []}, next_page_token=None)
    client.get_stock_bars.side_effect = [resp_b1, resp_b5]

    with pytest.raises(ValueError, match="duplicate candle timestamp"):
        fetch_ict_market_data(client, "AAPL", start, end)

    # Out-of-order timestamps
    client.reset_mock()
    b1_bars_unordered = [
        MockBar(t2, 100.5, 101.5, 100.0, 101.0, 1200.0),
        MockBar(t1, 100.0, 101.0, 99.0, 100.5, 1000.0),
    ]
    resp_b1_ord = MagicMock(data={"AAPL": b1_bars_unordered}, next_page_token=None)
    client.get_stock_bars.side_effect = [resp_b1_ord, resp_b5]

    with pytest.raises(ValueError, match="not strictly sorted"):
        fetch_ict_market_data(client, "AAPL", start, end)


def test_pagination_failure_halfway_clears_partial_stream() -> None:
    client = MagicMock()
    start = datetime(2026, 10, 1, 14, 30, tzinfo=timezone.utc)
    end = datetime(2026, 10, 1, 16, 0, tzinfo=timezone.utc)

    bar1 = MockBar(start, 100.0, 101.0, 99.0, 100.5, 1000.0)

    resp_b1_page1 = MagicMock(data={"AAPL": [bar1]}, next_page_token="token_page_2")
    client.get_stock_bars.side_effect = [
        resp_b1_page1,
        RuntimeError("Rate limit exceeded on page 2"),
        MagicMock(data={"AAPL": []}, next_page_token=None)
    ]

    result = fetch_ict_market_data(client, "AAPL", start, end)

    assert result.b1_success is False
    assert len(result.b1_candles) == 0
    assert result.error_message is not None
    assert "Rate limit" in result.error_message


def test_missing_or_empty_stream_not_fabricated() -> None:
    client = MagicMock()
    start = datetime(2026, 10, 1, 14, 30, tzinfo=timezone.utc)
    end = datetime(2026, 10, 1, 16, 0, tzinfo=timezone.utc)

    resp_b1 = MagicMock(data={"AAPL": []}, next_page_token=None)
    resp_b5 = MagicMock(data={"AAPL": []}, next_page_token=None)
    client.get_stock_bars.side_effect = [resp_b1, resp_b5]

    result = fetch_ict_market_data(client, "AAPL", start, end)

    assert result.b1_success is True
    assert result.b5_success is True
    assert result.b1_candles == ()
    assert result.b5_candles == ()


def test_integration_compatibility_with_iex_result(monkeypatch) -> None:
    client = MagicMock()
    start = datetime(2026, 10, 1, 14, 30, tzinfo=timezone.utc)
    end = datetime(2026, 10, 1, 16, 0, tzinfo=timezone.utc)

    b1_bars = [MockBar(start + timedelta(minutes=i), 100.0, 101.0, 99.0, 100.5, 1000.0) for i in range(10)]
    b5_bars = [MockBar(start + timedelta(minutes=i*5), 100.0, 102.0, 98.0, 101.0, 5000.0) for i in range(2)]

    resp_b1 = MagicMock(data={"AAPL": b1_bars}, next_page_token=None)
    resp_b5 = MagicMock(data={"AAPL": b5_bars}, next_page_token=None)
    client.get_stock_bars.side_effect = [resp_b1, resp_b5]

    result = fetch_ict_market_data(client, "AAPL", start, end, feed="iex")
    assert result.b1_success and result.b5_success
    assert result.feed == "iex"

    monkeypatch.setattr("money_mintter.strategy.ict.integration.generate_all", lambda eval_dates: ())

    adapter_res, signals = run_ict_integration(
        acquisition_result=result,
        as_of=datetime(2026, 10, 1, 16, 0, tzinfo=timezone.utc),
        evaluation_dates=[datetime(2026, 10, 1).date()],
    )

    assert adapter_res.symbol == "AAPL"
    assert adapter_res.feed == "iex"
    assert len(adapter_res.b1) == 10
    assert len(adapter_res.b5) == 2
    assert signals == ()


def test_sip_higher_timeframes_are_acquired_and_lookahead_filtered() -> None:
    client = MagicMock()
    start = datetime(2026, 10, 1, 14, 30, tzinfo=timezone.utc)
    end = datetime(2026, 10, 1, 16, 0, tzinfo=timezone.utc)

    b1 = MockBar(datetime(2026, 10, 1, 14, 59, tzinfo=timezone.utc), 100, 101, 99, 100.5, 1000)
    b5 = MockBar(datetime(2026, 10, 1, 14, 55, tzinfo=timezone.utc), 100, 102, 98, 101, 5000)

    one_hour = [
        MockBar(datetime(2026, 10, 1, 14, 0, tzinfo=timezone.utc), 100, 102, 99, 101, 6000),
        MockBar(datetime(2026, 10, 1, 15, 30, tzinfo=timezone.utc), 101, 103, 100, 102, 3000),
    ]
    four_hour = [
        MockBar(datetime(2026, 10, 1, 11, 0, tzinfo=timezone.utc), 99, 103, 98, 102, 24000),
        MockBar(datetime(2026, 10, 1, 14, 0, tzinfo=timezone.utc), 102, 104, 101, 103, 12000),
    ]
    daily = [
        MockBar(datetime(2026, 9, 30, 4, 0, tzinfo=timezone.utc), 98, 104, 97, 103, 100000),
        MockBar(datetime(2026, 10, 1, 4, 0, tzinfo=timezone.utc), 103, 106, 102, 105, 50000),
    ]
    client.get_stock_bars.side_effect = [
        MagicMock(data={"AAPL": [b1]}, next_page_token=None),
        MagicMock(data={"AAPL": [b5]}, next_page_token=None),
        MagicMock(data={"AAPL": one_hour}, next_page_token=None),
        MagicMock(data={"AAPL": four_hour}, next_page_token=None),
        MagicMock(data={"AAPL": daily}, next_page_token=None),
    ]

    result = fetch_ict_market_data(
        client,
        "AAPL",
        start,
        end,
        feed="sip",
        include_higher_timeframes=True,
    )

    assert result.higher_timeframes_requested is True
    assert result.higher_timeframes_success is True
    assert len(result.daily_candles) == 2
    assert len(result.four_hour_candles) == 2
    assert len(result.one_hour_candles) == 2

    requests = [call.args[0] for call in client.get_stock_bars.call_args_list]
    assert len(requests) == 5
    expected_timeframes = [
        (1, TimeFrameUnit.Minute),
        (5, TimeFrameUnit.Minute),
        (1, TimeFrameUnit.Hour),
        (4, TimeFrameUnit.Hour),
        (1, TimeFrameUnit.Day),
    ]
    for request, (amount, unit) in zip(requests, expected_timeframes):
        assert request.timeframe.amount == amount
        assert request.timeframe.unit == unit
        assert request.feed == DataFeed.SIP
        # alpaca-py normalizes Pydantic request datetimes to naive UTC.
        assert request.start == start.replace(tzinfo=None)
        assert request.end == end.replace(tzinfo=None)

    adapted = adapt_market_data(result, end)
    assert adapted.higher_timeframes_available is True
    assert len(adapted.daily) == 1
    assert len(adapted.four_hour) == 1
    assert len(adapted.one_hour) == 1
    assert adapted.daily[0]["close"] == pytest.approx(103)
    assert adapted.four_hour[0]["close"] == pytest.approx(102)
    assert adapted.one_hour[0]["close"] == pytest.approx(101)


def test_required_higher_timeframe_failure_fails_closed() -> None:
    client = MagicMock()
    start = datetime(2026, 10, 1, 14, 30, tzinfo=timezone.utc)
    end = datetime(2026, 10, 1, 16, 0, tzinfo=timezone.utc)
    b1 = MockBar(datetime(2026, 10, 1, 14, 59, tzinfo=timezone.utc), 100, 101, 99, 100.5, 1000)
    b5 = MockBar(datetime(2026, 10, 1, 14, 55, tzinfo=timezone.utc), 100, 102, 98, 101, 5000)
    client.get_stock_bars.side_effect = [
        MagicMock(data={"AAPL": [b1]}, next_page_token=None),
        MagicMock(data={"AAPL": [b5]}, next_page_token=None),
        MagicMock(data={"AAPL": []}, next_page_token=None),
    ]

    result = fetch_ict_market_data(
        client,
        "AAPL",
        start,
        end,
        feed="sip",
        include_higher_timeframes=True,
    )

    assert result.higher_timeframes_requested is True
    assert result.higher_timeframes_success is False
    with pytest.raises(ValueError, match="higher-timeframe hierarchy acquisition failed"):
        adapt_market_data(result, end)



def test_higher_timeframe_liquidity_uses_prior_sessions_only() -> None:
    current_date = dt_date(2026, 10, 1)
    adapter_result = SimpleNamespace(
        daily=(
            {"date": dt_date(2026, 9, 29), "high": 105.0, "low": 95.0},
            {"date": dt_date(2026, 9, 30), "high": 106.0, "low": 94.0},
            {"date": current_date, "high": 999.0, "low": 1.0},
        ),
        four_hour=(
            {"date": dt_date(2026, 9, 29), "high": 110.0, "low": 90.0},
            {"date": dt_date(2026, 9, 30), "high": 112.0, "low": 88.0},
            {"date": dt_date(2026, 9, 30), "high": 109.0, "low": 89.0},
            {"date": current_date, "high": 1200.0, "low": 0.5},
        ),
        one_hour=(
            {"date": dt_date(2026, 9, 29), "high": 108.0, "low": 92.0},
            {"date": dt_date(2026, 9, 30), "high": 111.0, "low": 87.0},
            {"date": dt_date(2026, 9, 30), "high": 107.0, "low": 91.0},
            {"date": current_date, "high": 1500.0, "low": 0.25},
        ),
    )

    levels = _previous_session_higher_timeframe_levels(adapter_result, current_date)
    prices = [price for price, _ in levels]

    assert 106.0 in prices
    assert 94.0 in prices
    assert 112.0 in prices
    assert 88.0 in prices
    assert 111.0 in prices
    assert 87.0 in prices
    assert 999.0 not in prices
    assert 1.0 not in prices
    assert 1200.0 not in prices
    assert 0.5 not in prices
    assert 1500.0 not in prices
    assert 0.25 not in prices
