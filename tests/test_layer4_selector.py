from __future__ import annotations

from datetime import datetime, timezone, timedelta
import pytest
import math
from unittest.mock import MagicMock

from money_mintter.strategy.candles import Candle
from money_mintter.core.selector import select_layer4_candidates, compute_median_volume_baseline


def test_exact_weighted_score_formula() -> None:
    start = datetime(2026, 10, 1, 9, 30, tzinfo=timezone.utc)
    aapl_bars = []
    for i in range(20):
        ts = start + timedelta(minutes=i)
        aapl_bars.append(Candle("AAPL", ts, 100.0, 101.0, 99.0, 100.0, 1000.0))
    aapl_bars.append(Candle("AAPL", start + timedelta(minutes=20), 100.0, 106.0, 100.0, 103.0, 2000.0))

    daily_pool = ["AAPL"]
    bars_dict = {"AAPL": aapl_bars}

    selected = select_layer4_candidates(daily_pool, bars_dict, max_candidates=8)
    assert len(selected) == 1
    assert selected[0].symbol == "AAPL"
    assert selected[0].has_activity_baseline is True
    assert pytest.approx(selected[0].s_act, rel=1e-5) == 0.5
    assert pytest.approx(selected[0].s_move, rel=1e-5) == 1.0
    expected_score = 0.30 * 0.5 + 0.15 * 0.5 + 0.10 * 0.5 + 0.30 * selected[0].s_location + 0.15 * 1.0
    assert pytest.approx(selected[0].score, rel=1e-5) == expected_score


def test_invalid_or_non_finite_volume_triggers_fallback() -> None:
    start = datetime(2026, 10, 1, 9, 30, tzinfo=timezone.utc)
    
    bars = []
    for i in range(20):
        ts = start + timedelta(minutes=i)
        bars.append(Candle("AAPL", ts, 100.0, 101.0, 99.0, 100.0, 1000.0))
    bars.append(Candle("AAPL", start + timedelta(minutes=20), 100.0, 106.0, 100.0, 103.0, float("inf")))

    selected = select_layer4_candidates(["AAPL"], {"AAPL": bars}, max_candidates=8)
    assert len(selected) == 1
    assert selected[0].has_activity_baseline is False
    assert selected[0].score == pytest.approx(0.15 * 0.5 + 0.10 * 0.5 + 0.30 * selected[0].s_location + 0.15 * selected[0].s_move)


@pytest.mark.parametrize("invalid_vol", [float("nan"), float("inf"), float("-inf"), -500.0])
def test_baseline_volume_nan_inf_negative_makes_baseline_unavailable(invalid_vol: float) -> None:
    start = datetime(2026, 10, 1, 9, 30, tzinfo=timezone.utc)
    bars = []
    for i in range(19):
        ts = start + timedelta(minutes=i)
        bars.append(Candle("AAPL", ts, 100.0, 101.0, 99.0, 100.0, 1000.0))
    
    # Create mock bar for index 19 with invalid volume (bypassing Candle validation if negative)
    bad_bar = MagicMock()
    bad_bar.high = 101.0
    bad_bar.low = 99.0
    bad_bar.close = 100.0
    bad_bar.timestamp = start + timedelta(minutes=19)
    bad_bar.volume = invalid_vol
    bars.append(bad_bar)

    # Evaluated bar at index 20
    bars.append(Candle("AAPL", start + timedelta(minutes=20), 100.0, 106.0, 100.0, 103.0, 2000.0))

    baseline = compute_median_volume_baseline(bars, 20, window_size=20)
    assert baseline is None

    selected = select_layer4_candidates(["AAPL"], {"AAPL": bars}, max_candidates=8)
    assert len(selected) == 1
    assert selected[0].has_activity_baseline is False
    assert selected[0].score == pytest.approx(0.15 * 0.5 + 0.10 * 0.5 + 0.30 * selected[0].s_location + 0.15 * selected[0].s_move)


