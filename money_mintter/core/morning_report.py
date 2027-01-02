"""Retrospective SIP observation. Records are immutable. This module has no order client."""
from collections import Counter, defaultdict
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from uuid import uuid4

from money_mintter.core.observation import confirmation, decisions
from money_mintter.core.panel import MINUTE
from money_mintter.core.profit_review import compare_exits
from money_mintter.core.risk import Capacity, rank_plans
from money_mintter.strategy.morning import VERSION
from money_mintter.strategy.structure import tick


def _mark(bars, start, minutes, direction, through):
    if start+minutes*MINUTE > through:
        return None
    path = [b for b in bars if start <= b.timestamp < start+minutes*MINUTE]
    if len(path)!=minutes or any(b.timestamp!=start+i*MINUTE or not b.volume>0 for i,b in enumerate(path)):
        return None
    return round(10000*direction*(path[-1].close/path[0].open-1),6)


def build(window, panel, series, previous, metadata, capacity, settings):
    """Choose signals and size by decision time before reading any outcome marks."""
    report = dict(version=VERSION, source="historical_sip_reconstruction", session=str(window.opening.date()),
                  through=window.through.isoformat(), panel_month=str(panel.month), members=len(panel.members),
                  orders_sent=0, actual_fees=None, account_return=None, structure_spread_usd=.02,
                  price_model="next minute open after confirmation plus half assumed spread, rounded outward",
                  occupancy="hold to modeled horizon or earlier flatten, no reinvestment",
                  grid=[], predictions=[])
    queue, traces, marked = defaultdict(list), {}, []
    for at, rows, signals, reference in decisions(window,panel,series):
        sample = next(iter(rows.values()),None)
        report["grid"].append(dict(at=at.isoformat(), valid=len(rows),
                                    missing=sorted(set(panel.members)-rows.keys()),
                                    spy_bp=sample.spy if sample else None,
                                    breadth=sample.breadth if sample else None,
                                    predictions=len(signals), reference=len(reference)))
        for rank,signal in enumerate(signals,1):
            sym, d = signal.symbol,signal.sign
            row = rows[sym]
            trace = dict(id=signal.key, symbol=sym, side=signal.side.value, family=signal.pattern.value,
                         at=at.isoformat(), expires=signal.expires.isoformat(), horizon=signal.horizon,
                         priority=signal.priority, rank=rank, reference=signal.key in reference,
                         proxy=panel.proxies.get(sym), proxy_bp=row.proxy, lead15_bp=row.move15,
                         lead5_bp=row.move5, range_bp=row.span, vwap_bp=row.vwap_distance,
                         spy_bp=row.spy, breadth=row.breadth)
            traces[signal.key] = trace
            report["predictions"].append(trace)
            marked.append(signal)
            bars = series[sym]
            spread = report["structure_spread_usd"]
            plan,reason = confirmation(window,signal,bars,previous.get(sym),spread,settings)
            trace["reason"] = reason
            if not plan:
                continue
            start = plan.confirmed+MINUTE
            trace.update(confirmed=plan.confirmed.isoformat(), trigger=plan.entry, stop=plan.stop,
                         stop_source=plan.invalidation_source, target=plan.target,
                         target_source=plan.target_source, extension=plan.extension)
            if start >= window.through:
                trace["reason"] = "pending"
                continue
            if sym not in metadata or (d<0 and not metadata[sym]["shortable"]):
                trace["reason"] = "current_asset_unavailable"
                continue
            lag = [b for b in bars if plan.confirmed <= b.timestamp <= start]
            if len(lag)!=2 or [b.timestamp for b in lag]!=[plan.confirmed,start] or not lag[0].volume>0:
                trace["reason"] = "entry_gap"
                continue
            if lag[0].low <= min(plan.stop,plan.target) or lag[0].high >= max(plan.stop,plan.target):
                trace["reason"] = "crossed_before_entry"
                continue
            price = tick(lag[1].open+d*spread/2,d)
            trace.update(modeled_price=price, modeled_at=start.isoformat())
            if abs(price/plan.entry-1)>settings.max_execution_price_deviation_pct:
                trace["reason"] = "drift"
                continue
            queue[start].append((plan,price,spread))

    reserved, picked = [], []
    for start,items in sorted(queue.items()):
        free = capacity
        reserved = [r for r in reserved if r[0]>start]
        for _,symbol,q,p,risk,charge in reserved:
            free = free.take(symbol,q,p,risk,charge)
        rank = 0
        while items:
            ready, rejected = rank_plans(items,free,settings)
            for plan,reason in rejected:
                traces[plan.signal.key]["reason"] = reason
            if not ready:
                break
            plan,allocation = ready[0]
            key = plan.signal.key
            trace = traces[key]
            price, spread = trace["modeled_price"],report["structure_spread_usd"]
            end = min(start+plan.signal.horizon*MINUTE,window.flatten)
            budget = min(free.equity*settings.risk_per_trade_pct,
                         free.equity*settings.max_portfolio_risk_pct-free.open_risk)
            q = allocation.quantity
            rank += 1
            trace.update(reason="modeled", shares=q, risk=allocation.capital_at_risk,
                         end=end.isoformat(), allocation_rank=rank)
            picked.append((plan,q,price,spread,budget,start,end))
            hold = (plan.symbol,q,price,allocation.capital_at_risk,allocation.buying_power_required)
            reserved.append((end,*hold))
            free = free.take(*hold)
            items = [item for item in items if item[0]!=plan]

    # Labels are a separate pass. Incomplete paths never become wins, losses or zero returns.
    for signal in marked:
        start = signal.at+MINUTE
        trace = traces[signal.key]
        trace["timed_bp"] = _mark(series[signal.symbol],start,signal.horizon,signal.sign,window.through)
        trace["spy_timed_bp"] = _mark(series.get("SPY",()),start,signal.horizon,signal.sign,window.through)
    for plan,q,price,spread,budget,start,end in picked:
        trace = traces[plan.signal.key]
        trace["comparison"] = (compare_exits(plan,series[plan.symbol],q,price,spread,
                                               settings,budget,start,end) if end<=window.through
                               else {"first":"unknown","reason":"pending"})
    records = report["predictions"]
    report["reasons"] = dict(Counter(t["reason"] for t in records))
    report["first_touch"] = dict(Counter(t["comparison"]["first"] for t in records if "comparison" in t))
    labels = [t["timed_bp"] for t in records if t["reference"]]
    report["direction"] = dict(reference=len(labels), unknown=labels.count(None),
                               positive=sum(x is not None and x>0 for x in labels),
                               flat=sum(x==0 for x in labels),
                               negative=sum(x is not None and x<0 for x in labels))
    return report


