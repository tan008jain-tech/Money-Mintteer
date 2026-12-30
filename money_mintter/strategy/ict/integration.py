from __future__ import annotations

import threading
from decimal import Decimal
from dataclasses import dataclass, field
from datetime import datetime, date as dt_date, timezone
from math import isfinite
from typing import Any, Sequence
from zoneinfo import ZoneInfo

from money_mintter.domain import Side
from money_mintter.strategy.candles import Candle
from money_mintter.strategy.ict.adapter import (
    adapt_market_data, dt_to_ns,
    bar_trading_date,
    ICTAdapterResult,
    ICTAcquisitionResult,
    _previous_session_higher_timeframe_levels,
)
from money_mintter.strategy.ict.v106_dynamic_rr_zone_entry import generate_all, get_liquidity_levels, _G, INST
from money_mintter.strategy.ict.backtest_entry_modes import gen_sweep_entries_enriched, apply_entry_mode, MODE_CLOSE_ENTRY
from money_mintter.strategy.ict.validity import still_actionable, remaining_levels
from money_mintter.strategy.ict.v106_dynamic_rr_zone_entry import level_side
from money_mintter.strategy.ict.thresholds import derive_equity_ict_thresholds
import money_mintter.strategy.ict.backtest_entry_modes as bem


@dataclass(frozen=True, slots=True)
class DiagnosticICTSignal:
    """Diagnostic-only ICT signal. Never executable as TradeSignal."""
    symbol: str
    date: dt_date
    side: str
    timestamp_ns: int
    entry_price: float
    stop_loss: float
    risk: float
    score: int
    zone_type: str
    rejection: bool
    hour: int
    cisd_passed: bool
    structure_15m_passed: bool
    sweep_15m: bool
    is_diagnostic: bool = field(default=True, metadata={"description": "Diagnostic only, non-executable"})


# Using RLock to support safe re-entrant wrapper calls.
# Note: This lock only protects calls made through run_ict_integration().
# Direct external calls to the underlying original strategy bypass this lock;
# universal thread safety is not claimed.
_ICT_LOCK = threading.RLock()

# Production ICT close-entry instructions expire five minutes after confirmation.
MAX_ICT_SIGNAL_AGE_SECONDS = 300.0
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


def select_opposing_liquidity_target(
    liq_levels: Sequence[tuple[float, str]],
    side: str,
    entry_price: float,
    stop_price: float,
    minimum_reward_risk: float = MIN_LIQUIDITY_TARGET_REWARD_RISK,
) -> tuple[float, str, float] | None:
    """Select the nearest opposing liquidity level and enforce structural RR.

    Longs target the nearest valid level strictly above entry; shorts target
    the nearest valid level strictly below entry. We do not skip a nearer
    opposing liquidity level to reach a more distant one: it is the first
    meaningful draw on liquidity and therefore the natural target. If it
    cannot offer the minimum reward/risk, the setup is rejected.
    """
    values = (entry_price, stop_price, minimum_reward_risk)
    if any(not isfinite(value) for value in values):
        return None
    if minimum_reward_risk <= 0:
        return None

    if side in {"bull", "buy", "long"}:
        if not stop_price < entry_price:
            return None
        risk = entry_price - stop_price
        candidates = []
        for item in liq_levels:
            try:
                price, tag = item
                price = float(price)
            except (TypeError, ValueError):
                continue
            if isfinite(price) and price > entry_price and level_side(tag) != "low":
                candidates.append((price, str(tag)))
        target = min(candidates, key=lambda item: item[0]) if candidates else None
        if target is None:
            return None
        reward = target[0] - entry_price
    elif side in {"bear", "sell", "short"}:
        if not entry_price < stop_price:
            return None
        risk = stop_price - entry_price
        candidates = []
        for item in liq_levels:
            try:
                price, tag = item
                price = float(price)
            except (TypeError, ValueError):
                continue
            if isfinite(price) and 0 < price < entry_price and level_side(tag) != "high":
                candidates.append((price, str(tag)))
        target = max(candidates, key=lambda item: item[0]) if candidates else None
        if target is None:
            return None
        reward = entry_price - target[0]
    else:
        return None

    if not isfinite(risk) or risk <= 0 or not isfinite(reward) or reward <= 0:
        return None
    if not clears_reward_floor(entry_price, stop_price, target[0], minimum_reward_risk):
        return None
    ep = Decimal(str(entry_price))
    reward_risk = float(abs(Decimal(str(target[0])) - ep) / abs(ep - Decimal(str(stop_price))))
    if not isfinite(reward_risk):
        return None
    return target[0], target[1], reward_risk


