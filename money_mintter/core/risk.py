from __future__ import annotations

from dataclasses import dataclass
from math import floor
from decimal import Decimal


@dataclass(frozen=True, slots=True)
class RiskDecision:
    approved: bool
    quantity: float = 0.0
    capital_at_risk: float = 0.0
    reason: str = ""
    buying_power_required: float = 0.0


class RiskEngine:
    def __init__(
        self,
        risk_per_trade_pct: float = 0.005,
        max_position_pct: float = 0.20,
        max_portfolio_risk_pct: float = 0.02,
        leverage: float = 1.0,
    ) -> None:
        if not 0 < risk_per_trade_pct <= max_portfolio_risk_pct:
            raise ValueError("invalid risk-per-trade setting")
        if not 0 < max_position_pct <= 1:
            raise ValueError("max position percentage must be in (0, 1]")
        self.risk_per_trade_pct = risk_per_trade_pct
        self.max_position_pct = max_position_pct
        self.max_portfolio_risk_pct = max_portfolio_risk_pct
        self.leverage = leverage

    def _size(self, available_capital: float, entry: float, stop: float, open_risk: float, *, side: str, active_candidates_count: int = 5, market_open: bool = True) -> RiskDecision:
        if available_capital <= 0:
            return RiskDecision(False, reason="no available capital")
        if side == "long":
            if not 0 < stop < entry:
                return RiskDecision(False, reason="invalid long stop")
            risk_per_share = entry - stop
        else:
            if not entry < stop:
                return RiskDecision(False, reason="invalid short stop")
            risk_per_share = stop - entry

        risk_budget = available_capital * self.risk_per_trade_pct
        if open_risk + risk_budget > available_capital * self.max_portfolio_risk_pct + 1e-9:
            return RiskDecision(False, reason="portfolio risk limit exceeded")

        effective_max_position_pct = min(
            1.0, self.max_position_pct * (5 / max(1, active_candidates_count))
        )

        leverage = self.leverage if market_open else min(self.leverage, 2.0)
        leveraged_capital = available_capital * leverage

        raw_qty = risk_budget / risk_per_share
        max_qty_by_capital = (leveraged_capital * effective_max_position_pct) / entry
        qty_float = min(raw_qty, max_qty_by_capital)

        if market_open:
            qty = round(qty_float, 4)
            if qty <= 1e-8:
                return RiskDecision(False, reason="size_below_minimum")
        else:
            int_qty = int(floor(qty_float))
            if int_qty <= 0:
                return RiskDecision(False, reason="size_below_minimum")
            qty = float(int_qty)

        return RiskDecision(True, float(qty), qty * risk_per_share, "approved")

    def size_long(self, available_capital: float, entry: float, stop: float, open_risk: float, active_candidates_count: int = 5, market_open: bool = True) -> RiskDecision:
        return self._size(available_capital, entry, stop, open_risk, side="long", active_candidates_count=active_candidates_count, market_open=market_open)

    def size_short(self, available_capital: float, entry: float, stop: float, open_risk: float, active_candidates_count: int = 5, market_open: bool = True) -> RiskDecision:
        return self._size(available_capital, entry, stop, open_risk, side="short", active_candidates_count=active_candidates_count, market_open=market_open)


@dataclass(frozen=True, slots=True)
class Capacity:
    equity: float
    buying_power: float
    exposure: float
    open_risk: float
    occupied: frozenset[str]
    reserved_cash: float = 0.0

    def take(self, symbol, quantity, price, risk, buying_power_required=None):
        """Consume only filled or reserved shares. Rebuild from broker facts on release."""
        from math import isfinite
        if (symbol in self.occupied or not isinstance(quantity, int) or quantity <= 0
                or not isfinite(price) or price <= 0 or not isfinite(risk) or risk < 0):
            raise ValueError("Invalid reservation")
        amount = quantity * price
        charge = amount if buying_power_required is None else buying_power_required
        if not isfinite(charge) or charge + 1e-9 < amount:
            raise ValueError("Invalid buying power reservation")
        return Capacity(self.equity, self.buying_power-charge, self.exposure+amount,
                        self.open_risk+risk, self.occupied | {symbol}, self.reserved_cash)