def save_report(report, directory):
    root = Path(directory)
    root.mkdir(parents=True,exist_ok=True)
    name = f'morning-{report["session"]}-{uuid4().hex}.json'
    path = root/name
    tmp = root/("."+name+".tmp")
    try:
        with tmp.open("x",encoding="utf8") as f:
            json.dump(report,f,allow_nan=False,separators=(",",":"))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp,path)
    finally:
        tmp.unlink(missing_ok=True)
    return path


def observe(broker, data, settings, capacity, directory, cache):
    from money_mintter.core.observation import collect
    started = datetime.now(timezone.utc)
    try:
        inputs = collect(broker,data,settings,cache)
        received = datetime.now(timezone.utc)
        report = build(*inputs,capacity,settings)
        report.update(started=started.isoformat(), received=received.isoformat())
    except (Exception,KeyboardInterrupt) as exc:
        # Keep exception payloads and client details out of shared evidence.
        path = save_report(dict(session="incomplete",version=VERSION,started=started.isoformat(),
                                failure=type(exc).__name__,orders_sent=0),directory)
        print(f"Observation incomplete. Diagnostic saved to {path}")
        raise
    path = save_report(report,directory)
    print(f"US session {report['session']} through {report['through']}. "
          f"{len(report['grid'])} snapshots, {len(report['predictions'])} predictions, "
          f"{report['reasons'].get('modeled',0)} modeled entries. No orders sent.")
    print(f"Read-only study saved to {path}")
    if not report["grid"] or any(not r["valid"] or r["spy_bp"] is None for r in report["grid"]):
        print("Incomplete SIP coverage. Review the missing snapshots before interpreting signals.")
        return 1
    return 0
