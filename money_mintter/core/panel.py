"""SIP panel used for observation, independent of positions and order limits."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from math import isfinite
from statistics import correlation, fmean, StatisticsError
from time import monotonic

from alpaca.data.enums import Adjustment, DataFeed
from alpaca.data.requests import StockBarsRequest
from alpaca.data.timeframe import TimeFrame

from money_mintter.strategy.candles import Candle
from money_mintter.strategy.morning import NY

SECTORS = tuple("XLK XLC XLE XLF XLI XLB XLRE XLU XLV XLY XLP".split())
REFS = set(SECTORS) | set("SPY QQQ IWM DIA TLT GLD USO SMH SOXX EEM EWJ EWH FXI EWG EWU UUP".split())
MINUTE = timedelta(minutes=1)


@dataclass(frozen=True, slots=True)
class Panel:
    month: date
    members: tuple[str, ...]
    proxies: dict[str, str]
    previous: dict[str, tuple[float, float]]


@dataclass(frozen=True, slots=True)
class Observation:
    symbol: str
    at: datetime
    direction: int
    move15: float
    move5: float
    span: float
    vwap_distance: float
    spy: float | None
    proxy: float | None
    breadth: float
    affordable_band: bool


def month_bounds(day: date):
    this_month = day.replace(day=1)
    return (this_month - timedelta(days=1)).replace(day=1), this_month


def panel_for(day: date, names: dict[str, str], daily: dict[str, list[Candle]]) -> Panel:
    start, end = month_bounds(day)
    ranked, changes, previous = {}, {}, {}
    for symbol, history in daily.items():
        dates = {}
        for b in history:
            if b.timestamp.utcoffset() is None or b.symbol != symbol:
                raise ValueError("Unusable daily bar")
            d = b.timestamp.astimezone(NY).date()
            if start <= d < end and isfinite(b.volume) and b.volume > 0:
                if d in dates and dates[d] != b:
                    raise ValueError("Conflicting daily bars")
                dates[d] = b
        bars = sorted(dates.values(), key=lambda b: b.timestamp)
        if len(bars) < 10:
            continue
        changes[symbol] = {b.timestamp.astimezone(NY).date(): b.close / a.close - 1
                           for a, b in zip(bars, bars[1:])}
        if symbol in REFS or symbol not in names or bars[-1].close < 5:
            continue
        if not re.fullmatch(r"[A-Z]{1,5}(\.[A-Z])?", symbol):
            continue
        if re.search(r"\b(ETF|ETN|WARRANTS?|UNITS?|PREFERRED|FUND)\b", names[symbol], re.I):
            continue
        ranked[symbol] = fmean(b.close * b.volume for b in bars)
        previous[symbol] = bars[-1].high, bars[-1].low
    members = tuple(sorted(ranked, key=lambda s: (-ranked[s], s))[:500])
    proxies = {}
    for symbol in members:
        a = changes[symbol]
        options = []
        for etf in SECTORS:
            b = changes.get(etf, {})
            dates = sorted(a.keys() & b.keys())
            if len(dates) >= 10:
                try:
                    v = correlation([a[t] for t in dates], [b[t] for t in dates])
                except StatisticsError:
                    continue
                if isfinite(v) and v > 0:
                    options.append((v, etf))
        if options:
            proxies[symbol] = max(options)[1]
    return Panel(end, members, proxies, {s: previous[s] for s in members})


def _bp(last, first):
    return 10_000 * (last / first - 1)


def session_start(at):
    if at.utcoffset() is None:
        raise ValueError("Need an aware timestamp")
    return at.astimezone(NY).replace(hour=9, minute=30, second=0, microsecond=0)


def observations(panel: Panel, series: dict[str, list[Candle]], at: datetime):
    start = session_start(at)
    if start.date().replace(day=1) != panel.month or at.second or at.microsecond:
        raise ValueError("Wrong panel or decision timestamp")
    stats = {}
    for symbol in set(panel.members) | set(panel.proxies.values()) | {"SPY"}:
        bars = {}
        conflict = False
        for b in series.get(symbol, ()):
            if b.timestamp.utcoffset() is None or b.symbol != symbol:
                raise ValueError("Bad symbol or timestamp")
            if not start <= b.timestamp < at:
                continue
            if b.timestamp.second or b.timestamp.microsecond or not isfinite(b.volume) or b.volume <= 0:
                continue
            if b.timestamp in bars and bars[b.timestamp] != b:
                conflict = True
                break
            bars[b.timestamp] = b
        if conflict or any(at-i*MINUTE not in bars for i in range(1, 16)):
            continue
        tail = [bars[at-i*MINUTE] for i in range(15, 0, -1)]
        price = tail[-1].close
        weight = total = 0.
        for b in bars.values():
            v = b.vwap if b.vwap is not None else b.close
            if not isfinite(v) or v <= 0:
                break
            total += b.volume
            weight += v*b.volume
        else:
            stats[symbol] = (_bp(price, tail[0].open), _bp(price, tail[-5].open),
                             _bp(max(b.high for b in tail), min(b.low for b in tail)),
                             _bp(price, weight/total), 5 <= price < 500)
    valid = [s for s in panel.members if s in stats]
    if not valid:
        return []
    breadth = sum(stats[s][0] > 0 for s in valid) / len(valid)
    out = []
    for s in valid:
        move, last, span, vw, band = stats[s]
        out.append(Observation(s, at, (move > 0)-(move < 0), move, last, span, vw,
                               stats.get("SPY", (None,))[0],
                               stats.get(panel.proxies.get(s), (None,))[0], breadth, band))
    return out


def read_sip(client, symbols, start, end, *, daily=False, deadline=None):
    """SDK get_stock_bars follows all pages when limit is omitted. End is exclusive."""
    if start.utcoffset() is None or end.utcoffset() is None or end <= start:
        raise ValueError("Invalid SIP interval")
    symbols = sorted(set(symbols))
    result = defaultdict(list)
    for index in range(0, len(symbols), 100):
        batch = symbols[index:index+100]
        if deadline is not None and monotonic() >= deadline:
            raise TimeoutError("SIP data deadline")
        bars = client.get_stock_bars(StockBarsRequest(
            symbol_or_symbols=batch, timeframe=TimeFrame.Day if daily else TimeFrame.Minute,
            start=start, end=end-timedelta(microseconds=1), adjustment=Adjustment.RAW, feed=DataFeed.SIP))
        if deadline is not None and monotonic() >= deadline:
            raise TimeoutError("Late SIP data")
        for symbol, rows in bars.data.items():
            if symbol not in batch:
                raise ValueError("Mismatched SIP response")
            for b in rows:
                if b.symbol != symbol or b.timestamp.utcoffset() is None:
                    raise ValueError("Invalid SIP provenance")
                if start <= b.timestamp < end:
                    result[symbol].append(Candle(symbol, b.timestamp, b.open, b.high, b.low,
                                                 b.close, b.volume, b.vwap, b.trade_count))
    return dict(result)


class SessionBars:
    """Publish only a successful batch. Replace the overlap even for omitted symbols."""

    def __init__(self, panel):
        self.symbols = set(panel.members) | set(panel.proxies.values()) | {"SPY"}
        self.series = {}
        self.through = None

    def update(self, client, at, deadline=None):
        opening = session_start(at)
        if self.through and at < self.through:
            raise ValueError("Clock moved backwards")
        start = max(opening, self.through-15*MINUTE) if self.through else opening
        delta = read_sip(client, self.symbols, start, at, deadline=deadline)
        self.series = {s: sorted([b for b in self.series.get(s, ()) if opening <= b.timestamp < start]
                                 + delta.get(s, []), key=lambda b: b.timestamp) for s in self.symbols}
        self.through = at
        return self.series


def monthly_panel(day, names, client, directory, deadline=None):
    """One snapshot per month. Recheck eligibility for orders separately."""
    start, end = month_bounds(day)
    path = Path(directory) / f"morning-sip-v1-{end.isoformat()}.json"
    if path.exists():
        data = json.loads(path.read_text(encoding="utf8"))
        members = tuple(data["members"])
        proxies = data["proxies"]
        if (data["month"] != end.isoformat() or data["feed"] != "sip" or data["version"] != 1
                or len(members) != 500 or len(set(members)) != 500
                or any(not re.fullmatch(r"[A-Z]{1,5}(\.[A-Z])?", s) or s in REFS for s in members)
                or set(proxies).difference(members) or set(proxies.values()).difference(SECTORS)
                or set(data["previous"]) != set(members)):
            raise ValueError("Invalid frozen SIP panel")
        previous = {s: tuple(pair) for s, pair in data["previous"].items()}
        if any(not (isfinite(h) and h >= l > 0) for h, l in previous.values()):
            raise ValueError("Invalid reference prices")
        return Panel(end, members, proxies, previous)
    daily = read_sip(client, set(names) | set(SECTORS), datetime.combine(start, datetime.min.time(), NY),
                     datetime.combine(end, datetime.min.time(), NY), daily=True, deadline=deadline)
    result = panel_for(day, names, daily)
    if len(result.members) != 500 or not set(SECTORS).issubset(daily):
        raise ValueError("Incomplete monthly SIP panel")
    path.parent.mkdir(exist_ok=True, parents=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf8") as f:
            json.dump(dict(month=end.isoformat(), version=1, feed="sip", members=result.members,
                           proxies=result.proxies, previous=result.previous), f, allow_nan=False)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)
    return result
