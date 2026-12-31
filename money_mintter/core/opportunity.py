"""Point-in-time equity context. All inputs are completed bars, never session outcomes."""
from dataclasses import replace
from datetime import timedelta
from math import sqrt, isfinite
from bisect import bisect_left
from statistics import median
from zoneinfo import ZoneInfo

from money_mintter.core.sectors import SPOT_BTC, exposure_group
from money_mintter.core.selector import session_vwap, Layer4CandidateScore
from money_mintter.domain import Side

NY = ZoneInfo("America/New_York")


def _regular(bars):
    if not bars:
        return []
    start = bars[-1].timestamp.astimezone(NY).replace(hour=9, minute=30, second=0, microsecond=0)
    return [bar for bar in bars if bar.timestamp >= start]


def _move(bars, end):
    if not bars or bars[-1].timestamp != end:
        return 0.0
    sample = _regular(bars[-16:])
    if len(sample) < 2 or end - sample[0].timestamp != timedelta(minutes=len(sample)-1):
        return 0.0
    return sample[-1].close / sample[0].close - 1


def relative_volume(bars):
    """Last five completed regular minutes vs matching NY minutes on prior dates."""
    if not bars:
        return None
    end = bars[-1].timestamp.astimezone(NY)
    if (end.hour, end.minute) < (9, 34):
        return None

    def volume(last):
        start = last - timedelta(minutes=4)
        idx = bisect_left(bars, start, key=lambda b: b.timestamp)
        sample = bars[idx:idx+5]
        if len(sample) != 5 or any(
            b.timestamp != start + timedelta(minutes=k) or not isfinite(b.volume)
            for k, b in enumerate(sample)
        ):
            return None
        return sum(b.volume for b in sample)

    current = volume(end)
    if current is None:
        return None
    history = []
    for back in range(1, 31):
        day = end - timedelta(days=back)
        if day.weekday() < 5:
            value = volume(day)
            if value and value > 0:
                history.append(value)
    return current/median(history) if len(history) >= 5 else None


def developing_retest(bars):
    """Track a recent three-candle 5m gap approaching its first 1m retest.

    This cheap screen runs across the pool. Only native SIP 5m bars in the
    full detector can confirm a sweep, displacement or executable entry.
    """
    tail = _regular(bars[-45:])
    if not tail:
        return False
    end = tail[-1].timestamp
    through = len(tail) - (end.minute+1) % 5
    if through < 15:
        return False
    for i in range(through, max(14, through-30), -5):
        leg = tail[i-15:]
        if end - leg[0].timestamp != timedelta(minutes=len(leg)-1):
            break
        left, middle, right, since = leg[:5], leg[5:10], leg[10:15], leg[15:]
        up = middle[-1].close > middle[0].open
        lower = max(b.high for b in (left if up else right))
        upper = min(b.low for b in (right if up else left))
        if upper <= lower or any(lower <= b.close <= upper for b in since[:-1]):
            continue
        if up:
            if any(b.close < lower for b in since):
                continue
            distance = tail[-1].close - upper
        else:
            if any(b.close > upper for b in since):
                continue
            distance = lower - tail[-1].close
        if distance <= upper-lower:
            return True
    return False


def fresh_focus(bars, record):
    """A new retest approach or first directional break, using completed bars only."""
    tail = _regular(bars[-7:])
    if len(tail) < 7 or tail[-1].timestamp-tail[0].timestamp != timedelta(minutes=6):
        return False
    if developing_retest(bars) and not developing_retest(bars[-46:-1]):
        return True
    prior = tail[1:-1]
    before = tail[:-2]
    if record.s_rs_spy > .5:
        return (tail[-1].close > max(b.high for b in prior)
                and tail[-2].close <= max(b.high for b in before))
    return (record.s_rs_spy < .5 and tail[-1].close < min(b.low for b in prior)
            and tail[-2].close >= min(b.low for b in before))


