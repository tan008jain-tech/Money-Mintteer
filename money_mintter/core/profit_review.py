"""Replay the same completed-minute exit policy in session and after reconciliation.

The monitor has market-data access only. It cannot cancel broker protection or
sell the same shares twice. A trigger records a decision, never a pretend fill.
"""
from datetime import datetime, timedelta
from statistics import median

from money_mintter.core.risk import route_cost
from money_mintter.strategy.structure import tick
from math import isfinite

from alpaca.data.enums import DataFeed
from alpaca.data.requests import StockBarsRequest
from alpaca.data.timeframe import TimeFrame
from money_mintter.strategy.morning import NY

MINUTE = timedelta(minutes=1)


def minute(t):
    return t.replace(second=0, microsecond=0)


def exposure_windows(events, now):
    """Use broker timestamps. Keep partial positions open until the final distinct fill."""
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

    fills = {}
    for event in events:
        if event["event_type"] != "fill" or event.get("order_id") not in exits:
            continue
        if not event.get("transaction_time") or not event.get("fill_id"):
            continue
        when = datetime.fromisoformat(event["transaction_time"])
        if when <= now:
            key = exits[event["order_id"]]
            qty = float(event["qty"])
            if not isfinite(qty) or qty <= 0:
                raise ValueError("Invalid exit quantity")
            item = (key, when, qty)
            if fills.setdefault(event["fill_id"], item) != item:
                raise ValueError("Conflicting exit fill")
    closed = {}
    remaining = {k: float(o["filled_qty"]) for k, o in confirmed.items()}
    for key, when, qty in sorted(fills.values(), key=lambda x:x[1]):
        remaining[key] -= qty
        if remaining[key] < -1e-8:
            raise ValueError("Exits exceed entry")
        if remaining[key] <= 1e-8:
            closed[key] = when
    for key, order in confirmed.items():
        if not order.get("filled_at") or key not in stops:
            continue
        filled = datetime.fromisoformat(order["filled_at"])
        if filled > now or filled.astimezone(NY).date() != now.astimezone(NY).date():
            continue
        yield key, order, stops[key], minute(filled)+MINUTE, minute(closed.get(key, now)), key in closed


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
                   if e["event_type"] in {"entry_intent","entry_repriced"} and e.get("client_order_id")}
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


