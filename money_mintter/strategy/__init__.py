"""Deterministic multi-timeframe strategy components used by Money Mintter."""

from money_mintter.strategy.candles import Candle
from money_mintter.strategy.timeframes import (
    MultiTimeframeSeries,
    MultiTimeframeSnapshot,
    Timeframe,
)

__all__ = [
    "Candle",
    "LiquiditySweepReversalStrategy",
    "LiquidityZone",
    "MultiTimeframeSeries",
    "MultiTimeframeSnapshot",
    "SetupAnalysis",
    "StrategyConfig",
    "Timeframe",
]


def __getattr__(name):
    """Load the older strategy only for its explicit package consumers."""
    if name in {"LiquiditySweepReversalStrategy", "LiquidityZone", "SetupAnalysis", "StrategyConfig"}:
        from money_mintter.strategy import liquidity_reversal
        return getattr(liquidity_reversal, name)
    raise AttributeError(name)
