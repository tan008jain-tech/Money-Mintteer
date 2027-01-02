"""Pure decision records. A prediction has no authority to send orders."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from zoneinfo import ZoneInfo

from money_mintter.domain import Side
from money_mintter.strategy.candles import Candle

NY = ZoneInfo("America/New_York")
VERSION = "morning.v1"


class Pattern(Enum):
    PULLBACK = "pullback"
    REVERSAL = "reversal"


@dataclass(frozen=True, slots=True)
class Signal:
    symbol: str
    at: datetime
    pattern: Pattern
    side: Side
    priority: float

    def __post_init__(self):
        if self.at.utcoffset() is None or not self.symbol or self.symbol.strip().upper() != self.symbol:
            raise ValueError("Expected aware decision and canonical symbol")

    @property
    def key(self) -> str:
        local = self.at.astimezone(NY)
        return f"{VERSION}/{local.isoformat()}/{self.symbol}/{self.pattern.value}/{self.side.value}"

    @property
    def horizon(self) -> int:
        return 60 if self.pattern is Pattern.PULLBACK else 30

    @property
    def expires(self) -> datetime:
        return self.at + timedelta(minutes=15)

    @property
    def sign(self) -> int:
        return 1 if self.side is Side.BUY else -1


@dataclass(frozen=True, slots=True)
class Decision:
    setup_id: str
    at: datetime
    stage: str
    reason: str


@dataclass(frozen=True, slots=True)
class TradePlan:
    signal: Signal
    confirmed: datetime
    entry: float
    stop: float
    target: float
    target_source: str
    invalidation_source: str
    extension: float | None = None
    # Freeze only the completed bars available at confirmation. A later quote
    # may change clearance, never the observation window or the setup key.
    confirmation_bars: tuple[Candle, ...] = field(default=(), repr=False, compare=False)
    prior_levels: tuple[float, float] | None = field(default=None, repr=False, compare=False)

    @property
    def symbol(self):
        return self.signal.symbol

    @property
    def side(self):
        return self.signal.side

    @property
    def entry_price(self):
        return self.entry

    @property
    def stop_price(self):
        return self.stop

    @property
    def target_price(self):
        return self.target

    @property
    def timestamp(self):
        return self.confirmed

    @property
    def timestamp_ns(self):
        return int(self.confirmed.timestamp()) * 1_000_000_000

    @property
    def checked_through(self):
        return self.confirmed


@dataclass(frozen=True, slots=True)
class ProtectedPosition:
    setup_id: str
    entry_id: str
    filled: int
    average: float
    groups: tuple[str, ...]
    exited: int = 0


def on_grid(at: datetime, close: datetime | None = None) -> bool:
    if at.utcoffset() is None:
        raise ValueError("Decision must be timezone aware")
    local = at.astimezone(NY)
    return (local.weekday() < 5 and 10 <= local.hour < 12 and local.minute % 15 == 0
            and local.second == local.microsecond == 0
            and (close is None or at + timedelta(minutes=60) < close))


def ranked_signals(rows, seen: set, *, excluded=(), close=None, reference=False):
    """Evaluate a complete grid snapshot once. Persist/reconstruct seen before a late start."""
    from math import isclose, isfinite
    ranked = []
    keys = set()
    for row in rows:
        if not on_grid(row.at, close):
            continue
        event = (row.at.astimezone(NY).date(), row.symbol)
        key = event, row.at
        if key in keys:
            raise ValueError("Duplicate observation")
        keys.add(key)
        d = row.direction
        absolute = abs(row.move15)
        extreme = absolute > 200 and not isclose(absolute, 200, rel_tol=0, abs_tol=1e-9)
        first = extreme and event not in seen
        if extreme:
            seen.add(event)
        if (not d or row.symbol in excluded or (reference and not row.affordable_band)
                or row.spy is None or not isfinite(row.spy)):
            continue
        if first and d*row.spy < 0:
            ranked.append(Signal(row.symbol, row.at, Pattern.REVERSAL,
                                 Side.SELL if d > 0 else Side.BUY, row.span))
        elif (d*row.spy > 0 and d*row.move5 < 0 and d*row.vwap_distance > 0
              and row.proxy is not None and d*row.proxy > 0
              and (row.breadth >= .65 if d > 0 else row.breadth <= .35)):
            ranked.append(Signal(row.symbol, row.at, Pattern.PULLBACK,
                                 Side.BUY if d > 0 else Side.SELL, absolute))
    return sorted(ranked, key=lambda x: (x.pattern is Pattern.PULLBACK, -x.priority, x.symbol))


def reference_slots(ranked, busy, capacity=5):
    """Study occupancy only. Broker inventory must never expire by this timer."""
    for signal in ranked:
        for s in list(busy):
            if busy[s] <= signal.at:
                del busy[s]
        if signal.symbol not in busy and len(busy) < capacity:
            busy[signal.symbol] = signal.at + timedelta(minutes=signal.horizon)
            yield signal
