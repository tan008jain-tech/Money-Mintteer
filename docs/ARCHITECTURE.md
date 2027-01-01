# Direct Alpaca paper trading

The paper launcher accepts only the Alpaca paper endpoint. It defaults to an account and SIP connection check. See the [operating instructions](../README.md#52-direct-alpaca-paper-checks).

1. The connection check holds the session lock, checks account restrictions and inventory, reads the broker clock, retrieves five native SPY timeframes and requires a fresh SIP quote.
2. The optional read-only scan calls the production universe filter, daily suitability screen and market scanner. Valid caches can be reused. Whole-share affordability limits candidate selection. Fresh minute bars and SPY determine the shortlist.
3. ICT V106 uses completed market data and derives 15-minute context from five-minute bars. The production imports include backtest_entry_modes.py for sweep and confirmation logic. The read-only scan ends before execution.
4. Explicit session mode uses the original session supervisor. It reconciles inventory and the order journal before discovery. The risk, quote and capacity checks precede marketable limit IOC entries. Filled quantities require verified linked OCO protection.
5. The session monitors orders, stops new entries ahead of the close, requests account-wide cleanup and verifies remaining broker positions and orders. Investigate any incomplete cleanup on Alpaca.

Keep the order journal and session lock on persistent storage. One account must have only one active session. A separate host with its own lock cannot detect another instance. The account-wide cleanup makes a dedicated account essential.

## Morning study

The paper-only launcher exposes a separate read-only request through `--observe`. It takes the same session lock, checks the account and uses the exchange calendar. It can reconstruct a morning after the close. A restart rebuilds the first observed extreme from earlier snapshots. It cannot open catch-up trades. Both `--session` and `--scan` still use ICT. No scheduler change activates the study.

1. Freeze 500 symbols by prior-month mean daily dollar volume using the current eligible asset list. Estimate a positive sector ETF return proxy from that month. Read the prior trading day's high and low separately. A cached panel and local log directory persist across runs.
2. Score completed regular-session minutes at 15-minute intervals, from 10:00 through 11:45 New York time. Track breadth using all valid members. Align pullbacks with the market and proxy. Check each stock's first sampled move beyond 2% against SPY, even if that move produces no entry.
3. Record every eligible prediction and a five-slot reference subset. The reference uses the next minute open and a 30-minute reversal or 60-minute pullback horizon. Signed returns are in basis points. Current asset availability and revised historical bars can differ from information available during a session.
4. Independently wait for a confirming close. Freeze invalidation and the nearest usable obstacle. Allow a full minute after confirmation and model entry at the next open plus half the assumed spread in the trade direction. Reject levels crossed in that intervening minute. Apply the stricter of 1.10R and the configured reward floor. The study uses the same unlevered cash, whole-share, cost and risk constraints for each allocation. It holds capacity constant across exit comparisons until the horizon or earlier flatten time.
5. Compare a timed mark, a full first exit and eligible partial exits with unchanged or structurally advanced stops. A split requires two or more shares, another objective and sufficient cost and risk room. A confirmed pivot can first affect a later bar. Compare adverse-first and favorable-first ordering for ambiguous touches. Unknown paths stay unknown.
6. Reports contain estimated dollar values, assumed spreads and current eligibility. They cannot prove contemporaneous availability, borrow, queue priority, slippage, broker continuity or trading profit. Record observed receipts separately in any future forward trial.

The session keeps its single linked exit pair. A partial paper route requires independent evidence of disjoint coverage, cancellation, replacement and restart behavior. The morning writer has no launcher while that work and forward evaluation are open.
