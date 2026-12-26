from __future__ import annotations

import logging
from datetime import datetime, timezone, timedelta
from dataclasses import replace
from typing import Any, Sequence

from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import StockBarsRequest
from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
from alpaca.data.enums import DataFeed

from money_mintter.strategy.candles import Candle
from money_mintter.strategy.ict.adapter import (
    _validate_and_sort_candles, ICTAcquisitionResult, _create_verified_acquisition_result,
    _TRUSTED_ACQUISITION_TOKEN,
)

logger = logging.getLogger(__name__)


def fetch_ict_market_data(
    stock_client: StockHistoricalDataClient,
    symbol: str,
    start: datetime,
    end: datetime,
    feed: str = "sip",
    *,
    include_higher_timeframes: bool = False,
) -> ICTAcquisitionResult:
    """
    Retrieve direct 1-minute and 5-minute equity candles using one explicitly
    selected feed for both streams. Production supplies SIP; feed provenance is
    retained. Handles pagination correctly and validates output streams.
    """
    if start.tzinfo is None or start.utcoffset() is None:
        raise ValueError(f"naive or invalid timezone start datetime encountered: {start}")
    start = start.astimezone(timezone.utc)

    if end.tzinfo is None or end.utcoffset() is None:
        raise ValueError(f"naive or invalid timezone end datetime encountered: {end}")
    end = end.astimezone(timezone.utc)

    feed_val = str(getattr(feed, "value", feed)).strip().lower()
    if feed_val not in ("iex", "sip"):
        raise ValueError("ICT acquisition feed must be either 'iex' or 'sip'")
    feed_enum = DataFeed.SIP if feed_val == "sip" else DataFeed.IEX

    b1_bars_raw = []
    b1_success = False
    b1_error = None

    try:
        page_token = None
        while True:
            req = StockBarsRequest(
                symbol_or_symbols=symbol,
                timeframe=TimeFrame.Minute,
                start=start,
                end=end,
                feed=feed_enum,
                page_token=page_token,
            )
            resp = stock_client.get_stock_bars(req)
            resp_data = getattr(resp, "data", {}) or {}
            bars = []
            for sym_key, b_list in resp_data.items():
                if str(sym_key) == symbol or (isinstance(sym_key, (list, tuple)) and symbol in sym_key):
                    bars.extend(b_list)
            b1_bars_raw.extend(bars)

            page_token = getattr(resp, "next_page_token", None)
            if not page_token:
                break
        b1_success = True
    except Exception as e:
        b1_error = str(e)
        b1_bars_raw = []  # Clear any partial bars on pagination/stream failure
        logger.error(f"[ICT Acquisition] Failed to fetch 1m bars for {symbol} with feed {feed_val}: {e}")

    b5_bars_raw = []
    b5_success = False
    b5_error = None

    try:
        page_token = None
        while True:
            req = StockBarsRequest(
                symbol_or_symbols=symbol,
                timeframe=TimeFrame(5, TimeFrameUnit.Minute),
                start=start,
                end=end,
                feed=feed_enum,
                page_token=page_token,
            )
            resp = stock_client.get_stock_bars(req)
            resp_data = getattr(resp, "data", {}) or {}
            bars = []
            for sym_key, b_list in resp_data.items():
                if str(sym_key) == symbol or (isinstance(sym_key, (list, tuple)) and symbol in sym_key):
                    bars.extend(b_list)
            b5_bars_raw.extend(bars)

            page_token = getattr(resp, "next_page_token", None)
            if not page_token:
                break
        b5_success = True
    except Exception as e:
        b5_error = str(e)
        b5_bars_raw = []  # Clear any partial bars on pagination/stream failure
        logger.error(f"[ICT Acquisition] Failed to fetch 5m bars for {symbol} with feed {feed_val}: {e}")

    # Convert raw bars to Candle dataclasses, rejecting naive timestamps
    b1_candles = []
    for b in b1_bars_raw:
        ts = b.timestamp
        if ts.tzinfo is None:
            raise ValueError(f"naive timestamp encountered in Alpaca bar for {symbol}: {ts}")
        ts = ts.astimezone(timezone.utc)
        b1_candles.append(
            Candle(
                symbol=symbol,
                timestamp=ts,
                open=float(b.open),
                high=float(b.high),
                low=float(b.low),
                close=float(b.close),
                volume=float(b.volume),
            )
        )

    b5_candles = []
    for b in b5_bars_raw:
        ts = b.timestamp
        if ts.tzinfo is None:
            raise ValueError(f"naive timestamp encountered in Alpaca bar for {symbol}: {ts}")
        ts = ts.astimezone(timezone.utc)
        b5_candles.append(
            Candle(
                symbol=symbol,
                timestamp=ts,
                open=float(b.open),
                high=float(b.high),
                low=float(b.low),
                close=float(b.close),
                volume=float(b.volume),
            )
        )

    # Validate and sort candles strictly (raises ValueError on defects like duplicates or out of order)
    validated_b1 = _validate_and_sort_candles(b1_candles, symbol) if b1_success else ()
    validated_b5 = _validate_and_sort_candles(b5_candles, symbol) if b5_success else ()

    error_parts = []
    if b1_error:
        error_parts.append(f"1m acquisition error: {b1_error}")
    if b5_error:
        error_parts.append(f"5m acquisition error: {b5_error}")
    error_message = "; ".join(error_parts) if error_parts else None

    effective_b1_success = b1_success and (b1_error is None)
    effective_b5_success = b5_success and (b5_error is None)

    return _create_verified_acquisition_result(
        symbol=symbol,
        b1_candles=validated_b1,
        b5_candles=validated_b5,
        feed=feed_val,
        b1_success=effective_b1_success,
        b5_success=effective_b5_success,
        error_message=error_message,
        **_fetch_higher_timeframe_kwargs(
            stock_client=stock_client,
            symbol=symbol,
            start=start,
            end=end,
            feed_enum=feed_enum,
            requested=include_higher_timeframes,
        ),
    )