def range_cost_coverage(bars, budget, settings):
    """Ranking proxy only. Compare recent range at whole-share size with the cost floor.

    Direction, exact stop, future quote spread and filled quantity are unknown.
    Missing or incomplete windows remain neutral.
    """
    if settings is None or not isfinite(budget) or budget <= 0:
        return None
    tail = _regular(bars[-15:])
    if len(tail) != 15 or tail[-1].timestamp-tail[0].timestamp != timedelta(minutes=14):
        return None
    price = tail[-1].close
    if not isfinite(price) or price <= 0:
        return None
    qty = int(budget / price)
    fees = 2*max(settings.commission_per_order_usd, settings.commission_per_share_usd*qty)
    slip = qty*price*settings.paper_slippage_bps/10_000
    floor = settings.min_gross_to_cost_multiple*(fees+slip)
    if floor <= 0:
        return None
    span = max(b.high for b in tail) - min(b.low for b in tail)
    return qty*span/floor if isfinite(span) and span >= 0 else None


def opportunity_rank(records, bars_by_symbol, occupied, *, paper=True, budget=0, settings=None):
    """Blend current participation with the prior ranking. Keep one spot BTC fund."""
    ranked = []
    for rec in records:
        if not isinstance(rec, Layer4CandidateScore):
            return records
        tail = _regular(bars_by_symbol[rec.symbol][-20:])
        if len(tail) >= 6:
            path = sum(abs(b.close-a.close) for a, b in zip(tail, tail[1:]))
            efficiency = abs(tail[-1].close-tail[0].close) / path if path else 0
            volume = sum(b.volume for b in tail)
            participation = sum(b.volume for b in tail[-5:]) / volume if volume else 0
            # 2x the recent average volume earns the full participation bonus.
            activity = min(1, participation * len(tail) / 10)
            score = .8*rec.score + .1*efficiency + .1*activity
            if paper:
                bars = bars_by_symbol[rec.symbol]
                rvol = relative_volume(bars)
                if rvol is not None:
                    activity = .5*activity + .5*min(1, rvol/2)
                # Reassign half the VWAP proximity weight to directional follow-
                # through and developing retests. Retain the ordinary ranking for
                # unexceptional moves without excluding them.
                prior = tail[-6:-1]
                breakout = ((tail[-1].close > max(b.high for b in prior) and rec.s_rs_spy > .5)
                            or (tail[-1].close < min(b.low for b in prior) and rec.s_rs_spy < .5))
                focus = max(float(developing_retest(bars)), float(breakout))
                score = (.8*rec.score - .12*rec.s_location + .12*focus
                         + .1*efficiency + .1*activity)
                coverage = range_cost_coverage(bars, budget, settings)
                if coverage is not None:
                    # Cap the penalty at the weight of one participation factor.
                    score = max(0.0, score - .1*max(0.0, 1-coverage))
            rec = replace(rec, score=score)
        ranked.append(rec)
    result = []
    btc = bool(SPOT_BTC.intersection(occupied))
    for rec in sorted(ranked, key=lambda r: (-r.score, r.symbol)):
        if rec.symbol in SPOT_BTC:
            if btc:
                continue
            btc = True
        result.append(rec)
    return result