def run_ict_integration(
    acquisition_result: ICTAcquisitionResult,
    as_of: datetime,
    evaluation_dates: Sequence[dt_date],
) -> tuple[ICTAdapterResult, tuple[DiagnosticICTSignal, ...]]:
    """
    Run single-symbol ICT integration in a strictly controlled, thread-safe (via RLock),
    state-isolated manner. Produces diagnostic-only signals.
    Consumes validated single-feed ICTAcquisitionResult for diagnostic analysis.
    """
    adapter_result = adapt_market_data(
        acquisition_result=acquisition_result,
        as_of=as_of,
    )

    with _ICT_LOCK:
        prev_nq = _G.get("NQ", None)
        has_prev_nq = "NQ" in _G

        # Correct original _G tuple structure:
        # Index 0: tp_ (tick prices) -> None (tick simulation not invoked)
        # Index 1: tt_ (tick timestamps) -> None (tick simulation not invoked)
        # Index 2: candle dictionary {"1m": ..., "5m": ..., "15m": ...}
        # Index 3: dr5
        # Index 4: auxiliary data -> None
        # Index 5: all_dates
        # Index 6: auxiliary data -> None
        # Index 7: dr15
        mock_nq_data = (
            None,
            None,
            {
                "1m": adapter_result.b1,
                "5m": adapter_result.b5,
                "15m": adapter_result.b15,
            },
            adapter_result.dr5,
            None,
            adapter_result.all_dates,
            None,
            adapter_result.dr15,
        )

        _G["NQ"] = mock_nq_data

        try:
            raw_signals = generate_all(set(evaluation_dates))
        finally:
            if has_prev_nq:
                _G["NQ"] = prev_nq
            else:
                _G.pop("NQ", None)

    diagnostic_signals = []
    for sig in raw_signals:
        diagnostic_signals.append(
            DiagnosticICTSignal(
                symbol=acquisition_result.symbol,
                date=sig["date"],
                side=sig["side"],
                timestamp_ns=sig["t"],
                entry_price=sig["e"],
                stop_loss=sig["sp"],
                risk=sig["risk"],
                score=sig["score"],
                zone_type=sig["zt"],
                rejection=sig["rej"],
                hour=sig["hour"],
                cisd_passed=sig["cisd"],
                structure_15m_passed=sig["struct_15m"],
                sweep_15m=sig["sw15"],
                is_diagnostic=True,
            )
        )

    return adapter_result, tuple(diagnostic_signals)


@dataclass
class ICTDeduplicationTracker:
    """Persistent per-symbol deduplication and execution lifecycle tracker."""
    generated_timestamps: set[tuple[str, int]] = field(default_factory=set)
    executed_zones: set[tuple[str, str, str, float, float]] = field(default_factory=set)
    pending_symbols: set[str] = field(default_factory=set)
    pending_zones: set[tuple[str, str, str, float, float]] = field(default_factory=set)

    def is_generated(self, symbol: str, raw_ns: int) -> bool:
        return (symbol, raw_ns) in self.generated_timestamps

    def mark_generated(self, symbol: str, raw_ns: int) -> None:
        self.generated_timestamps.add((symbol, raw_ns))

    def is_executed(self, symbol: str, side: str, zone_type: str, zone_top: float, zone_bot: float) -> bool:
        zone_key = (symbol, side, zone_type, round(zone_top, 4), round(zone_bot, 4))
        return zone_key in self.executed_zones

    def mark_executed(self, symbol: str, side: str, zone_type: str, zone_top: float, zone_bot: float) -> None:
        zone_key = (symbol, side, zone_type, round(zone_top, 4), round(zone_bot, 4))
        self.executed_zones.add(zone_key)
        self.clear_pending(symbol, side, zone_type, zone_top, zone_bot)

    def is_pending(self, symbol: str, side: str, zone_type: str, zone_top: float, zone_bot: float) -> bool:
        zone_key = (symbol, side, zone_type, round(zone_top, 4), round(zone_bot, 4))
        norm_sym = symbol.upper().replace("-", "").replace("/", "").strip()
        return norm_sym in self.pending_symbols or zone_key in self.pending_zones

    def mark_pending(self, symbol: str, side: str, zone_type: str, zone_top: float, zone_bot: float) -> None:
        zone_key = (symbol, side, zone_type, round(zone_top, 4), round(zone_bot, 4))
        norm_sym = symbol.upper().replace("-", "").replace("/", "").strip()
        self.pending_symbols.add(norm_sym)
        self.pending_zones.add(zone_key)

    def clear_pending(self, symbol: str, side: str, zone_type: str, zone_top: float, zone_bot: float) -> None:
        zone_key = (symbol, side, zone_type, round(zone_top, 4), round(zone_bot, 4))
        norm_sym = symbol.upper().replace("-", "").replace("/", "").strip()
        self.pending_symbols.discard(norm_sym)
        self.pending_zones.discard(zone_key)

    def resolve_pending_to_executed_for_symbol(self, symbol: str) -> None:
        norm_sym = symbol.upper().replace("-", "").replace("/", "").strip()
        self.pending_symbols.discard(norm_sym)
        to_move = [z for z in self.pending_zones if z[0].upper().replace("-", "").replace("/", "").strip() == norm_sym]
        for z in to_move:
            self.pending_zones.discard(z)
            self.executed_zones.add(z)


