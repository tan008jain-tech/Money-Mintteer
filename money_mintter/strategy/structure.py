"""Known price levels, fresh confirmation and invalidation for morning paper trades."""
from datetime import timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from math import isfinite
from statistics import median

from money_mintter.strategy.morning import NY, Pattern, TradePlan

MINUTE = timedelta(minutes=1)
MIN_LIQUIDITY_TARGET_REWARD_RISK = 1.10


def clears_reward_floor(entry, stop, target, minimum=MIN_LIQUIDITY_TARGET_REWARD_RISK,
                        min_target_pct=0.0) -> bool:
    """Compare price distances without binary rounding at a policy boundary."""
    prices = [Decimal(str(x)) for x in (entry, stop, target, minimum, min_target_pct)]
    if any(not x.is_finite() for x in prices):
        return False
    entry, stop, target, floor, pct = prices
    reward = abs(target - entry)
    return (min(entry, stop, target) > 0 and (stop < entry < target or target < entry < stop)
            and reward >= abs(entry - stop) * max(Decimal("1.10"), floor)
            and 100 * reward >= entry * pct)


def tick(price, direction):
    rounding = ROUND_CEILING if direction > 0 else ROUND_FLOOR
    return float(Decimal(str(price)).quantize(Decimal(".01"), rounding=rounding))


def plan_valid(plan, price, settings):
    d = plan.signal.sign
    return (isfinite(price) and d*(price-plan.stop) > 0 and d*(plan.target-price) > 0
            and clears_reward_floor(price, plan.stop, plan.target, settings.min_reward_risk,
                                    settings.min_target_pct))


def _extreme(b, d):
    return b.high if d > 0 else b.low


def _targets(bars, previous, d):
    """Each candidate records the time it first became knowable."""
    levels = []
    if previous:
        levels.append((previous[0 if d > 0 else 1], "prior_session", 0))
    opening = bars[0].timestamp
    for width in (5, 15, 60):
        chunks = [bars[i:i+width] for i in range(0, len(bars)-width+1, width)]
        values = [max(d*_extreme(b, d) for b in block) for block in chunks]
        for j in range(1, len(values)-1):
            if values[j-1] < values[j] > values[j+1]:
                levels.append((values[j]*d, f"{width}m_pivot", (j+2)*width))
    if len(bars) >= 15:
        high = max(d*_extreme(b, d) for b in bars[:-5])
        levels.append((high*d, "pre_move_extreme", len(bars)-5))
    # Pre-existing levels reached again after formation are consumed.
    for value, name, known in levels:
        if not any(d*(_extreme(b,d)-value) >= 0 for b in bars[known:]):
            formed = opening + known*MINUTE
            yield tick(value, -d), f"{name}@{formed.isoformat()}"
    vwap = sum((b.vwap if b.vwap is not None else b.close)*b.volume for b in bars)/sum(b.volume for b in bars)
    yield tick(vwap, -d), "session_vwap"


def confirmed_plan(signal, history, previous, as_of, spread, settings):
    """First confirmation only. Reject stale/broken paths instead of moving the destination."""
    at, d = signal.at, signal.sign
    if as_of.utcoffset() is None or not at <= as_of < signal.expires:
        return None, "expired"
    if not isfinite(spread) or spread <= 0:
        return None, "invalid_spread"
    opening = at.astimezone(NY).replace(hour=9, minute=30)
    bars = [b for b in history if opening <= b.timestamp <= as_of-MINUTE]
    if (not bars or bars[-1].timestamp != as_of.replace(second=0, microsecond=0)-MINUTE
            or any(b.timestamp != opening+i*MINUTE or b.symbol!=signal.symbol or b.volume<=0
                   or not isfinite(b.volume) or (b.vwap is not None and (b.vwap<=0 or not isfinite(b.vwap)))
                   for i,b in enumerate(bars))):
        return None, "missing_path"
    i = int((at-opening)/MINUTE)
    if i < 30 or len(bars) < i:
        return None, "warmup"
    known = bars[:i]
    if signal.pattern is Pattern.PULLBACK:
        boundary = _extreme(known[-1], d)
        base = known[-5:]
        invalidation = "retracement"
    else:
        # Last 15 minutes must have breached the preceding fifteen-minute extreme.
        boundary = min(d*_extreme(b,-d) for b in known[-30:-15])*d
        base = known[-15:]
        invalidation = "failed_extension"
        if min(d*_extreme(b,-d) for b in base) >= d*boundary:
            return None, "no_breach"
    pivot = min(base, key=lambda b:d*_extreme(b,-d))
    # Avoid adding a whole tick when subtracting two decimal quote prices.
    ranges = (Decimal(str(b.high))-Decimal(str(b.low)) for b in known[-15:])
    clearance = max(Decimal(".01"), Decimal(str(spread)), median(ranges)/10)
    stop = tick(Decimal(str(_extreme(pivot,-d)))-d*clearance,-d)
    anchor = known[-1].close
    levels = sorted(((level, source) for level, source in _targets(known,previous,d)
                     if d*(level-anchor)>0), key=lambda pair:d*pair[0])
    if not levels:
        return None, "no_destination"
    target, source = levels[0]
    extension = next((x for x,_ in levels if d*(Decimal(str(x))-Decimal(str(target)))>clearance), None)
    for b in bars[i:]:
        if d*(_extreme(b,-d)-stop) <= 0:
            return None, "invalidated"
        if d*(_extreme(b,d)-target) >= 0:
            return None, "consumed"
        if d*(b.close-boundary) <= 0:
            continue
        if b.timestamp != bars[-1].timestamp:
            return None, "missed_confirmation"
        plan = TradePlan(signal, b.timestamp+MINUTE, b.close, stop, target, source,
                         f"{invalidation}@{pivot.timestamp.isoformat()}", extension,
                         tuple(bars), tuple(previous) if previous else None)
        if not plan_valid(plan, b.close, settings):
            return None, "insufficient_room"
        return plan, "confirmed"
    return None, "waiting"

def quote_spread(bid, ask):
    return float(Decimal(str(ask))-Decimal(str(bid)))


def reprice_plan(plan, spread, settings):
    """Replay the same first confirmation with current clearance and no new bars."""
    if not plan.confirmation_bars or not plan.prior_levels:
        return None, "missing_confirmation_inputs"
    updated, reason = confirmed_plan(plan.signal, plan.confirmation_bars, plan.prior_levels,
                                     plan.confirmed, spread, settings)
    if updated and (updated.confirmed != plan.confirmed or updated.entry != plan.entry
                    or updated.target != plan.target):
        return None, "changed_confirmation"
    return updated, reason
