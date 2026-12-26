# Money Mintter Paper-Readiness Gap Register

## Audit follow-up for b382601

These checks use synthetic bars and broker doubles. The two market-data acceptance steps below remain open.

| Audit items | Corrected behavior | Regression coverage |
|---|---|---|
| A | Subscribe outside the quote lock. Bound waiting and disable an uncertain stream. | test_sip_quote_stream |
| B–D | Reconcile signed inventory before discovery, monitor after cutoff, retry safe reads and reserve time before close. | test_audit_safety, test_session, test_outage, test_pretrade_safety |
| E–F | Check routed OCO status and remaining shares. Separate late reporting, a completed exit and verified symbol cleanup from missing protection. | test_audit_safety, test_ict_production_integration |
| G–J | Check the approach, wick, close, continuity, price path, level direction and US equity dates. Freeze stop padding at displacement. | test_equity_setup_validity, test_ict_adapter |
| K–L | Re-rank after rejection, enforce the decimal R boundary and reject invalid prices and OTC enums. | test_ict_production_integration, test_equity_setup_validity, test_audit_safety |

The one-minute check, overlapping refresh, direction-neutral shortlist and actual protected-position risk calculation need forward measurement. Track scan latency, refusals, fill quality and results by direction. An existing .env with MAX_DEEP_CANDIDATES=5 now limits the shortlist to five. Keep the same log directory on a single machine when resuming a session so the journal can suppress filled sweeps. A fresh installation has no such history.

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