@dataclass(frozen=True, slots=True)
class ICTExecutionInstruction:
    """Executable production ICT trading instruction."""
    symbol: str
    side: Side
    entry_price: float
    stop_price: float
    target_price: float
    risk_pts: float
    timestamp: datetime
    timestamp_ns: int
    zone_type: str
    score: int
    zone_top: float
    zone_bot: float
    reason: str
    target_source: str = ""
    reward_risk: float = 0.0
    is_diagnostic: bool = field(default=False)
    layer4_score: float = 0.0
    sweep_ns: int = 0
    checked_through: datetime | None = None
    confirmations: tuple[str, ...] = ()
    context: tuple[tuple[str, float], ...] = ()


class InsufficientBarHistory(ValueError):
    """Valid streams that have not reached the minimum ATR sample count."""


def generate_production_ict_signals(
    acquisition_result: ICTAcquisitionResult,
    as_of: datetime,
    evaluation_dates: Sequence[dt_date] | None = None,
    dedup_tracker: ICTDeduplicationTracker | None = None,
    _allow_historical_evaluation: bool = False,
    diagnostics: dict | None = None,
    layer4_score: float = 0.0,
) -> tuple[ICTAdapterResult, tuple[ICTExecutionInstruction, ...]]:
    """
    Run production ICT signal generation bridge:
    - Adapts SIP market data with lookahead protection.
    - Resolves current session using bar_trading_date semantics (fails closed if unresolvable in production; historical evaluation restricted to testing via evaluation_dates and _allow_historical_evaluation).
    - Computes liquidity levels using get_liquidity_levels().
    - Calls gen_sweep_entries_enriched() ONCE per session with b5[:de5] boundary.
    - Applies MODE_CLOSE_ENTRY with zero slip (0.0) and infinite max risk (inf) without mutating globals.
    - Enforces IFVG time restriction (skip before 9:00 CT) based on final signal time.
    - Enforces production signal freshness and selects the nearest remaining opposing liquidity objective.
    - Enforces persistent timestamp and zone lifecycle deduplication via dedup_tracker (distinguishing discovery/generation from execution).
    """
    if as_of.tzinfo is None or as_of.utcoffset() is None:
        raise ValueError("Production ICT requires a timezone-aware evaluation timestamp.")

    acquisition_feed = str(
        getattr(acquisition_result.feed, "value", acquisition_result.feed)
    ).strip().lower()
    if acquisition_feed != "sip":
        raise ValueError(
            "Production ICT requires SIP acquisition data; "
            f"received feed={acquisition_feed!r}."
        )

    adapter_result = adapt_market_data(
        acquisition_result=acquisition_result,
        as_of=as_of,
    )

    if dedup_tracker is None:
        dedup_tracker = ICTDeduplicationTracker()

    if evaluation_dates is not None:
        if not _allow_historical_evaluation:
            raise ValueError("Historical multi-date evaluation via evaluation_dates is restricted to testing-only and cannot be used in production.")
        target_dates = [d for d in evaluation_dates if d in adapter_result.dr5]
    else:
        # Production: resolve and process only the current ICT strategy session using upstream trading-date semantics
        chicago_now = as_of.astimezone(ZoneInfo("America/Chicago"))
        curr_date = bar_trading_date(chicago_now)
        if curr_date not in adapter_result.dr5:
            raise ValueError(f"Current session date {curr_date} cannot be resolved or validated in adapter data. Failing closed.")
        target_dates = [curr_date]

    threshold_profile = derive_equity_ict_thresholds(
        adapter_result.b1,
        adapter_result.b5,
    )
    if threshold_profile is None and not _allow_historical_evaluation:
        too_short = min(len(adapter_result.b1), len(adapter_result.b5)) < 15
        error_type = InsufficientBarHistory if too_short else ValueError
        raise error_type(
            "Production ICT requires at least 15 valid completed 1m and 5m bars "
            f"(1m={len(adapter_result.b1)}, 5m={len(adapter_result.b5)}, "
            f"{'short history' if too_short else 'invalid prices or flat ATR window'}) "
            "to derive equity-normalised thresholds."
        )

    instructions: list[ICTExecutionInstruction] = []
    symbol = acquisition_result.symbol
    try:
        layer4_priority_score = float(layer4_score)
    except (TypeError, ValueError):
        layer4_priority_score = 0.0
    if not isfinite(layer4_priority_score):
        layer4_priority_score = 0.0
    layer4_priority_score = min(1.0, max(0.0, layer4_priority_score))
    raw_entries_count = 0
    entry_mode_passes_count = 0
    expired_signal_count = 0
    future_signal_count = 0
    liquidity_target_rejections_count = 0
    liquidity_targets_selected_count = 0
    invalidated = 0

    htf_levels: list[tuple[float, str]] = []
    with _ICT_LOCK:
        for d in target_dates:
            if d not in adapter_result.dr5:
                continue
            ds5, de5 = adapter_result.dr5[d]
            # Setup detection and displacement are based on completed 5m bars.
            # The 1m close below remains the post-setup entry/timing reference;
            # it does not replace the completed 5m setup-confirmation boundary.
            liq = get_liquidity_levels(
                adapter_result.b5,
                adapter_result.dr5,
                d,
                adapter_result.all_dates,
                dedup_distance=(
                    2.0 if threshold_profile is None
                    else threshold_profile.level_dedup_distance
                ),
                minimum_htf_fvg_gap=(
                    2.0 if threshold_profile is None
                    else threshold_profile.minimum_htf_fvg_gap
                ),
            )
            htf_levels = _previous_session_higher_timeframe_levels(adapter_result, d)
            if htf_levels:
                liq = sorted([*liq, *htf_levels], key=lambda level: level[0])

            # Reproduce upstream production data boundary b5[:de5]
            raw_entries = gen_sweep_entries_enriched(
                adapter_result.b5[:de5],
                adapter_result.b1,
                ds5,
                de5,
                d,
                liq,
                thresholds=threshold_profile,
                slip=0.0,
                max_risk=float("inf"),
            )
            raw_entries_count += len(raw_entries)

            # Sort entries using original upstream ordering: (ns, zone priority) with IFVG priority over displacement Fvg
            sorted_entries = sorted(
                raw_entries,
                key=lambda x: (x["ns"], -{"ifvg": 2, "disp_fvg": 1}.get(x["zt"], 0))
            )

            for raw in sorted_entries:
                raw_ns = raw["ns"]
                zone_type = raw["zt"]
                side_str = raw["side"]  # "bull" or "bear"

                sig = apply_entry_mode(
                    raw,
                    MODE_CLOSE_ENTRY,
                    adapter_result.b1,
                    adapter_result.b5[:de5],
                    ds5,
                    liq,
                    adapter_result.dr15,
                    adapter_result.b15,
                    d,
                    slip=0.0,
                    max_risk=float("inf"),
                    thresholds=threshold_profile,
                )
                if sig is None:
                    continue
                entry_mode_passes_count += 1

                # The entry-mode timestamp is the completed 1m confirmation time.
                sig_time = sig.get("time")
                if (
                    not isinstance(sig_time, datetime)
                    or sig_time.tzinfo is None
                    or sig_time.utcoffset() is None
                ):
                    continue

                # Historical evaluation is test-only. The live production path must
                # never turn an old same-session confirmation into a new market order.
                if not _allow_historical_evaluation:
                    signal_age_seconds = (
                        as_of.astimezone(timezone.utc)
                        - sig_time.astimezone(timezone.utc)
                    ).total_seconds()
                    if signal_age_seconds < 0:
                        future_signal_count += 1
                        continue
                    if signal_age_seconds >= MAX_ICT_SIGNAL_AGE_SECONDS:
                        expired_signal_count += 1
                        continue

                if zone_type == "ifvg" and (sig_time.hour < 9 or (sig_time.hour == 9 and sig_time.minute < 0)):
                    continue

                zone_top = sig["zone_top"]
                zone_bot = sig["zone_bot"]

                sweep_ns = adapter_result.b5[raw["sw_bar"]]["time_ns"] if "sw_bar" in raw else 0
                zone_key = f"{zone_type}:{sweep_ns}" if sweep_ns else zone_type
                if dedup_tracker.is_executed(symbol, side_str, zone_key, zone_top, zone_bot):
                    continue

                if side_str == "bull":
                    side = Side.BUY
                    direction = 1.0
                else:
                    side = Side.SELL
                    direction = -1.0

                risk_pts = sig["risk_pts"]
                entry_price = sig["entry"]
                stop_price = sig["stop"]
                objectives = remaining_levels(adapter_result, d, liq, dt_to_ns(sig_time))
                target_selection = select_opposing_liquidity_target(
                    objectives,
                    side_str,
                    entry_price,
                    stop_price,
                )
                if target_selection is None:
                    liquidity_target_rejections_count += 1
                    continue
                target_price, target_source, reward_risk = target_selection
                if not _allow_historical_evaluation and not still_actionable(
                        adapter_result, raw, dt_to_ns(sig_time), dt_to_ns(as_of), stop_price, target_price):
                    invalidated += 1
                    continue
                liquidity_targets_selected_count += 1

                instructions.append(
                    ICTExecutionInstruction(
                        symbol=symbol,
                        side=side,
                        entry_price=entry_price,
                        stop_price=stop_price,
                        target_price=target_price,
                        risk_pts=risk_pts,
                        timestamp=sig_time,
                        timestamp_ns=raw_ns,
                        zone_type=zone_type,
                        score=sig["score"],
                        confirmations=tuple(k for k in ("rej", "cisd", "sweep", "struct", "sw15")
                                            if sig.get("has_" + k)),
                        zone_top=zone_top,
                        zone_bot=zone_bot,
                        reason=f"ict_{zone_type}_liquidity_target_{target_source}",
                        target_source=target_source,
                        reward_risk=reward_risk,
                        is_diagnostic=False,
                        layer4_score=layer4_priority_score,
                        sweep_ns=sweep_ns,
                        checked_through=as_of.replace(second=0, microsecond=0),
                    )
                )

    if diagnostics is not None:
        diagnostics["equity_threshold_profile"] = (
            None if threshold_profile is None else threshold_profile.as_dict()
        )
        diagnostics["higher_timeframes_available"] = adapter_result.higher_timeframes_available
        diagnostics["higher_timeframe_daily_bars"] = len(adapter_result.daily)
        diagnostics["higher_timeframe_4h_bars"] = len(adapter_result.four_hour)
        diagnostics["higher_timeframe_1h_bars"] = len(adapter_result.one_hour)
        diagnostics["higher_timeframe_liquidity_levels"] = len(htf_levels) if target_dates else 0
        diagnostics["raw_entries_count"] = raw_entries_count
        diagnostics["entry_mode_passes_count"] = entry_mode_passes_count
        diagnostics["invalidated_or_gapped"] = invalidated
        diagnostics["expired_signal_count"] = expired_signal_count
        diagnostics["future_signal_count"] = future_signal_count
        diagnostics["liquidity_target_rejections_count"] = liquidity_target_rejections_count
        diagnostics["liquidity_targets_selected_count"] = liquidity_targets_selected_count

    return adapter_result, tuple(instructions)
