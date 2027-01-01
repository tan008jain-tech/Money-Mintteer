"""Pure decision records. A prediction has no authority to send orders."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from zoneinfo import ZoneInfo

from money_mintter.domain import Side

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


@dataclass(frozen=True, slots=True)
class ProtectedPosition:
    setup_id: str
    entry_id: str
    filled: int
    average: float
    groups: tuple[str, ...]
    exited: int = 0
