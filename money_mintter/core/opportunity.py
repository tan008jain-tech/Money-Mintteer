"""Point-in-time equity context. All inputs are completed bars, never session outcomes."""
from dataclasses import replace
from datetime import timedelta
from math import sqrt
from zoneinfo import ZoneInfo

from money_mintter.core.sectors import SPOT_BTC, exposure_group
from money_mintter.core.selector import session_vwap, Layer4CandidateScore
from money_mintter.domain import Side

NY = ZoneInfo("America/New_York")


def _regular(bars):
    start = bars[-1].timestamp.astimezone(NY).replace(hour=9, minute=30, second=0, microsecond=0)
    return [bar for bar in bars if bar.timestamp >= start]


def _move(bars, end):
    if not bars or bars[-1].timestamp != end:
        return 0.0
    sample = _regular(bars[-16:])
    if len(sample) < 2 or end - sample[0].timestamp != timedelta(minutes=len(sample)-1):
        return 0.0
    return sample[-1].close / sample[0].close - 1


def opportunity_rank(records, bars_by_symbol, occupied):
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
            rec = replace(rec, score=.8*rec.score + .1*efficiency + .1*activity)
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
        stock=_move(regular, last.timestamp), spy=_move(benchmarks.get("SPY"), last.timestamp),
        qqq=_move(benchmarks.get("QQQ"), last.timestamp),
        sector=_move(benchmarks.get(rec.sector_etf), last.timestamp),
        rs=rec.s_rs_spy, sector_rs=rec.s_rs_sector, atr5=profile["atr_5m"],
    )
    if len(regular) >= 6:
        prior = regular[-6:-1]
        context.update(prior_high=max(b.high for b in prior), prior_low=min(b.low for b in prior))
    if previous:
        context.update(previous=previous, gap=regular[0].open/previous-1)
    return replace(inst, context=tuple(context.items()))


def direction(inst):
    return 1 if inst.side is Side.BUY else -1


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
    turn = bool({"struct", "cisd"}.intersection(inst.confirmations))
    momentum = d*c["stock"] > 0 and d*(c["rs"]-.5) > 0
    pivot = c.get("prior_high" if d > 0 else "prior_low", c["close"])
    breakout = d*(c["close"]-pivot) > 0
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
