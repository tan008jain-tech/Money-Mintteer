"""Point-in-time checks for equity setup data and remaining liquidity."""
from bisect import bisect_left
from .v106_dynamic_rr_zone_entry import NS_MIN, level_side


def intact_path(series, start, end, minutes):
    """Every expected opening timestamp in [start, end) must be present."""
    step = NS_MIN * minutes
    first = bisect_left(series, start, key=lambda bar: bar["time_ns"])
    count = (end - start) // step
    return count >= 0 and first + count <= len(series) and all(
        series[first + offset]["time_ns"] == start + offset * step
        for offset in range(count)
    )


def still_actionable(data, raw, entry_ns, as_of_ns, stop, target):
    """Require uninterrupted formation and reject either price boundary touched since confirmation."""
    if "sw_bar" in raw:
        index = raw["sw_bar"]
        start = data.b5[index]["time_ns"]
        if raw["zt"] == "disp_fvg" and index and data.b5[index-1]["date"] == data.b5[index]["date"]:
            start -= 5 * NS_MIN
        if (start >= entry_ns or not intact_path(data.b5, start, as_of_ns, 5)
                or not intact_path(data.b1, start, as_of_ns, 1)):
            return False
    if raw.get("zt") == "disp_fvg" and "sw_bar" in raw:
        # A confirmation is no longer executable once a later completed
        # five-minute bar closes through the far side of its original gap.
        step = 5 * NS_MIN
        first = bisect_left(data.b5, entry_ns - step, key=lambda b: b["time_ns"])
        for bar in data.b5[first:]:
            if bar["time_ns"] + step > as_of_ns:
                break
            if (bar["close"] < raw["zone_bot"] if raw["side"] == "bull"
                    else bar["close"] > raw["zone_top"]):
                return False
    low, high = sorted((stop, target))
    first = bisect_left(data.b1, entry_ns, key=lambda b: b["time_ns"])
    for bar in data.b1[first:]:
        if bar["time_ns"] + NS_MIN > as_of_ns:
            break
        if bar["low"] <= low or bar["high"] >= high:
            return False
    return True


def remaining_levels(data, day, levels, confirmed_ns):
    """Use only untouched objectives, adding confirmed intraday 15m and 1h pivots."""
    first = bisect_left(data.b1, confirmed_ns - 24 * 60 * NS_MIN, key=lambda b: b["time_ns"])
    session = [b for b in data.b1[first:] if b["date"] == day
               and b["time_ns"] + NS_MIN <= confirmed_ns and 510 <= b["hour"] * 60 + b["minute"] < 900]
    candidates = [(price, tag, 0) for price, tag in levels]
    for bars, minutes, label in ((data.b15, 15, "15m"), (data.one_hour, 60, "1h")):
        step = minutes * NS_MIN
        complete = [b for b in bars if b["date"] == day and b["time_ns"] + step <= confirmed_ns
                    and 510 <= b["hour"] * 60 + b["minute"] < 900]
        for left, mid, right in zip(complete, complete[1:], complete[2:]):
            if mid["time_ns"] - left["time_ns"] != step or right["time_ns"] - mid["time_ns"] != step:
                continue
            formed = right["time_ns"] + step
            if mid["high"] > max(left["high"], right["high"]):
                candidates.append((mid["high"], label + "_swing_high", formed))
            if mid["low"] < min(left["low"], right["low"]):
                candidates.append((mid["low"], label + "_swing_low", formed))

    available = []
    for price, tag, formed in candidates:
        side = level_side(tag)
        if side and any(b["time_ns"] >= formed and (
                b["high"] >= price if side == "high" else b["low"] <= price) for b in session):
            continue
        available.append((price, tag))
    return available