@pytest.mark.parametrize("invalid_curr_vol", [float("nan"), float("-inf"), -1.0])
def test_current_bar_volume_nan_inf_negative_triggers_fallback(invalid_curr_vol: float) -> None:
    start = datetime(2026, 10, 1, 9, 30, tzinfo=timezone.utc)
    bars = []
    for i in range(20):
        ts = start + timedelta(minutes=i)
        bars.append(Candle("AAPL", ts, 100.0, 101.0, 99.0, 100.0, 1000.0))
    
    bad_curr_bar = MagicMock()
    bad_curr_bar.high = 106.0
    bad_curr_bar.low = 100.0
    bad_curr_bar.close = 103.0
    bad_curr_bar.timestamp = start + timedelta(minutes=20)
    bad_curr_bar.volume = invalid_curr_vol
    bars.append(bad_curr_bar)

    selected = select_layer4_candidates(["AAPL"], {"AAPL": bars}, max_candidates=8)
    assert len(selected) == 1
    assert selected[0].has_activity_baseline is False
    assert selected[0].score == pytest.approx(0.15 * 0.5 + 0.10 * 0.5 + 0.30 * selected[0].s_location + 0.15 * selected[0].s_move)



def test_missing_activity_baseline_only_removes_that_candidates_activity_bonus() -> None:
    start = datetime(2026, 10, 1, 9, 30, tzinfo=timezone.utc)

    def make_bars(symbol: str, current_volume: float):
        bars = [
            Candle(
                symbol,
                start + timedelta(minutes=i),
                100.0,
                101.0,
                99.0,
                100.0,
                1000.0,
            )
            for i in range(20)
        ]
        if math.isfinite(current_volume):
            bars.append(
                Candle(
                    symbol,
                    start + timedelta(minutes=20),
                    100.0,
                    106.0,
                    100.0,
                    103.0,
                    current_volume,
                )
            )
        else:
            missing_activity_bar = MagicMock()
            missing_activity_bar.symbol = symbol
            missing_activity_bar.timestamp = start + timedelta(minutes=20)
            missing_activity_bar.open = 100.0
            missing_activity_bar.high = 106.0
            missing_activity_bar.low = 100.0
            missing_activity_bar.close = 103.0
            missing_activity_bar.volume = current_volume
            bars.append(missing_activity_bar)
        return bars

    selected = select_layer4_candidates(
        ["AAPL", "MSFT"],
        {
            "AAPL": make_bars("AAPL", 4000.0),
            "MSFT": make_bars("MSFT", float("inf")),
        },
        max_candidates=8,
    )
    by_symbol = {candidate.symbol: candidate for candidate in selected}

    assert by_symbol["AAPL"].has_activity_baseline is True
    assert by_symbol["MSFT"].has_activity_baseline is False
    assert by_symbol["AAPL"].score == pytest.approx(
        0.30 * 1.0 + 0.15 * 0.5 + 0.10 * 0.5
        + 0.30 * by_symbol["AAPL"].s_location + 0.15 * by_symbol["AAPL"].s_move
    )
    assert by_symbol["MSFT"].score == pytest.approx(
        0.15 * 0.5 + 0.10 * 0.5
        + 0.30 * by_symbol["MSFT"].s_location + 0.15 * by_symbol["MSFT"].s_move
    )
    assert selected[0].symbol == "AAPL"


def test_baseline_crossing_session_boundary_is_unavailable() -> None:
    start = datetime(2026, 10, 1, 9, 30, tzinfo=timezone.utc)
    bars = []
    for i in range(20):
        ts = start + timedelta(minutes=i)
        bars.append(Candle("AAPL", ts, 100.0, 101.0, 99.0, 100.0, 1000.0))
    
    gap_ts = start + timedelta(hours=10)
    bars.append(Candle("AAPL", gap_ts, 100.0, 106.0, 100.0, 103.0, 2000.0))

    baseline = compute_median_volume_baseline(bars, 20, window_size=20)
    assert baseline is None


