"""Equity-normalised ICT distance thresholds derived from completed candles.

The ratios below are deliberately conservative starting points, not calibrated
trading parameters. Every price distance scales with the instrument's recent
1m/5m ATR. Historical walk-forward validation must assess them before any
profitability claim or live use.
"""
from __future__ import annotations

from dataclasses import dataclass
from math import isfinite, sqrt
from typing import Mapping, Sequence


MIN_EQUITY_TICK = 0.01
FVG_MIN_ATR_FRACTION = 0.10
FVG_MAX_WIDTH_ATR_FRACTION = 0.75
STRUCTURAL_STOP_ATR_FRACTION = 0.10
MIN_STRUCTURAL_RISK_ATR_FRACTION = 0.20
INVERSION_CLEAR_ATR_FRACTION = 0.10
LEVEL_DEDUP_ATR_FRACTION = 0.10
ENTRY_OFFSET_ATR_FRACTION = 0.05


def _atr14(bars: Sequence[Mapping[str, float]]) -> float | None:
    """Return the mean of the latest 14 completed true ranges."""
    if len(bars) < 15:
        return None

    # Flat prints contribute zero. Only a flat *window* is unscalable.
    true_ranges: list[float] = []
    for previous, current in zip(bars[-15:-1], bars[-14:]):
        try:
            high = float(current["high"])
            low = float(current["low"])
            previous_close = float(previous["close"])
        except (KeyError, TypeError, ValueError):
            return None
        values = (high, low, previous_close)
        if any(not isfinite(value) for value in values) or high < low or min(low, previous_close) <= 0:
            return None
        true_range = max(
            high - low,
            abs(high - previous_close),
            abs(low - previous_close),
        )
        if not isfinite(true_range):
            return None
        true_ranges.append(true_range)

    if len(true_ranges) != 14:
        return None
    atr = sum(true_ranges) / len(true_ranges)
    return atr if isfinite(atr) and atr > 0 else None


@dataclass(frozen=True, slots=True)
class ICTEquityThresholdProfile:
    """Instrument-aware price distances for the production ICT bridge."""

    atr_1m: float
    atr_5m: float
    minimum_tick: float = MIN_EQUITY_TICK

    @property
    def minimum_fvg_gap_1m(self) -> float:
        return max(self.minimum_tick, self.atr_1m * FVG_MIN_ATR_FRACTION)

    @property
    def minimum_fvg_gap_5m(self) -> float:
        return max(self.minimum_tick, self.atr_5m * FVG_MIN_ATR_FRACTION)

    @property
    def maximum_fvg_width(self) -> float:
        return max(
            self.minimum_fvg_gap_5m,
            self.atr_5m * FVG_MAX_WIDTH_ATR_FRACTION,
        )

    @property
    def structural_stop_buffer(self) -> float:
        return max(self.minimum_tick, self.atr_5m * STRUCTURAL_STOP_ATR_FRACTION)

    @property
    def minimum_structural_risk(self) -> float:
        return max(
            self.minimum_tick,
            self.atr_5m * MIN_STRUCTURAL_RISK_ATR_FRACTION,
        )

    @property
    def inversion_clearance(self) -> float:
        return max(self.minimum_tick, self.atr_1m * INVERSION_CLEAR_ATR_FRACTION)

    @property
    def level_dedup_distance(self) -> float:
        return max(self.minimum_tick, self.atr_5m * LEVEL_DEDUP_ATR_FRACTION)

    @property
    def minimum_htf_fvg_gap(self) -> float:
        return max(
            self.minimum_tick,
            self.atr_5m * sqrt(3.0) * FVG_MIN_ATR_FRACTION,
        )

    @property
    def entry_offset(self) -> float:
        return max(self.minimum_tick, self.atr_1m * ENTRY_OFFSET_ATR_FRACTION)

    @property
    def maximum_zone_proximity(self) -> float:
        return max(self.minimum_tick, self.atr_5m * 1.5)

    def minimum_fvg_gap_for_minutes(self, minutes: int) -> float:
        if minutes <= 0:
            raise ValueError("minutes must be positive")
        return max(
            self.minimum_tick,
            self.atr_1m * FVG_MIN_ATR_FRACTION * sqrt(float(minutes)),
        )

    def as_dict(self) -> dict[str, float]:
        return {
            "atr_1m": self.atr_1m,
            "atr_5m": self.atr_5m,
            "minimum_tick": self.minimum_tick,
            "minimum_fvg_gap_1m": self.minimum_fvg_gap_1m,
            "minimum_fvg_gap_5m": self.minimum_fvg_gap_5m,
            "maximum_fvg_width": self.maximum_fvg_width,
            "structural_stop_buffer": self.structural_stop_buffer,
            "minimum_structural_risk": self.minimum_structural_risk,
            "inversion_clearance": self.inversion_clearance,
            "level_dedup_distance": self.level_dedup_distance,
            "minimum_htf_fvg_gap": self.minimum_htf_fvg_gap,
            "entry_offset": self.entry_offset,
            "maximum_zone_proximity": self.maximum_zone_proximity,
        }


def derive_equity_ict_thresholds(
    one_minute_bars: Sequence[Mapping[str, float]],
    five_minute_bars: Sequence[Mapping[str, float]],
) -> ICTEquityThresholdProfile | None:
    """Derive a profile from completed SIP candles; return None if history is thin."""
    atr_1m = _atr14(one_minute_bars)
    atr_5m = _atr14(five_minute_bars)
    if atr_1m is None or atr_5m is None:
        return None
    return ICTEquityThresholdProfile(atr_1m=atr_1m, atr_5m=atr_5m)