def split_sizes(plan, qty, entry, spread, settings, risk_budget):
    """Allocate the actual fill subject to the extra exit cost and risk budget."""
    if (type(qty) is not int or qty < 1 or not all(isfinite(x) and x > 0
            for x in (entry, spread, risk_budget))):
        raise ValueError("Need a confirmed whole quantity and valid cost inputs")
    if qty == 1:
        return (qty,), "single_share"
    if not plan.extension or plan.signal.sign*(plan.extension-plan.target) <= 0:
        return (qty,), "no_extension"
    first = max(1, (3*qty+5)//10)
    parts = (first, qty-first)
    worst = max(plan.stop, plan.target, plan.extension)
    cost = route_cost(settings, qty, worst, spread, portions=parts)
    if (abs(entry-plan.stop)*qty + cost > risk_budget
            or plan.signal.sign*(plan.target-entry)*qty < cost*settings.min_gross_to_cost_multiple):
        return (qty,), "split_cost_or_risk"
    return parts, "structural_split"


def compare_exits(plan, bars, qty, entry, spread, settings, risk_budget, start, end):
    """Compare bar touches for a fixed interval [start,end). No implied broker fills.

    A confirmed pivot can tighten a stop from the next minute only. Unknown
    intrabar ordering produces separate adverse-first and favorable-first paths.
    """
    d = plan.signal.sign
    if (end <= start or start < plan.confirmed or start != minute(start) or end != minute(end)
            or d*(entry-plan.stop) <= 0 or d*(plan.target-entry) <= 0):
        raise ValueError("Invalid comparison window or geometry")
    path = [b for b in bars if start <= b.timestamp < end]
    if len(path) != (end-start)//MINUTE or any(
            b.timestamp != start+i*MINUTE or b.symbol != plan.symbol
            or not isfinite(b.volume) or b.volume <= 0 for i,b in enumerate(path)):
        return {"first":"unknown", "reason":"incomplete_path"}
    parts, reason = split_sizes(plan, qty, entry, spread, settings, risk_budget)
    split = len(parts) == 2
    upper = [d*(b.high if d > 0 else b.low) for b in path]
    lower = [d*(b.low if d > 0 else b.high) for b in path]
    t1, stop = d*plan.target, d*plan.stop

    def net(exits):
        sizes = tuple(n for n,_ in exits)
        cost = route_cost(settings, qty, max(p for _,p in exits), spread, portions=sizes)
        return round(sum(n*d*(p-entry) for n,p in exits)-cost, 6)

    def walk(trail, favorable):
        pieces = []
        active = stop
        pivots, moves = [], []
        left = qty
        first = "neither"
        threshold = t1
        for i,b in enumerate(path):
            hit, broken = upper[i] >= threshold, lower[i] <= active
            if not pieces and (hit or broken):
                first = "ambiguous" if hit and broken else ("target" if hit else "stop")
                if d*b.open <= active:
                    first = "stop"
                elif d*b.open >= threshold:
                    first = "target"
            # A gap through a stop is priced adversely at the open.
            if broken and (not hit or d*b.open <= active or
                           (not favorable and d*b.open < threshold)):
                sizes = (left,) if pieces else parts
                pieces.extend((n,d*min(active,d*b.open)) for n in sizes)
                break
            if hit:
                if pieces:
                    pieces.append((left, plan.extension))
                    break
                pieces.append((parts[0], plan.target))
                left -= parts[0]
                if not left:
                    break
                threshold = d*plan.extension
                if upper[i] >= threshold:
                    pieces.append((left, plan.extension))
                    break
                if broken:
                    pieces.append((left, d*min(active,d*b.open)))
                    break
            if not trail or not split:
                continue
            pivots = [(v,j) for v,j in pivots if lower[i] > v]
            if i >= 2 and lower[i-2] > lower[i-1] < lower[i]:
                pivots.append((lower[i-1],i-1))
            if not pieces or not pivots or i+1 == len(path):
                continue
            clearance = max(.01, spread, .1*median(x.range for x in path[max(0,i-14):i+1]))
            floor = d*entry + route_cost(settings, left, max(entry,plan.extension),spread)/left
            for v,j in sorted(pivots, reverse=True):
                new = d*tick(d*(v-clearance), -d)
                if max(floor,active) < new < min(t1,d*b.close):
                    moves.append(dict(stop=d*new, pivot=path[j].timestamp.isoformat(),
                                      confirmed=(path[j+1].timestamp+MINUTE).isoformat(),
                                      effective=(b.timestamp+MINUTE).isoformat(), clearance=clearance))
                    active = new
                    break
        else:
            pieces.append((left, path[-1].close))
        return dict(first=first, net=net(pieces), moves=moves, prices=pieces)

    # The full exit shares the same first-hit ordering, even on ambiguous bars.
    result = dict(parts=parts, split_reason=reason, first_fraction=parts[0]/qty,
                  timed_net=net([(qty,path[-1].close)]),
                  mfe=max(0,max(upper)-d*entry), mae=max(0,d*entry-min(lower)))
    for label, favorable in (("adverse_first",False),("favorable_first",True)):
        fixed, structural = walk(False,favorable), walk(True,favorable)
        if split:
            result[label] = dict(unchanged=fixed, structural=structural)
            for move in structural["moves"]:
                index = (datetime.fromisoformat(move["effective"])-start)//MINUTE
                breach = next((i for i in range(index,len(path)) if lower[i] <= d*move["stop"]),None)
                if breach is not None:
                    move.update(breach=path[breach].timestamp.isoformat(),
                                exceeded_again=any(h>t1 for h in upper[breach+1:]),
                                t2_again=any(h>=d*plan.extension for h in upper[breach+1:]),
                                invalidated_later=any(l<=stop for l in lower[breach+1:]))
        else:
            result[label] = {}
        result[label]["full_net"] = net([(qty,fixed["prices"][0][1])])
        result["first"] = fixed["first"]
    return result


def structural_stop(path, d, entry, first, extension, active, qty, bid, ask, settings):
    """Use only still-defended completed pivots. Never loosen or cross T1."""
    if (len(path)<3 or d not in (-1,1) or not 0<bid<ask or qty<=0
            or not d*entry<d*first<d*extension):
        return None
    levels = [b.low if d>0 else -b.high for b in path]
    clearance = max(.01,ask-bid,.1*median(b.range for b in path[-15:]))
    floor = d*entry + route_cost(settings,qty,max(entry,extension),ask-bid)/qty
    ceiling = min(d*first,d*path[-1].close,d*(bid if d>0 else ask))
    defended = levels[-1]
    best = None
    for i in range(len(path)-2,0,-1):
        level = levels[i]
        if level<min(defended,levels[i-1]):
            candidate = tick(d*(level-clearance),-d)
            if max(floor,d*active)<d*candidate<ceiling and (not best or d*candidate>d*best["stop_price"]):
                best = dict(stop_price=candidate,pivot=path[i].timestamp.isoformat(),
                            confirmed=(path[i+1].timestamp+MINUTE).isoformat(),
                            as_of=(path[-1].timestamp+MINUTE).isoformat(),clearance=clearance)
        defended = min(defended,level)
    return best