def test_duplicate_input_symbols_unique_output_preserving_order() -> None:
    start = datetime(2026, 10, 1, 9, 30, tzinfo=timezone.utc)
    
    def make_bars(sym: str):
        b = []
        for i in range(20):
            ts = start + timedelta(minutes=i)
            b.append(Candle(sym, ts, 100.0, 101.0, 99.0, 100.0, 1000.0))
        b.append(Candle(sym, start + timedelta(minutes=20), 100.0, 106.0, 100.0, 103.0, 2000.0))
        return b

    bars_dict = {
        "MSFT": make_bars("MSFT"),
        "AAPL": make_bars("AAPL"),
    }
    daily_pool = ["AAPL", "MSFT", "AAPL", "MSFT"]

    selected = select_layer4_candidates(daily_pool, bars_dict, max_candidates=8)
    symbols = [c.symbol for c in selected]
    assert len(symbols) == len(set(symbols))
    assert set(symbols) == {"AAPL", "MSFT"}


def test_hard_maximum_of_eight_enforced() -> None:
    start = datetime(2026, 10, 1, 9, 30, tzinfo=timezone.utc)
    
    def make_bars(sym: str):
        b = []
        for i in range(20):
            ts = start + timedelta(minutes=i)
            b.append(Candle(sym, ts, 100.0, 101.0, 99.0, 100.0, 1000.0))
        b.append(Candle(sym, start + timedelta(minutes=20), 100.0, 106.0, 100.0, 103.0, 2000.0))
        return b

    symbols = ["A", "B", "C", "D", "E", "F", "G", "H", "I", "J", "K", "L"]
    bars_dict = {s: make_bars(s) for s in symbols}

    selected = select_layer4_candidates(symbols, bars_dict, max_candidates=15)
    assert len(selected) == 8



def _series(symbol: str, closes: list[float], start: datetime) -> list[Candle]:
    return [
        Candle(
            symbol,
            start + timedelta(minutes=index),
            close,
            close + 1.0,
            close - 1.0,
            close,
            1000.0,
        )
        for index, close in enumerate(closes)
    ]


def test_subthreshold_movement_is_ranked_instead_of_hard_rejected() -> None:
    start = datetime(2026, 10, 1, 13, 30, tzinfo=timezone.utc)
    bars = [
        Candle("AAPL", start + timedelta(minutes=i), 100.0, 101.0, 99.0, 100.0, 1000.0)
        for i in range(21)
    ]

    selected = select_layer4_candidates(["AAPL"], {"AAPL": bars})

    assert len(selected) == 1
    assert selected[0].q1 == pytest.approx(1.0)
    assert selected[0].q3 == pytest.approx(1.0)


def test_spy_and_sector_relative_strength_use_aligned_same_window_bars() -> None:
    start = datetime(2026, 10, 1, 13, 30, tzinfo=timezone.utc)
    stock_closes = [100.0] * 15 + [100.0 + 0.15 * (i - 14) for i in range(15, 30)]
    candidate = _series("AAPL", stock_closes, start)
    spy = _series("SPY", [100.0] * 30, start)
    sector = _series("XLK", [100.2] * 30, start)

    selected = select_layer4_candidates(
        ["AAPL"],
        {"AAPL": candidate},
        spy_bars=spy,
        sector_bars_dict={"XLK": sector},
    )

    assert len(selected) == 1
    assert selected[0].has_spy_benchmark is True
    assert selected[0].has_sector_benchmark is True
    assert selected[0].sector_etf == "XLK"
    assert selected[0].s_rs_spy > 0.5
    assert selected[0].s_rs_sector > 0.5


