from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass
from datetime import datetime, time as dt_time, timedelta, timezone
from math import isfinite, sqrt
from typing import Sequence
from zoneinfo import ZoneInfo

from money_mintter.strategy.candles import Candle
from money_mintter.core.movement import (
    compute_q3,
    compute_wilder_atr_14,
    is_same_session,
)
from money_mintter.core.sectors import SECTOR_ETF_BY_SYMBOL


_NEW_YORK = ZoneInfo("America/New_York")
_REGULAR_OPEN = dt_time(9, 30)
_REGULAR_CLOSE = dt_time(16, 0)
_RELATIVE_STRENGTH_LOOKBACK_MAX_MINUTES = 15


@dataclass(frozen=True, slots=True)
class Layer4CandidateScore:
    symbol: str
    score: float
    q1: float | None
    q3: float | None
    s_move: float
    s_act: float | None
    s_rs_spy: float
    s_rs_sector: float
    s_location: float
    sector_etf: str | None
    has_activity_baseline: bool
    has_spy_benchmark: bool
    has_sector_benchmark: bool
    has_location_baseline: bool


def _utc_timestamp(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def compute_median_volume_baseline(
    bars: Sequence[Candle],
    t: int,
    window_size: int = 20,
) -> float | None:
    """Median of the preceding completed same-session bars, excluding index t."""
    if t < window_size or not bars or t >= len(bars):
        return None

    start_idx = t - window_size
    for i in range(start_idx + 1, t):
        if not is_same_session(bars[i - 1], bars[i]):
            return None
    if not is_same_session(bars[t - 1], bars[t]):
        return None

    volumes: list[float] = []
    for i in range(start_idx, t):
        try:
            volume = float(bars[i].volume)
        except (AttributeError, TypeError, ValueError):
            return None
        if not isfinite(volume) or volume < 0:
            return None
        volumes.append(volume)

    if not volumes:
        return None

    sorted_volumes = sorted(volumes)
    middle = len(sorted_volumes) // 2
    if len(sorted_volumes) % 2:
        baseline = sorted_volumes[middle]
    else:
        baseline = (sorted_volumes[middle - 1] + sorted_volumes[middle]) / 2.0

    if not isfinite(baseline) or baseline <= 0:
        return None
    return baseline


def _relative_strength_score(
    stock_bars: Sequence[Candle],
    benchmark_bars: Sequence[Candle],
    *, atr: float | None = None,
) -> float | None:
    """Score same-window stock outperformance, volatility-normalised to [0, 1].

    The window is up to 15 completed one-minute bars. During the opening
    minutes it grows from the 09:30 ET open, so the comparison never reaches
    into pre-market or the previous session. Every minute in the comparison
    window must exist for both instruments.
    """
    if len(stock_bars) < 15 or len(benchmark_bars) < 15:
        return None

    # The selector supplies sorted, deduplicated one-minute candles.
    window = _RELATIVE_STRENGTH_LOOKBACK_MAX_MINUTES + 1
    stock_by_time = {_utc_timestamp(bar.timestamp): bar for bar in stock_bars[-window:]}
    benchmark_by_time = {_utc_timestamp(bar.timestamp): bar for bar in benchmark_bars}
    if not stock_by_time:
        return None

    end_time = max(stock_by_time)
    if end_time not in benchmark_by_time:
        return None

    end_ny = end_time.astimezone(_NEW_YORK)
    session_open = datetime.combine(end_ny.date(), _REGULAR_OPEN, tzinfo=_NEW_YORK)
    elapsed_minutes = int((end_ny - session_open).total_seconds() // 60)
    lookback_minutes = min(_RELATIVE_STRENGTH_LOOKBACK_MAX_MINUTES, elapsed_minutes)
    if lookback_minutes <= 0 or end_ny.time() >= _REGULAR_CLOSE:
        return None

    # During the opening minutes, grow the comparison window from 09:30 ET.
    # This prevents pre-market returns from entering a regular-session score.
    start_time = end_time - timedelta(minutes=lookback_minutes)
    start_ny = start_time.astimezone(_NEW_YORK)
    if start_ny.date() != end_ny.date() or start_ny < session_open:
        return None

    expected_times = (
        start_time + timedelta(minutes=offset)
        for offset in range(lookback_minutes + 1)
    )
    for timestamp in expected_times:
        if timestamp not in stock_by_time or timestamp not in benchmark_by_time:
            return None

    stock_start = float(stock_by_time[start_time].close)
    stock_end = float(stock_by_time[end_time].close)
    benchmark_start = float(benchmark_by_time[start_time].close)
    benchmark_end = float(benchmark_by_time[end_time].close)
    prices = (stock_start, stock_end, benchmark_start, benchmark_end)
    if any(not isfinite(price) or price <= 0 for price in prices):
        return None

    stock_return = stock_end / stock_start - 1.0
    benchmark_return = benchmark_end / benchmark_start - 1.0
    if atr is None:
        atr = compute_wilder_atr_14(stock_bars, len(stock_bars) - 1)
    if atr is None or not isfinite(atr) or atr <= 0:
        return None

    volatility_scale = (atr / stock_start) * sqrt(lookback_minutes)
    if not isfinite(volatility_scale) or volatility_scale <= 0:
        return None

    relative_move = stock_return - benchmark_return
    z_score = relative_move / volatility_scale
    if not isfinite(z_score):
        return None

    # Smooth bounded transform: 0.5 is market/sector neutral, positive
    # outperformance moves toward 1, and underperformance moves toward 0.
    return 0.5 + 0.5 * (z_score / (1.0 + abs(z_score)))


def session_vwap(bars: Sequence[Candle]) -> float | None:
    """Reward prices near the current regular-session VWAP, not already stretched."""
    if len(bars) < 15:
        return None

    latest = bars[-1]
    latest_time = _utc_timestamp(latest.timestamp)
    session_date = latest_time.astimezone(_NEW_YORK).date()
    weighted_price = 0.0
    total_volume = 0.0

    session_open = datetime.combine(session_date, _REGULAR_OPEN, tzinfo=_NEW_YORK)
    first = bisect_left(bars, session_open, key=lambda bar: _utc_timestamp(bar.timestamp))
    for bar in bars[first:]:
        local_time = _utc_timestamp(bar.timestamp).astimezone(_NEW_YORK)
        if (
            local_time.date() != session_date
            or local_time.time() < _REGULAR_OPEN
            or local_time.time() >= _REGULAR_CLOSE
        ):
            continue
        try:
            volume = float(bar.volume)
            typical_price = (float(bar.high) + float(bar.low) + float(bar.close)) / 3.0
        except (AttributeError, TypeError, ValueError):
            continue
        if not isfinite(volume) or volume <= 0 or not isfinite(typical_price):
            continue
        weighted_price += typical_price * volume
        total_volume += volume

    return weighted_price / total_volume if total_volume > 0 else None


def _session_vwap_location_score(bars: Sequence[Candle], *, atr: float | None = None) -> float | None:
    vwap = session_vwap(bars)
    if vwap is None:
        return None
    latest = bars[-1]
    if atr is None:
        atr = compute_wilder_atr_14(bars, len(bars) - 1)
    if atr is None or not isfinite(atr) or atr <= 0:
        return None

    distance_in_atr = abs(float(latest.close) - vwap) / atr
    if not isfinite(distance_in_atr):
        return None
    return 1.0 / (1.0 + distance_in_atr)


def select_layer4_candidates(
    daily_pool: list[str],
    bars_dict: dict[str, Sequence[Candle]],
    max_candidates: int = 8,
    *,
    spy_bars: Sequence[Candle] | None = None,
    sector_bars_dict: dict[str, Sequence[Candle]] | None = None,
    include_reserves: bool = False,
) -> list[Layer4CandidateScore]:
    """Rank validated Layer 2 names using activity, relative strength and location.

    Weights are provisional research weights, not profitability claims:
    activity 30%, SPY relative strength 15%, sector relative strength 10%,
    session-VWAP location 30%, and ATR-normalised movement 15%.

    A missing activity baseline earns no activity bonus. Missing sector mapping
    or sector bars receives a neutral 0.5 sector score and is marked explicitly.
    When SPY bars are supplied, a candidate without a complete, aligned SPY
    comparison window is rejected. Production always supplies SPY bars; omitting
    them is supported only for isolated selector tests/research compatibility.
    """
    if max_candidates <= 0 or not daily_pool or not bars_dict:
        return []

    unique_pool = list(dict.fromkeys(daily_pool))
    sector_bars_dict = sector_bars_dict or {}
    eligible_records: list[Layer4CandidateScore] = []

    for symbol in unique_pool:
        raw_bars = bars_dict.get(symbol)
        if not raw_bars:
            continue
        try:
            bars = sorted(raw_bars, key=lambda bar: _utc_timestamp(bar.timestamp))
        except (AttributeError, TypeError, ValueError):
            continue
        if not bars:
            continue

        t = len(bars) - 1
        # Q1, relative strength and VWAP share the same pre-bar ATR.
        # Q3 needs its own earlier baseline to exclude the three-bar window.
        atr = compute_wilder_atr_14(bars, t)
        q1 = (bars[t].high - bars[t].low) / atr if atr is not None and atr > 0 else None
        q3 = compute_q3(bars, t)
        # Keep a valid movement measurement, but remove the old hard admission
        # cutoffs that excluded candidates solely for not being extended enough.
        if q1 is None and q3 is None:
            continue

        movement_scores = []
        if q1 is not None and isfinite(q1):
            movement_scores.append(min(1.0, max(0.0, q1 / 3.0)))
        if q3 is not None and isfinite(q3):
            movement_scores.append(min(1.0, max(0.0, q3 / 5.0)))
        if not movement_scores:
            continue
        s_move = max(movement_scores)

        baseline_volume = compute_median_volume_baseline(bars, t, window_size=20)
        has_activity = False
        s_act = None
        if baseline_volume is not None:
            try:
                current_volume = float(bars[t].volume)
            except (AttributeError, TypeError, ValueError):
                current_volume = float("nan")
            if isfinite(current_volume) and current_volume >= 0:
                candidate_activity = min(1.0, (current_volume / baseline_volume) / 4.0)
                if isfinite(candidate_activity):
                    s_act = candidate_activity
                    has_activity = True

        s_location_value = _session_vwap_location_score(bars, atr=atr)
        has_location = s_location_value is not None
        s_location = s_location_value if s_location_value is not None else 0.5

        if spy_bars is None:
            # Compatibility for unit tests and offline callers that do not
            # model benchmark acquisition. Production passes an explicit list.
            s_rs_spy = 0.5
            has_spy = False
        else:
            s_rs_spy_value = _relative_strength_score(bars, spy_bars, atr=atr)
            if s_rs_spy_value is None:
                continue
            s_rs_spy = s_rs_spy_value
            has_spy = True

        sector_etf = SECTOR_ETF_BY_SYMBOL.get(symbol.upper())
        s_rs_sector = 0.5
        has_sector = False
        if sector_etf:
            sector_bars = sector_bars_dict.get(sector_etf)
            if sector_bars:
                sector_score = _relative_strength_score(bars, sector_bars, atr=atr)
                if sector_score is not None:
                    s_rs_sector = sector_score
                    has_sector = True

        activity_component = s_act if s_act is not None else 0.0
        score = (
            0.30 * activity_component
            # Either tail is interesting before ICT establishes trade direction.
            # Keep signed components for diagnostics and directional analysis.
            + 0.15 * max(s_rs_spy, 1.0 - s_rs_spy)
            + 0.10 * max(s_rs_sector, 1.0 - s_rs_sector)
            + 0.30 * s_location
            + 0.15 * s_move
        )

        eligible_records.append(
            Layer4CandidateScore(
                symbol=symbol,
                score=score,
                q1=q1,
                q3=q3,
                s_move=s_move,
                s_act=s_act,
                s_rs_spy=s_rs_spy,
                s_rs_sector=s_rs_sector,
                s_location=s_location,
                sector_etf=sector_etf,
                has_activity_baseline=has_activity,
                has_spy_benchmark=has_spy,
                has_sector_benchmark=has_sector,
                has_location_baseline=has_location,
            )
        )

    eligible_records.sort(key=lambda item: (-item.score, item.symbol))
    # Production reranks the complete pool before capping its working list.
    if include_reserves:
        return eligible_records
    return eligible_records[: min(max_candidates, 8)]
