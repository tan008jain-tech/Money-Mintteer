"""One read-only pass over the latest started US session, independent of the order writer."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
from math import isfinite
from time import monotonic

from alpaca.trading.enums import AssetClass, AssetStatus
from alpaca.trading.requests import GetAssetsRequest, GetCalendarRequest

from money_mintter.core.eligibility import StructuralEligibilityEngine
from money_mintter.core.panel import MINUTE, SessionBars, monthly_panel, observations, read_sip
from money_mintter.strategy.morning import NY, on_grid, ranked_signals, reference_slots
from money_mintter.strategy.structure import confirmed_plan


def _local(stamp):
    # Alpaca's Calendar model exposes naive exchange times. Clock timestamps are aware.
    return stamp.replace(tzinfo=NY) if stamp.utcoffset() is None else stamp.astimezone(NY)


@dataclass(frozen=True, slots=True)
class Window:
    opening: datetime
    close: datetime
    through: datetime
    cutoff: datetime
    flatten: datetime
    prior: datetime

    def grid(self):
        for i in range(8):
            at = self.opening + (30+15*i)*MINUTE
            if at <= self.through and at < self.cutoff and on_grid(at,self.close):
                yield at


def calendar_window(calendar, now, settings):
    if now.utcoffset() is None:
        raise ValueError("Broker clock has no timezone")
    sessions = sorted((_local(c.open),_local(c.close)) for c in calendar if _local(c.open)<=now)
    if len(sessions)<2:
        raise ValueError("Need two distinct exchange sessions")
    (prior,_),(opening,close) = sessions[-2:]
    if (prior.date() >= opening.date() or opening.date() != close.date() or close <= opening
            or opening.hour != 9 or opening.minute != 30 or opening.weekday() > 4):
        raise ValueError("Invalid exchange schedule")
    flatten = close-settings.flatten_minutes_before_close*MINUTE
    cutoff = close-settings.no_new_entries_minutes_before_close*MINUTE
    # Latest confirmation at 11:59, one minute of lag, then 60 minutes of observation.
    through = min(now.astimezone(NY).replace(second=0,microsecond=0),
                  opening.replace(hour=13,minute=0),close)
    return Window(opening,close,through,cutoff,flatten,prior)


def prepare(broker, data, settings, directory):
    clock = broker.get_clock()
    now = clock.timestamp
    if now.utcoffset() is None or abs((datetime.now(timezone.utc)-now).total_seconds()) > 10:
        raise ValueError("Check the local and broker clocks")
    day = now.astimezone(NY).date()
    calendar = broker.get_calendar(GetCalendarRequest(start=day-timedelta(days=16),end=day))
    window = calendar_window(calendar,now,settings)
    assets = broker.get_all_assets(GetAssetsRequest(asset_class=AssetClass.US_EQUITY,
                                                     status=AssetStatus.ACTIVE))
    _, metadata, _ = StructuralEligibilityEngine().filter_universe(assets,logging.getLogger(__name__))
    if len(metadata)<500:
        raise ValueError("Insufficient active asset coverage")
    names = {s:v["name"] for s,v in metadata.items()}
    deadline = monotonic()+settings.max_outage_minutes*60
    panel = monthly_panel(window.opening.date(),names,data,directory,deadline)
    prior_start = window.prior.replace(hour=0,minute=0)
    daily = read_sip(data,panel.members,prior_start,prior_start+timedelta(days=1),
                     daily=True,deadline=deadline)
    previous = {s:(b[0].high,b[0].low) for s,b in daily.items()
                if len(b)==1 and isfinite(b[0].volume) and b[0].volume>0}
    return window, panel, previous, metadata


def collect(broker, data, settings, directory):
    window, panel, previous, metadata = prepare(broker,data,settings,directory)
    if window.through < window.opening+30*MINUTE:
        raise ValueError("The first decision is available after 10:00 New York time")
    series = SessionBars(panel).update(data,window.through,monotonic()+settings.max_outage_minutes*60)
    if not series.get("SPY"):
        raise ValueError("No SIP benchmark data")
    return window,panel,series,previous,metadata


def decisions(window,panel,series):
    """Reconstruct prior extreme events even when a scan starts late. Never catch up orders."""
    seen, busy = set(), {}
    for at in window.grid():
        rows = observations(panel,series,at)
        signals = ranked_signals(rows,seen,close=window.close)
        by_symbol = {row.symbol:row for row in rows}
        reference = {s.key for s in reference_slots(
            (s for s in signals if by_symbol[s.symbol].affordable_band), busy)}
        yield at,by_symbol,signals,reference


def confirmation(window, signal, bars, previous, spread, settings):
    """Only a completed minute can confirm. The modeled entry uses the following minute."""
    if signal.at not in window.grid():
        return None,"outside_grid"
    if previous is None:
        return None,"missing_prior"
    for i in range(1,15):
        at = signal.at+i*MINUTE
        if at+MINUTE >= min(signal.expires,window.cutoff):
            return None,"expired"
        if at > window.through:
            return None,"pending"
        plan,reason = confirmed_plan(signal,bars,previous,at,spread,settings)
        if reason != "waiting":
            return plan,reason
    return None,"expired"