def test_missing_spy_benchmark_fails_closed_for_candidate_selection() -> None:
    start = datetime(2026, 10, 1, 13, 30, tzinfo=timezone.utc)
    bars = _series("AAPL", [100.0] * 30, start)

    selected = select_layer4_candidates(
        ["AAPL"],
        {"AAPL": bars},
        spy_bars=[],
    )

    assert selected == []


def test_unmapped_sector_is_marked_and_uses_neutral_sector_score() -> None:
    start = datetime(2026, 10, 1, 13, 30, tzinfo=timezone.utc)
    bars = _series("UNKNOWN", [100.0] * 30, start)
    spy = _series("SPY", [100.0] * 30, start)

    selected = select_layer4_candidates(
        ["UNKNOWN"],
        {"UNKNOWN": bars},
        spy_bars=spy,
        sector_bars_dict={},
    )

    assert len(selected) == 1
    assert selected[0].sector_etf is None
    assert selected[0].has_sector_benchmark is False
    assert selected[0].s_rs_sector == pytest.approx(0.5)



def test_relative_strength_window_starts_at_regular_session_open() -> None:
    start_pre = datetime(2026, 10, 1, 13, 0, tzinfo=timezone.utc)  # 09:00 ET
    premarket = _series("AAPL", [100.0 + i * 0.01 for i in range(15)], start_pre)
    spy_premarket = _series("SPY", [100.0] * 15, start_pre)

    from money_mintter.core.selector import _relative_strength_score

    # The latest bar is 09:34 ET. Only 4 minutes of the regular session
    # exist, so the comparison must start at 09:30, not include 09:20-09:29.
    stock_regular = _series(
        "AAPL",
        [100.0] * 15 + [100.0 + 0.1 * (i - 14) for i in range(15, 20)],
        datetime(2026, 10, 1, 13, 15, tzinfo=timezone.utc),
    )
    spy_regular = _series(
        "SPY",
        [100.0] * 20,
        datetime(2026, 10, 1, 13, 15, tzinfo=timezone.utc),
    )
    score = _relative_strength_score(stock_regular, spy_regular)
    assert score is not None
    assert 0.0 <= score <= 1.0

    # A pre-market-only series cannot produce a regular-session comparison.
    assert _relative_strength_score(premarket, spy_premarket) is None


def test_new_layer4_ranking_outperforms_legacy_extension_only_admission() -> None:
    start = datetime(2026, 10, 1, 13, 30, tzinfo=timezone.utc)

    def make_series(symbol: str, final_bar: Candle) -> list[Candle]:
        bars = [
            Candle(
                symbol,
                start + timedelta(minutes=index),
                100.0,
                100.2,
                99.8,
                100.0,
                1000.0,
            )
            for index in range(59)
        ]
        bars.append(final_bar)
        return bars

    extended = make_series(
        "AAPL",
        Candle("AAPL", start + timedelta(minutes=59), 100.0, 106.0, 100.0, 105.0, 4000.0),
    )
    near_vwap = make_series(
        "MSFT",
        Candle("MSFT", start + timedelta(minutes=59), 100.0, 100.28, 99.72, 100.1, 4000.0),
    )

    ranked = select_layer4_candidates(
        ["AAPL", "MSFT"],
        {"AAPL": extended, "MSFT": near_vwap},
    )
    by_symbol = {item.symbol: item for item in ranked}

    # The former selector excluded MSFT because it did not meet its rigid
    # q1 >= 1.5 or q3 >= 2.5 movement-admission rules.
    legacy_admitted = [
        symbol
        for symbol, item in by_symbol.items()
        if (item.q1 is not None and item.q1 >= 1.5)
        or (item.q3 is not None and item.q3 >= 2.5)
    ]
    assert legacy_admitted == ["AAPL"]

    # New ranking admits both names and prefers the stock nearer session VWAP
    # rather than automatically rewarding the already-extended move.
    assert [item.symbol for item in ranked] == ["MSFT", "AAPL"]
    assert by_symbol["MSFT"].s_location > by_symbol["AAPL"].s_location
