# Money Mintter Paper-Readiness Gap Register

Baseline reviewed: ict-rebuild at f7e1431e336e07db309851ba0413ee48539f85af (10 December 2026).

This register separates source-code defects, implementation improvements, and acceptance tests that require real SIP/broker evidence. It is the working checklist for the current SIP-only US-equities / ICT V106 paper-readiness effort.

## Implemented in this change

### 1. OCO protection verification

**Verified gap:** the prior implementation treated an OCO response as confirmed when it reported order class OCO and at least two nested legs. It did not inspect the protective child fields.

**Correction:** verify the Alpaca OCO take-profit parent and its single linked stop-loss child. Require matching symbol, closing side, filled quantity, expected TP/SL prices, DAY time-in-force, parent/child roles, and shared group ID before recording the position as protected. If the immediate response is incomplete, fetch the nested response once and verify again. A mismatch is not reported as protection success.

The Alpaca SDK minimum is set to 0.45.0 so the Order model exposes the group_id/group_role fields used for this linkage check.

### 2. Cross-symbol trade-slot priority

**Verified behaviour gap:** Layer 4 ranked stocks using live market data, but the execution allocator preserved that stock order even when another selected symbol produced a stronger ICT setup.

**Correction:** keep each symbol's instructions newest-first, then rank symbol groups by ICT confluence score first and Layer 4 candidate score second. Stable ties retain the original Layer 4 order. R:R is not used to manufacture targets or to overrule the two strategy scores.

## Agreed RR policy

- Keep the nearest meaningful opposing-liquidity level as the target.
- Keep the structural invalidation level as the stop.
- Do not replace those levels with fixed 1.3R / 1.5R / 1.7R / 2.0R targets based on confluence score.
- Keep actual R:R as a measured property of the selected liquidity target.
- Keep the existing 1.10R ICT admission floor provisionally for the first controlled paper execution test. It is currently applied at signal generation and rechecked against the executable quote and actual fill.
- Do not change that floor until a production-ICT out-of-sample study compares it against alternatives, including no fixed R:R floor, with realistic costs. This is a provisional test policy, not a claim that 1.10R is statistically optimal.

## Still open: historical validation

**Status:** not complete; this is an acceptance deliverable, not a confirmed runtime defect.

The existing generic walk-forward validator is coupled to the legacy LiquiditySweepReversalStrategy backtester. It does not produce a causal out-of-sample report for the production ICT V106 pipeline.

Required evidence:
- Replay the production ICT signal-generation path over chronological SIP history, with completed-bar boundaries and no lookahead.
- Test on unseen chronological windows, not the same data used to choose thresholds.
- Model next-available execution, spread, slippage, commissions, partial fills conservatively, stop/target same-bar ambiguity, and end-of-day exits.
- Report trade count, win rate, expectancy, profit factor, drawdown, net returns, average win/loss, R distribution, costs, slippage assumptions, symbol/sector/regime breakdown, and sample coverage.
- Compare the provisional 1.10R floor with alternatives without tuning on the held-out windows.
- Do not call the strategy validated until the actual production ICT pipeline has a reproducible report.

## Still open: SIP-to-Alpaca paper end-to-end acceptance

**Status:** requires the connected Alpaca account and a controlled US market session; GitHub CI cannot prove this.

Acceptance sequence:
1. Confirm the account is entitled to SIP historical and real-time equity data.
2. Confirm production bars and quotes carry SIP provenance and pass freshness checks.
3. Generate a current, non-expired ICT instruction from the selected universe.
4. Submit one marketable-limit IOC entry and observe the broker-confirmed fill quantity and average price.
5. Confirm the OCO parent and stop-loss child on Alpaca have the correct group ID, symbol, side, quantity, TP/SL prices, and live statuses.
6. Observe an exit, reconcile fills/fees/order journal, and confirm the account returns flat with no orphaned orders.

A passing CI suite, a generated signal, or a broker acknowledgement alone does not satisfy this acceptance test.

## Deliberately not changed

- The 5M setup confirmation / 1M execution split was verified in the production path and its tests; no change is needed.
- Higher-timeframe context and emergency flatten/reconciliation were rechecked; no new defect was established.
- Live trading mode is intentionally supported by the current configuration. It is not being reclassified as a source defect or forcibly disabled in this change. Paper mode remains the default.
- Observer and Money Scrapper work are outside this checklist.
- The locked strategy contract remains unchanged. The provisional 1.10R paper-test gate is recorded here as an explicit temporary policy pending validation.

