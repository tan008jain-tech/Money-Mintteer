"""Replay the same completed-minute exit policy in session and after reconciliation.

The monitor has market-data access only. It cannot cancel broker protection or
sell the same shares twice. A trigger records a decision, never a pretend fill.
"""
from datetime import datetime, timedelta
from math import isfinite

from alpaca.data.enums import DataFeed
from alpaca.data.requests import StockBarsRequest
from alpaca.data.timeframe import TimeFrame
from money_mintter.core.opportunity import NY

MINUTE = timedelta(minutes=1)


def minute(t):
    return t.replace(second=0, microsecond=0)


def exposure_windows(events, now):
    """Use broker timestamps. Only analyze the interval with the full filled size."""
    exits = {}
    confirmed = {}
    stops = {}
    for event in events:
        kind = event["event_type"]
        if kind == "protective_order_intent":
            stops[event["entry_order_id"]] = float(event["stop_loss_price"])
        elif kind == "protective_order_submitted" and event.get("entry_order"):
            confirmed[event["entry_order_id"]] = event["entry_order"]
            for order in [event.get("protective_order"), *(event.get("child_orders") or [])]:
                if order and order.get("order_id"):
                    exits[order["order_id"]] = event["entry_order_id"]
        elif kind in ("eod_close_order_submitted", "flatten_close_order_submitted"):
            matching = [k for k, v in confirmed.items() if v["symbol"] == event.get("symbol")]
            if matching:
                exits[event["order_id"]] = matching[-1]

    first_exit = {}
    for event in events:
        if event["event_type"] == "fill" and event["order_id"] in exits:
            key = exits[event["order_id"]]
            if not event.get("transaction_time"):
                continue
            when = datetime.fromisoformat(event["transaction_time"])
            if when <= now:
                first_exit[key] = min(when, first_exit.get(key, when))
    for key, order in confirmed.items():
        if not order.get("filled_at") or key not in stops:
            continue
        filled = datetime.fromisoformat(order["filled_at"])
        if filled > now or filled.astimezone(NY).date() != now.astimezone(NY).date():
            continue
        yield key, order, stops[key], minute(filled)+MINUTE, minute(first_exit.get(key, now)), key in first_exit


def cost_floor(intent, order):
    """Estimated round trip per filled share. Never spread fixed fees over unfilled shares."""
    try:
        qty = float(order["filled_qty"])
        fixed = float(intent["estimated_commission_per_order_usd"])
        variable = float(intent["estimated_commission_per_share_usd"])
        spread = float(intent["estimated_exit_spread_per_share_usd"])
        slip = float(intent["estimated_exit_slippage_per_share_usd"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    if qty <= 0 or not all(isfinite(x) and x >= 0 for x in (qty, fixed, variable, spread, slip)):
        return None
    return 2*max(fixed/qty, variable) + spread + slip


def review(bars, entry, stop, direction, start, end, *, cost=None):
    """Trail three completed candles, ratchet only, test on a later close.

    With known costs, allow a 0.5R close to arm only above estimated costs.
    Otherwise preserve the original 1R rule. Use two candles at 2R.
    """
    risk = direction * (entry-stop)
    if risk <= 0 or not isfinite(risk):
        raise ValueError("Invalid original trade risk")
    peak = adverse = 0.0
    trail = trigger = None
    window = []
    cursor = start
    missing = 0
    close_r = 0.0
    for bar in bars:
        if bar.timestamp < cursor or bar.timestamp >= end:
            continue
        if cursor != bar.timestamp:
            missing += (bar.timestamp-cursor)//MINUTE
            window.clear()
        cursor = bar.timestamp + MINUTE
        hi, lo = (bar.high, bar.low) if direction > 0 else (bar.low, bar.high)
        if not all(isfinite(x) and x > 0 for x in (hi, lo, bar.close)):
            raise ValueError("Invalid SIP prices")
        peak = max(peak, direction*(hi-entry)/risk)
        adverse = max(adverse, direction*(entry-lo)/risk)
        close_r = direction*(bar.close-entry)/risk
        if trigger or missing:
            continue
        if trail is not None and direction*(bar.close-trail) <= 0:
            trigger = dict(decided_at=cursor.isoformat(), close=bar.close,
                           close_r=round(close_r, 3), level=trail)
            continue
        window = (window + [direction*lo])[-3:]
        if close_r >= (1 if cost is None else .5) and len(window) == 3:
            level = min(window[-2:] if close_r >= 2 else window)
            if level > direction*entry + (cost or 0) and (trail is None or level > direction*trail):
                trail = direction*level
    missing += max(0, (end-cursor)//MINUTE)
    if cost is not None and trigger:
        trigger["net_at_close_per_share"] = round(direction*(trigger["close"]-entry)-cost, 4)
    return dict(cost_per_share=cost, mfe_r=round(peak, 4), mae_r=round(adverse, 4),
                close_r=round(close_r, 4), missing_minutes=missing,
                minutes=max(0, (end-start)//MINUTE)-missing,
                proposed_stop=trail, shadow_exit=trigger)


class ProfitReview:
    def __init__(self):
        self.finished = set()
        self.history = {}

    def update(self, journal, client, now, logger):
        events = list(journal.read_events())
        intents = {e["client_order_id"]: e for e in events
                   if e["event_type"] == "entry_intent" and e.get("client_order_id")}
        windows = [w for w in exposure_windows(events, now)
                   if w[0] not in self.finished and w[3] < w[4]]
        if not windows:
            return
        # One batch, only newly closed minutes plus one overlap for SIP revisions.
        starts = []
        for _, order, _, start, end, _ in windows:
            cache = self.history.setdefault(order["symbol"], {})
            starts.append(max(start, max(cache, default=start)) if start in cache else start)
        data = client.get_stock_bars(StockBarsRequest(
            symbol_or_symbols=sorted({w[1]["symbol"] for w in windows}),
            timeframe=TimeFrame.Minute, feed=DataFeed.SIP,
            start=min(starts), end=max(w[4] for w in windows),
        )).data
        for key, order, stop, start, end, closed in windows:
            sym = order["symbol"]
            cache = self.history[sym]
            cache.update({b.timestamp: b for b in data.get(sym, ()) if b.timestamp < minute(now)})
            result = review([cache[k] for k in sorted(cache)], float(order["filled_avg_price"]),
                            stop, 1 if order["side"] == "buy" else -1, start, end,
                            cost=cost_floor(intents.get(order.get("client_order_id")), order))
            logger.info("[Profit review] symbol=%s filled_at=%s through=%s closed=%s %s",
                        sym, order["filled_at"], end.isoformat(), closed, result)
            if closed:
                self.finished.add(key)