def follow_up(ranked, previous, limit, watching=None, bars_by_symbol=None):
    """Preserve discovery slots and revisit eligible reactions before ordinary repeats."""
    head = limit - min(2, limit//2)
    watching = watching or {}
    # Start from today's fresh eligible pool, never from a stored instruction.
    # An active watch can be outside the usual eight-name working list.
    watched = [r for r in ranked[head:] if r.symbol in watching]
    watched.sort(key=lambda r: watching[r.symbol])  # earliest expiry, then strongest
    chosen = {r.symbol for r in watched[:limit-head]}
    tail = [r for r in ranked[head:8] if r.symbol not in chosen]
    # Give one newly developing name in the top eight precedence over
    # ordinary repeats. Existing watches and the leaders always come first.
    fresh = None
    if previous and bars_by_symbol and len(chosen) < limit-head:
        fresh = next((r.symbol for r in ranked[:8]
                      if r.symbol not in previous and r.symbol not in watching
                      and isinstance(r, Layer4CandidateScore)
                      and fresh_focus(bars_by_symbol.get(r.symbol, ()), r)), None)
    tail.sort(key=lambda r: (r.symbol != fresh, r.symbol not in previous))
    remainder = [r for r in ranked[8:] if r.symbol not in chosen]
    return ranked[:head] + watched[:limit-head] + tail + remainder


def enrich(inst, rec, bars, benchmarks, profile):
    regular = _regular(bars)
    last = regular[-1]
    previous = None
    for bar in reversed(bars[:-len(regular)]):
        local = bar.timestamp.astimezone(NY)
        if (local.hour, local.minute) == (15, 59):
            previous = bar.close
            break
        if (9, 30) <= (local.hour, local.minute) < (15, 59):
            break  # Early close or incomplete prior session. Avoid older anchors.
    context = dict(
        open=regular[0].open, close=last.close, vwap=session_vwap(bars) or last.close,
        last_open=last.open,
        stock=_move(regular, last.timestamp), spy=_move(benchmarks.get("SPY"), last.timestamp),
        qqq=_move(benchmarks.get("QQQ"), last.timestamp),
        sector=_move(benchmarks.get(rec.sector_etf), last.timestamp),
        rs=rec.s_rs_spy, sector_rs=rec.s_rs_sector, atr5=profile["atr_5m"],
    )
    if len(regular) >= 6:
        prior = regular[-6:-1]
        context.update(prior_high=max(b.high for b in prior), prior_low=min(b.low for b in prior))
    # A recent extreme only counts after five complete minutes away from it.
    # Never bridge gaps or carry a previous session's extreme into this window.
    hour = regular[-60:]
    if len(hour) >= 15 and last.timestamp-hour[0].timestamp == timedelta(minutes=len(hour)-1):
        high = max(b.high for b in hour[:-5])
        low = min(b.low for b in hour[:-5])
        if high > max(b.high for b in hour[-5:]):
            context["recent_high"] = high
        if low < min(b.low for b in hour[-5:]):
            context["recent_low"] = low
    if previous:
        context.update(previous=previous, gap=regular[0].open/previous-1)
    return replace(inst, context=tuple(context.items()))


def direction(inst):
    return 1 if inst.side is Side.BUY else -1


def evidence(inst):
    c = dict(inst.context)
    d = direction(inst)
    pivot = c.get("prior_high" if d > 0 else "prior_low", c["close"])
    return (d*c["stock"] > 0 and d*(c["rs"]-.5) > 0,
            d*(c["close"]-pivot) > 0,
            bool({"struct", "cisd"}.intersection(inst.confirmations)))


def paper_score(inst):
    """Keep the raw ICT score for attribution. Reprice the evidence each minute."""
    score = float(inst.score)
    c = dict(getattr(inst, "context", ()))
    if not c:
        return score
    d = direction(inst)
    momentum, breakout, turn = evidence(inst)
    # Nested sweeps can describe one move. The extra point requires independent
    # follow-through, rather than counting the same failed push twice.
    nested = {"sweep", "sw15"}.issubset(inst.confirmations)
    if nested and not (turn or momentum or breakout):
        score -= 1
    if momentum and breakout:
        score += 1
        if (d*(c["sector_rs"]-.5) > 0 and d*(c["close"]-c["vwap"]) > 0
                and d*(c["close"]-c["open"]) > 0):
            score += 1
    return min(8.0, max(1.0, score))


REACTION_WAIT = "waiting for reaction inside gap"


def paper_wait(inst):
    """A price inside an imbalance is a location. Look for a reaction before entry."""
    c = dict(getattr(inst, "context", ()))
    if not c:
        return ""
    momentum, breakout, _ = evidence(inst)
    d = direction(inst)
    if (inst.sweep_ns and inst.timestamp_ns - inst.sweep_ns >= 60*60*10**9
            and not (momentum and breakout)):
        return "old sweep needs fresh directional break"
    if inst.zone_type == "disp_fvg" and "last_open" in c:
        # A reclaim after a wick or a close away from the gap can validate a
        # retest on a later minute while the original instruction is actionable.
        edge = inst.zone_top if d > 0 else inst.zone_bot
        reclaimed = d*(c["close"]-edge) > 0
        if not reclaimed and not breakout and d*(c["close"]-c["last_open"]) <= 0:
            return REACTION_WAIT
    return ""


def priority(inst, occupied):
    """Prefer aligned ideas and diversify scarce slots, without banning reversals."""
    c = dict(getattr(inst, "context", ()))
    if not c:
        return 0.0
    d = direction(inst)
    votes = [c["stock"], c["spy"], c["qqq"], c["sector"], c["rs"]-.5, c["sector_rs"]-.5,
             c["close"]-c["vwap"], c["close"]-c["open"]]
    if "previous" in c:
        votes.append(c["close"]-c["previous"])
    alignment = sum((v*d > 0)-(v*d < 0) for v in votes)/len(votes)
    overlap = sum(exposure_group(s) == exposure_group(inst.symbol) for s in occupied)
    return alignment - min(1, .5*overlap)


def profit_objective(inst, price, target, minutes):
    """For extended reversals use an intervening VWAP within the remaining range.

    Never extend or invent a multiple. A nearer objective still has to clear
    the normal cost and RR checks before it can be sent.
    """
    c = dict(inst.context)
    d = direction(inst)
    scale = c["atr5"]*sqrt(max(1, minutes/5))
    vwap = round(c["vwap"], 2)
    if (d*(c["close"]-c["open"]) < 0
            and 0 < d*(vwap-price) <= scale < d*(target-price)):
        return vwap
    return target


def nearer_targets(inst, price, target, minutes):
    """Optional paper exits for a distant objective without a fresh momentum break."""
    c = dict(inst.context)
    d = direction(inst)
    momentum, breakout, _ = evidence(inst)
    scale = c["atr5"] * sqrt(max(1, min(minutes, 60)/5))
    if minutes <= 0 or (momentum and breakout) or d*(target-price) <= scale:
        return []
    levels = ("recent_high" if d > 0 else "recent_low", "vwap", "open")
    candidates = [(key, round(c[key], 2)) for key in levels if key in c]
    return sorted(((key, level) for key, level in candidates if 0 < d*(level-price) <= scale),
                  key=lambda pair: d*pair[1])


def assess(inst, price, stop, target, spread, minutes):
    """Return executable metrics and one reason to wait, if any.

    An adverse session trend needs actual reversal evidence. A large RR caused
    by a collapsing distance to invalidation is never a ranking bonus.
    """
    d = direction(inst)
    c = dict(inst.context)
    initial = abs(inst.entry_price - inst.stop_price)
    risk = abs(price-stop)
    reward = abs(target-price)
    drift = d*(price-inst.entry_price)/initial
    counter = all(d*(c["close"]-c[k]) < 0 for k in ("open", "vwap"))
    # Range scale is a heuristic, not a probability or a new price target.
    scale = c["atr5"]*sqrt(max(1, minutes/5))
    metrics = dict(style="reversal" if counter else "continuation_or_mixed",
                   drift_r=round(drift, 4), spread_r=round(spread/risk, 4),
                   target_ranges=round(reward/scale, 3), executable_rr=round(reward/risk, 3))
    momentum, breakout, turn = evidence(inst)
    metrics.update(momentum=momentum, structural_shift=turn, breakout=breakout)
    if counter and not (momentum and (turn or breakout)):
        return metrics, "reversal needs directional momentum and structural confirmation"
    # A late continuation chasing a move after the signal has lost half
    # its payoff ratio requires fresh evidence. Do not penalize a strong move.
    original_rr = getattr(inst, "reward_risk", 0) or abs(inst.target_price-inst.entry_price) / initial
    if (not momentum and not breakout and drift > 0
            and abs(inst.target_price-price)/risk < original_rr/2):
        return metrics, "entry moved without follow-through and reward/risk halved"
    if spread >= risk/2 or risk - spread < initial/4:
        return metrics, "insufficient room beyond spread to structural stop"
    if reward > 2*scale and not (momentum and turn):
        return metrics, "distant objective lacks momentum and structure confirmation"
    return metrics, ""
