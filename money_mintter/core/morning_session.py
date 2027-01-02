"""Completed SIP minutes for the paper session. Broker mutations stay in the portfolio manager."""
from dataclasses import replace
from datetime import datetime, timezone
import json
from math import isfinite
import os
from pathlib import Path
from time import monotonic

from money_mintter.core.observation import prepare
from money_mintter.core.panel import MINUTE, SessionBars, observations, read_sip
from money_mintter.core.risk import Capacity, rank_plans, route_cost
from money_mintter.strategy.morning import NY, VERSION, ranked_signals
from money_mintter.strategy.structure import confirmed_plan, quote_spread, tick


def capacity_from_snapshot(manager, settings, equity, power, positions, locked):
    risk = exposure = 0.
    names = set()
    for p in positions:
        symbol = p["symbol"]
        size = p["quantity"]
        signed = size if p["side"]=="BUY" else -size
        verified = manager.verified_positions.get(symbol)
        if not verified or verified[0]!=signed or symbol in names or int(size)!=size:
            return None
        names.add(symbol)
        stop, price = verified[1], p["entry_price"]
        exposure += size*max(price,p["current_price"])
        risk += max(0., signed*(price-stop)) + route_cost(
            settings,size,max(price,stop),settings.max_quote_spread_pct*price)
    # An unmatched working order has no proven maximum exposure.
    if names!=set(locked) or not all(isfinite(v) and v>=0 for v in (risk,exposure,power)):
        return None
    return Capacity(equity,power,exposure,risk,frozenset(names))