def _fetch_higher_timeframe_kwargs(
    *,
    stock_client: StockHistoricalDataClient,
    symbol: str,
    start: datetime,
    end: datetime,
    feed_enum: DataFeed,
    requested: bool,
) -> dict[str, Any]:
    """Fetch native 1H, 4H and Daily bars from the same explicit feed.

    Each stream is paginated independently. A failure in any required higher
    timeframe invalidates the complete HTF set; partial context is never
    presented as a complete hierarchy.
    """
    if not requested:
        return {
            "higher_timeframes_requested": False,
            "higher_timeframes_success": False,
        }

    requests = (
        ("one_hour_candles", TimeFrame(1, TimeFrameUnit.Hour)),
        ("four_hour_candles", TimeFrame(4, TimeFrameUnit.Hour)),
        ("daily_candles", TimeFrame(1, TimeFrameUnit.Day)),
    )
    collected: dict[str, tuple[Candle, ...]] = {}

    for field_name, timeframe in requests:
        raw_bars: list[Any] = []
        page_token = None
        try:
            while True:
                request = StockBarsRequest(
                    symbol_or_symbols=symbol,
                    timeframe=timeframe,
                    start=start,
                    end=end,
                    feed=feed_enum,
                    page_token=page_token,
                )
                response = stock_client.get_stock_bars(request)
                response_data = getattr(response, "data", {}) or {}
                for response_symbol, response_bars in response_data.items():
                    matches = (
                        response_symbol == symbol
                        or isinstance(response_symbol, (list, tuple))
                        and symbol in response_symbol
                    )
                    if matches:
                        raw_bars.extend(response_bars or [])
                page_token = getattr(response, "next_page_token", None)
                if not page_token:
                    break

            candles: list[Candle] = []
            for bar in raw_bars:
                timestamp = bar.timestamp
                if timestamp.tzinfo is None or timestamp.utcoffset() is None:
                    raise ValueError(
                        f"naive timestamp in {field_name} response for {symbol}: {timestamp}"
                    )
                candles.append(
                    Candle(
                        symbol=symbol,
                        timestamp=timestamp.astimezone(timezone.utc),
                        open=float(bar.open),
                        high=float(bar.high),
                        low=float(bar.low),
                        close=float(bar.close),
                        volume=float(bar.volume),
                    )
                )
            validated = _validate_and_sort_candles(candles, symbol)
            if not validated:
                raise ValueError(f"empty {field_name} stream for {symbol}")
            collected[field_name] = validated
        except Exception as exc:
            logger.error(
                f"[ICT Acquisition] Higher-timeframe SIP request failed for "
                f"{symbol}: {field_name} ({timeframe}): {exc}"
            )
            return {
                "daily_candles": (),
                "four_hour_candles": (),
                "one_hour_candles": (),
                "higher_timeframes_requested": True,
                "higher_timeframes_success": False,
            }

    return {
        "daily_candles": collected["daily_candles"],
        "four_hour_candles": collected["four_hour_candles"],
        "one_hour_candles": collected["one_hour_candles"],
        "higher_timeframes_requested": True,
        "higher_timeframes_success": True,
    }


def refresh_ict_market_data(fetch, client, symbol, start, end, feed, previous):
    """Reuse same-hour history, refreshing the overlapping intraday window.

    Cached results never stand in for a failed or stale update. The native
    hourly streams are reacquired at the next hour and on every cold start.
    """
    if previous:
        timestamp, snapshot = previous
        if (timestamp.replace(minute=0, second=0, microsecond=0)
                == end.replace(minute=0, second=0, microsecond=0)
                and timestamp <= end and snapshot.feed == feed and snapshot.symbol == symbol
                and snapshot.b1_success and snapshot.b5_success and snapshot.higher_timeframes_success):
            overlap = timestamp.replace(second=0, microsecond=0) - timedelta(minutes=15)
            delta = fetch(client, symbol, overlap, end, feed=feed, include_higher_timeframes=False)
            if (delta._token is not _TRUSTED_ACQUISITION_TOKEN
                    or not delta.b1_success or not delta.b5_success or not delta.b1_candles or not delta.b5_candles
                    or delta.feed != feed or delta.symbol != symbol):
                raise ValueError("Incomplete or mismatched intraday refresh")

            def merge(old, new):
                # Missing bars in the replacement window must stay missing.
                return tuple(c for c in old if start <= c.timestamp < overlap) + new

            return replace(snapshot, b1_candles=merge(snapshot.b1_candles, delta.b1_candles),
                           b5_candles=merge(snapshot.b5_candles, delta.b5_candles))
    return fetch(client, symbol, start, end, feed=feed, include_higher_timeframes=True)