def downside(signed_quantity, entry, stop, slippage):
    """Do not turn a protected gain into either loss risk or additional credit."""
    return max(0., signed_quantity*(entry-stop)) + abs(signed_quantity)*slippage


def route_cost(settings, qty, exit_price, spread, *, portions=None):
    """Entry at ask/bid already includes the buy/sell spread."""
    if portions is None:
        portions = (qty,)
    if qty <= 0 or any(n <= 0 for n in portions) or sum(portions) != qty:
        raise ValueError("Inconsistent exit sizes")
    fixed, per_share = settings.commission_per_order_usd, settings.commission_per_share_usd
    fees = sum(max(fixed, n*per_share) for n in (qty, *portions))
    return fees + qty*(spread/2 + exit_price*settings.paper_slippage_bps/10000)


def allocate(plan, price, spread, capacity, settings, *, ask=None):
    """Whole shares bounded by cash and risk, independent of empty slot count."""
    from math import isfinite
    from money_mintter.strategy.structure import plan_valid
    c = capacity
    if (not all(isfinite(x) and x >= 0 for x in (price,spread,c.equity,c.buying_power,c.exposure,
                                                   c.open_risk,c.reserved_cash))
            or price < 5 or spread <= 0 or not plan_valid(plan, price, settings)):
        return RiskDecision(False, reason="invalid_price_or_capacity")
    if plan.signal.symbol in c.occupied or len(c.occupied) >= settings.max_open_positions:
        return RiskDecision(False, reason="occupied")
    # Cash exposure and the broker's opening-short buying-power test differ.
    # In a modeled trade the executable short price represents the bid.
    charge = Decimal(str(price))
    if plan.signal.sign < 0:
        if ask is not None and (not isfinite(ask) or ask <= 0):
            return RiskDecision(False, reason="invalid_ask")
        market_ask = Decimal(str(ask)) if ask is not None else charge+Decimal(str(spread))
        charge = max(charge, Decimal("1.03")*market_ask)
    available = Decimal(str(c.buying_power))-Decimal(str(c.reserved_cash))
    power_limit = max(0, int(available // charge))
    cash = c.equity-c.exposure-c.reserved_cash
    nominal = min(cash, c.equity*min(settings.max_position_pct, settings.max_single_position_pct))
    budget = min(c.equity*settings.risk_per_trade_pct,
                 c.equity*settings.max_portfolio_risk_pct-c.open_risk)
    distance = abs(price-plan.stop)
    worst = max(plan.target,plan.stop)
    # Monotone all-in loss, including both minimum commissions.
    lo, hi = 0, max(0, min(power_limit, floor(nominal/price)))
    while lo < hi:
        n = (lo+hi+1)//2
        if n*distance + route_cost(settings,n,worst,spread) <= budget:
            lo = n
        else:
            hi = n-1
    if lo == 0:
        return RiskDecision(False, reason="insufficient_whole_share_budget")
    cost = route_cost(settings,lo,worst,spread)
    if lo*abs(plan.target-price) < settings.min_gross_to_cost_multiple*cost:
        return RiskDecision(False, reason="cost")
    return RiskDecision(True, lo, lo*distance+cost, "approved", float(charge*lo))


def rank_plans(priced, capacity, settings):
    """Return feasible plans and rejected decisions. Re-evaluate after every fill."""
    from money_mintter.core.sectors import exposure_group
    from money_mintter.strategy.morning import Pattern
    ready, rejected = [], []
    for item in priced:
        plan, price, spread = item[:3]
        ask = item[3] if len(item)==4 else None  # Recorded studies model the ask.
        signal = plan.signal
        result = allocate(plan,price,spread,capacity,settings,ask=ask)
        if not result.approved:
            rejected.append((plan,result.reason))
            continue
        q = result.quantity
        net = q*abs(plan.target-price)-route_cost(settings,q,max(plan.target,plan.stop),spread)
        overlap = sum(exposure_group(s)==exposure_group(signal.symbol) for s in capacity.occupied)
        key = (signal.pattern is Pattern.PULLBACK, overlap, -net/result.capital_at_risk,
               -signal.priority, signal.symbol)
        ready.append((key,plan,result))
    return [(plan, decision) for _,plan,decision in sorted(ready,key=lambda x:x[0])], rejected
