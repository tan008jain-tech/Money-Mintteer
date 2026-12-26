# Direct Alpaca paper trading

The paper launcher accepts only the Alpaca paper endpoint. It defaults to an account and SIP connection check. See the [operating instructions](../README.md#52-direct-alpaca-paper-checks).

1. The connection check holds the session lock, checks account restrictions and inventory, reads the broker clock, retrieves five native SPY timeframes and requires a fresh SIP quote.
2. The optional read-only scan calls the production universe filter, daily suitability screen and market scanner. Valid caches can be reused. Whole-share affordability limits candidate selection. Fresh minute bars and SPY determine the shortlist.
3. ICT V106 uses completed market data and derives 15-minute context from five-minute bars. The production imports include backtest_entry_modes.py for sweep and confirmation logic. The read-only scan ends before execution.
4. Explicit session mode uses the original session supervisor. It reconciles inventory and the order journal before discovery. The risk, quote and capacity checks precede marketable limit IOC entries. Filled quantities require verified linked OCO protection.
5. The session monitors orders, stops new entries ahead of the close, requests account-wide cleanup and verifies remaining broker positions and orders. Investigate any incomplete cleanup on Alpaca.

Keep the order journal and session lock on persistent storage. One account must have only one active session. A separate host with its own lock cannot detect another instance. The account-wide cleanup makes a dedicated account essential.