class MorningSession:
    def __init__(self, settings, logger, prepared):
        self.settings, self.log = settings, logger
        self.window, self.panel, self.previous, self.metadata = prepared
        self.bars = SessionBars(self.panel)
        self.pending = {}
        self.last = None
        self.seen = set()
        self.file = Path(os.getenv("MM_LOG_DIR","logs")) / f"decisions-{self.window.opening.date()}.jsonl"
        self.file.parent.mkdir(parents=True,exist_ok=True)
        self.grids = set()
        if self.file.exists():
            with self.file.open(encoding="utf8") as f:
                for line in f:
                    event = json.loads(line)
                    if event.get("version")==VERSION and event["event"]=="grid":
                        self.grids.add(datetime.fromisoformat(event["at"]))
                        self.seen.update((self.window.opening.date(),s) for s in event["extremes"])

    @classmethod
    def start(cls, broker, data, settings, logger):
        prepared = prepare(broker,data,settings,os.getenv("MM_CACHE_DIR","data/cache"))
        logger.info("Morning paper panel ready, %s members, %s sector proxies, %s prior sessions",
                    len(prepared[1].members),len(prepared[1].proxies),len(prepared[2]))
        return cls(settings,logger,prepared)

    def record(self, event, at, **values):
        with self.file.open("a",encoding="utf8") as f:
            row = dict(version=VERSION,event=event,at=at.isoformat(),
                       received=datetime.now(timezone.utc).isoformat(),**values)
            f.write(json.dumps(row,allow_nan=False,separators=(",",":"))+"\n")
            f.flush()
            os.fsync(f.fileno())

    def sample(self, data, now, deadline):
        at = now.astimezone(NY).replace(second=0,microsecond=0)
        if at.date()!=self.window.opening.date() or at>=self.window.cutoff:
            self.pending.clear()
            return
        if self.last is not None and at<=self.last:
            return
        for key,signal in self.pending.items():
            if at>=signal.expires:
                self.record("skip",at,key=key,reason="expired")
        self.pending = {k:v for k,v in self.pending.items() if at<v.expires}
        missing = [t for t in replace(self.window,through=at).grid() if t not in self.grids]
        if missing:
            # Include all earlier sampling points when recovering the first extreme.
            series = self.bars.update(data,at,deadline)
            for stamp in missing:
                rows = observations(self.panel,series,stamp)
                if rows and rows[0].spy is None and stamp==at and monotonic()+2<deadline:
                    # One targeted retry when the SPY minute arrived after its batch.
                    spy = read_sip(data,["SPY"],self.window.opening,at,deadline=deadline)
                    series["SPY"] = sorted(spy.get("SPY",()),key=lambda b:b.timestamp)
                    rows = observations(self.panel,series,stamp)
                if not rows or rows[0].spy is None:
                    self.log.warning("Morning %s skipped. Missing market panel or SPY minutes",stamp)
                found = {r.symbol:r for r in rows}
                seen = self.seen.copy()
                signals = ranked_signals(rows,seen,close=self.window.close)
                current = stamp==at and monotonic()<deadline
                self.record("grid",stamp,eligible=len(rows),current=current,
                            reason="no_panel" if not rows else "no_spy" if rows[0].spy is None else
                                   "current" if current else "missed_grid",
                            missing=sorted(set(self.panel.members)-found.keys()),
                            breadth=rows[0].breadth if rows else None,
                            spy=rows[0].spy if rows else None,
                            extremes=sorted(s for _,s in seen-self.seen),
                            predictions=[dict(key=s.key,priority=s.priority,proxy=self.panel.proxies.get(s.symbol),
                                              lead15=found[s.symbol].move15,lead5=found[s.symbol].move5,
                                              proxy_move=found[s.symbol].proxy,vwap=found[s.symbol].vwap_distance,
                                              expires=s.expires.isoformat()) for s in signals])
                self.seen=seen
                self.grids.add(stamp)
                self.log.info("Morning %s coverage=%d/%d predictions=%d current=%s",
                              stamp,len(rows),len(self.panel.members),len(signals),current)
                if current:
                    self.pending.update({s.key:s for s in signals})
        elif self.pending:
            symbols = {s.symbol for s in self.pending.values()}
            start = max(self.window.opening,min(s.at for s in self.pending.values())-MINUTE)
            delta = read_sip(data,symbols,start,at,deadline=deadline)
            for symbol in symbols:
                old = [b for b in self.bars.series[symbol] if b.timestamp<start]
                self.bars.series[symbol] = old+sorted(delta.get(symbol,()),key=lambda b:b.timestamp)
        self.last = at

    def candidates(self, manager, now, deadline):
        at = now.astimezone(NY).replace(second=0,microsecond=0)
        if self.last!=at:
            return []
        ready = []
        for key,sig in list(self.pending.items()):
            if at<=sig.at:
                continue
            sym = sig.symbol
            bars = self.bars.series[sym]
            previous = self.previous.get(sym)
            if not previous or sym not in self.metadata:
                self.record("skip",at,key=key,reason="missing_prior_or_ineligible")
                del self.pending[key]
                continue
            # The narrow-spread probe only locates a confirmation. Actual clearance
            # and trade geometry are recomputed from the SIP quote below.
            plan, reason = confirmed_plan(sig,bars,previous,at,.01,self.settings)
            if reason=="waiting":
                continue
            del self.pending[key]
            if plan is None:
                self.record("skip",at,key=key,reason=reason)
                continue
            if monotonic()>=deadline:
                self.record("skip",at,key=key,reason="late")
                continue
            quote = manager._get_execution_quote(sym,sig.side,plan.entry,self.settings)
            if not quote:
                self.record("skip",at,key=key,reason="quote_unavailable")
                continue
            price,bid,ask=quote
            spread = quote_spread(bid,ask)
            plan, reason = confirmed_plan(sig,bars,previous,at,spread,self.settings)
            if not plan:
                self.record("skip",at,key=key,reason=reason)
                continue
            self.record("confirmation",at,key=key,bid=bid,ask=ask,trigger=plan.entry,
                        stop=plan.stop,target=plan.target,extension=plan.extension,
                        stop_source=plan.invalidation_source,target_source=plan.target_source)
            ready.append((plan,tick(price,sig.sign),spread,ask))
        return ready

    def cycle(self, manager, data, now, capacity, refresh, halted):
        at = now.replace(second=0,microsecond=0)
        result = dict(evaluated=0,signals=0,orders_sent=0)
        if self.last is not None and at<=self.last:
            return result
        started = monotonic()
        deadline = started+min(35 if capacity.occupied else 50, (at+MINUTE-now).total_seconds()-1)
        self.sample(data,now,deadline)
        result.update(evaluated=len(self.panel.members) if at in self.grids else 0,
                      signals=len(self.pending))
        if manager.quote_stream and self.pending:
            try:
                manager.quote_stream.subscribe({s.symbol for s in self.pending.values()})
            except RuntimeError:
                if manager.quote_stream.snapshot_client is None:
                    raise
                self.log.warning("SIP stream unavailable. Checking same-feed snapshots per symbol.")
        items = self.candidates(manager,now,deadline)
        while items and capacity and not halted() and monotonic()<deadline:
            ranked,rejected = rank_plans(items,capacity,self.settings)
            for plan,reason in rejected:
                self.record("skip",at,key=plan.signal.key,reason=reason)
            if not ranked:
                break
            plan, allocation = ranked[0]
            self.record("selected",at,key=plan.signal.key,quantity=allocation.quantity,
                        risk=allocation.capital_at_risk,rank=[p.symbol for p,_ in ranked])
            count = manager.submit_morning(plan,capacity,self.settings,
                                           now+MINUTE*((monotonic()-started)/60))
            result["orders_sent"]+=count
            self.record("outcome",at,key=plan.signal.key,protected=count,
                        state=manager.order_journal.setup_states().get(plan.signal.key,"skipped"))
            items = [x for x in items if x[0] in {p for p,_ in ranked[1:]}]
            if items and not halted() and manager.order_journal_healthy:
                capacity=refresh()
            else:
                break
        return result
