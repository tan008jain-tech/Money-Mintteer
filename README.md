# Money Mintter

Money Mintter is an event-driven US-equities market-scanning and Alpaca trading system with explicit **paper** and **live** account modes. The current production path uses the ICT V106 strategy integration, a layered universe-selection pipeline, whole-share IOC entries followed by verified OCO exits, and session-level reconciliation.

The default Git branch is **`ict-rebuild`**. A normal clone therefore checks out the current working line:

~~~powershell
git clone https://github.com/tan008jain-tech/Money-Mintteer.git
cd Money-Mintteer
git branch --show-current
~~~

The last command should print `ict-rebuild`.

> **Trading and account-safety notice:** paper mode is the default. Live trading requires explicitly setting `MM_TRADING_MODE=live` and supplying matching live Alpaca credentials and endpoint. Live mode sends orders using real brokerage capital. This software is experimental; tests and paper results do not establish that a strategy is profitable or suitable for live capital.

---

## 1. Current production architecture

The production session follows this path:

~~~text
Alpaca US-equity asset discovery
        |
        v
Layer 1: structural eligibility and universe-health checks
        |
        v
Layer 2: daily suitability using historical bars
        |
        v
Validated daily pool (up to 50 symbols by default)
        |
        v
Layer 4: intraday movement/activity ranking (5 by default, up to 8)
        |
        v
ICT V106 acquisition, adapter and signal generation
        |
        v
Signal validation and execution-safety checks
        |
        v
Whole-share IOC entry, then OCO exits sized to the fill
        |
        v
Order journal, broker reconciliation and session summary
~~~

### Universe selection

- **Layer 1** discovers active US-equity assets and applies structural eligibility rules. The live universe must meet `MIN_UNIVERSE_HEALTH` (default 50). A persisted Layer 1 cache is accepted only within `MAX_UNIVERSE_CACHE_AGE_HOURS` (default 24 hours).
- **Layer 2** evaluates daily-bar suitability and returns a qualified pool up to `MAX_DAILY_POOL_SIZE` (default 50). It does not pad the pool to reach the limit. Cache compatibility includes the current universe, screening configuration and feed policy.
- **Layer 3 market-cap filtering is not currently part of the active production path.**
- **Layer 4** ranks the Layer 2 pool using a provisional weighted score: activity (30%), SPY relative strength (15%), sector-ETF relative strength (10%), distance from current-session VWAP (30%), and ATR-normalised movement (15%). It ranks the magnitude of moves relative to benchmarks in both directions and keeps the signed values for diagnostics. It filters for whole-share affordability before shortlisting up to MAX_DEEP_CANDIDATES (default five, ceiling eight). Relative-strength comparisons use aligned completed SIP 1-minute bars; a missing/stale SPY benchmark blocks new candidate selection. A missing sector mapping or sector benchmark is recorded and receives a neutral sector score rather than silently using another sector. The curated mappings are maintained in `money_mintter/core/sectors.py`. These weights are research starting points, not validated optimal values.
- Existing positions and broker-open orders are accounted for separately from new-entry candidates.

Before new entries, the bot compares signed broker inventory with the order journal and checks the linked exits. Missing protection can trigger **account-wide liquidation**. Use a dedicated account. Start with a flat account and zero open orders on a fresh device.

The eight-symbol Layer 4 selection cap is **not** the portfolio position limit. `MAX_OPEN_POSITIONS` defaults to five. Existing positions, open broker orders and uncertain pending submissions consume execution capacity.

### ICT V106 integration

The production scanner acquires SIP 1-minute, 5-minute, 1-hour, 4-hour and Daily bars for selected symbols through Alpaca. The ICT adapter validates and orders all five native streams, rejects failed required higher-timeframe acquisition, and removes candles whose full interval has not closed at the evaluation timestamp. It derives 15-minute candles only from three aligned completed 5-minute candles. Prior sessions supply Daily/4H/1H references. The current session contributes confirmed 15m and 1h swing targets only after the confirming candle closes. Targets must be on the opposing side and still available. The bot rejects gaps in the setup and checks for a stop or target touch through the latest completed minute before entry. Completed 5-minute sweep/displacement data confirms the setup, while 1-minute post-confirmation price action supplies entry timing and the close-entry reference. The production signal path is implemented under:

- `money_mintter/strategy/ict/v106_dynamic_rr_zone_entry.py`
- `money_mintter/strategy/ict/adapter.py`
- `money_mintter/strategy/ict/acquisition.py`
- `money_mintter/strategy/ict/integration.py`

On cold start and hourly refresh, the production scanner requests approximately 30 calendar days of 1-minute, 5-minute, 1-hour, 4-hour and Daily data for ICT evaluation. Between refreshes, the scanner replaces an overlapping 15-minute window of 1m and 5m history. A failed incremental request blocks that symbol. The required 1H/4H/Daily hierarchy must be complete; a failed or empty required stream rejects that symbol's ICT analysis. Data availability and history limits depend on the Alpaca account and selected feed.

The ICT strategy is the signal-generation component. The surrounding Money Mintter code handles data acquisition, adaptation, signal lifecycle/deduplication, portfolio constraints, broker interaction and operational safety. Production ICT targets now use the nearest opposing liquidity level from the validated same-session/prior-session map; a setup is rejected when that first opposing level cannot deliver at least 1.10R. Production does not jump over a nearer liquidity level or substitute a synthetic fixed-R target. The selected source label and realised structural reward/risk are carried with the execution instruction. Production ICT price distances are derived from each symbol's completed 1-minute and 5-minute ATRs, including FVG gap/width/proximity, inversion clearance, structural stop padding, minimum risk distance and liquidity-level deduplication. Production also bypasses the legacy futures point-value/contract-count risk cap because share-based account risk is enforced by Money Mintter's equity risk engine. The ratios are provisional research starting points; they must be evaluated with out-of-sample historical data and are not claimed to be optimal. Omitting the profile retains the existing research defaults for controlled baseline comparisons.

### Market-data policy

The active configuration deliberately separates historical suitability data from intraday data:

| Setting | Current default | Purpose |
|---|---|---|
| `ALPACA_HISTORICAL_FEED` | `sip` | Layer 2 historical daily-bar suitability |
| `ALPACA_REALTIME_FEED` | `sip` | Layer 4 scanning, ICT acquisition and execution reference quotes |
| `ALPACA_DATA_FEED` | `sip` | Deprecated legacy compatibility setting; not used to select production feeds |
| `ALPACA_ALLOW_HISTORICAL_FEED_FALLBACK` | `false` | Cross-feed fallback is prohibited in production |

Layer 2 historical requests end at least 15 minutes before the current time. Layer 2, Layer 4, ICT acquisition and execution quote retrieval must all use SIP. Requested and actual feed provenance is recorded, and caches from incompatible feed policies are not silently reused. SIP availability depends on the Alpaca account's data entitlements. If SIP cannot be accessed, the system must fail closed rather than downgrade to IEX.

The live runtime requires both `ALPACA_HISTORICAL_FEED=sip` and `ALPACA_REALTIME_FEED=sip`, with `ALPACA_ALLOW_HISTORICAL_FEED_FALLBACK=false`. Any other production feed configuration causes startup to fail.

---

## 2. Execution and risk safeguards

The production execution path validates the broker/account state and the executable market quote before submitting an order. Important current safeguards include:

- Maximum five open position slots by default; positions, open orders and uncertain submissions reserve capacity.
- Per-trade risk default of 0.50% of account equity and maximum portfolio risk default of 2.0%.
- Maximum position allocation default of 20% of account equity.
- Latest quote age limited to 10 seconds, with at most 2 seconds of future timestamp skew.
- Side-aware execution-price deviation limited to 1% from the ICT signal entry (ask for buys, bid for sells).
- Bid/ask spread limited to 1% of the quote midpoint.
- Invalid, missing, stale, crossed or out-of-tolerance quotes fail closed.
- The executable entry, stop and target must have valid directional price geometry and at least 1.10 reward/risk before sizing.
- Commission/cost estimates are included in the pre-trade checks.
- The production ICT path enforces `MIN_ICT_SIGNAL_SCORE` (default 4 on V106's 1–8 confluence scale) before requesting an execution quote. Score 4 is the first higher-confluence tier in the existing V106 research model; this is a provisional floor and still requires equity-specific walk-forward calibration.
- The kill switch monitors daily loss and repeated errors.
- Order lifecycle events, broker fills and available fee activities are reconciled through the order journal.

These are execution and operational gates. They should not be loosened merely to increase the number of trades. The absence of a trade can be a valid result when the market, data or risk conditions do not qualify.

**Session cleanup is account-wide.** Money Mintter uses the selected Alpaca account's broker-reported positions and open orders as the source of truth for EOD and emergency liquidation. It calls Alpaca's account-wide close operation with `cancel_orders=True`, which cancels all open orders and closes every open position in that account. This is intentional because the configured Alpaca account is dedicated exclusively to Money Mintter. Do not place manual trades, keep unrelated holdings, or run another strategy on that account. Before starting a session, verify that the configured credentials and base URL point to the intended dedicated account and that the trading mode is `paper` for validation. The order journal remains responsible for fill history, P&L attribution and reconciliation; journal health continues to gate new entries, but a journal mismatch does not prevent broker-authoritative account liquidation.

---

## 3. Requirements

- Windows 10/11, macOS or Linux.
- **Python 3.12** (required by `pyproject.toml`).
- Git.
- An Alpaca paper or live account, with credentials for the selected `MM_TRADING_MODE`.
- Market-data access for the configured feeds. Historical SIP access is subject to Alpaca account entitlements.

The commands below use Windows PowerShell. On macOS/Linux, use the equivalent `python3.12 -m venv .venv`, activate `.venv/bin/activate`, and run the same Python module commands through the active environment.

---

## 4. Local setup (Windows PowerShell)

### 4.1 Clone the repository

Because `ict-rebuild` is now the default branch, no branch flag is needed:

~~~powershell
git clone https://github.com/tan008jain-tech/Money-Mintteer.git
Set-Location Money-Mintteer
git branch --show-current
~~~

Confirm the branch is `ict-rebuild`.

For an existing clone, check local changes before pulling. Preserve any local cache, log or code changes you need; do not use `git reset --hard` as a routine update command.

~~~powershell
git status --short
git switch ict-rebuild
git pull --ff-only origin ict-rebuild
~~~

### 4.2 Create and activate a virtual environment

Check that the Python 3.12 launcher is available:

~~~powershell
py -3.12 --version
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
~~~

If PowerShell blocks activation, do not change the machine-wide execution policy just for this project. Use the virtual environment's interpreter directly instead:

~~~powershell
.\.venv\Scripts\python.exe --version
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
~~~

When activation succeeds, install the project and development/test dependencies:

~~~powershell
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
~~~

The editable install reads dependencies from `pyproject.toml`. The `dev` extra installs pytest. Python 3.12 is required; installing packages into a different global Python interpreter can lead to commands such as `pytest` not being found in the environment used to run the project.

### 4.3 Configure Alpaca credentials and account mode

Create your local environment file:

~~~powershell
Copy-Item .env.example .env
notepad .env
~~~

In `.env`, select an account environment and enter the matching API key and secret. Keep `MM_TRADING_MODE=paper` for initial validation. The preferred variable names are:

~~~dotenv
MM_TRADING_MODE=paper
APCA_API_KEY_ID=your_paper_api_key
APCA_API_SECRET_KEY=your_paper_secret_key
APCA_API_BASE_URL=https://paper-api.alpaca.markets
~~~

The application also accepts the legacy `APCA_API_KEY` and `APCA_API_SECRET` names. Use one complete key/secret pair; do not mix a key from one account with a secret from another.

Keep the data-feed settings in `.env` at their documented defaults unless you have verified a deliberate reason to change them:

~~~dotenv
ALPACA_DATA_FEED=sip
ALPACA_HISTORICAL_FEED=sip
ALPACA_REALTIME_FEED=sip
ALPACA_ALLOW_HISTORICAL_FEED_FALLBACK=false
~~~

For live mode, change all three environment values together and use the matching live account credentials:

~~~dotenv
MM_TRADING_MODE=live
APCA_API_KEY_ID=your_live_api_key
APCA_API_SECRET_KEY=your_live_secret_key
APCA_API_BASE_URL=https://api.alpaca.markets
~~~

`MM_TRADING_MODE` controls the SDK paper flag and must agree with `APCA_API_BASE_URL`; mismatches fail configuration validation. Paper and live credentials are separate. Do not mix a key from one environment with a secret from the other. The trading client receives both the selected paper/live flag and the validated URL override.

Do not commit `.env`, paste credentials into issues or chat, or place secrets in source files. Live mode emits a high-visibility warning at startup.

### 4.4 Run the tests

Run the focused ICT signal-freshness test:

~~~powershell
python -m pytest -q tests/test_ict_signal_freshness.py
~~~

Then run the full suite:

~~~powershell
python -m pytest -q
~~~

Use `python -m pytest`, not only `pytest`, so the test runner is resolved from the active Python environment. If Python reports `No module named pytest`, repeat the editable install command above using that same interpreter. A passing test suite verifies the covered software contracts; it does not prove trading profitability or guarantee a successful broker session.

---

## 5. Running the first trading session

### 5.1 Pre-session checklist

Before launching:

1. Confirm `MM_TRADING_MODE`, the API credentials and `APCA_API_BASE_URL` all refer to the same environment. Keep `paper` for initial validation; set `live` only when deliberately ready for real-money execution.
2. Confirm the account identity, buying power and positions in the Alpaca account selected by those credentials.
3. Keep this account dedicated to one bot instance. A lock in the local log directory cannot coordinate two laptops or two separate log directories.
4. Confirm `ALPACA_HISTORICAL_FEED=sip`, `ALPACA_REALTIME_FEED=sip` and `ALPACA_ALLOW_HISTORICAL_FEED_FALLBACK=false`; verify the account has the required real-time SIP entitlement before starting a session.
5. Confirm the machine has a reliable internet connection and will remain awake for the session.
6. Check that no other session is running. Use a dedicated, empty Alpaca paper account. Session cleanup can cancel all orders and close all positions on the selected account.

### 5.2 Direct Alpaca paper checks

From the repository root, with the virtual environment active, run this during regular US trading hours after the first complete five-minute bar.

~~~powershell
python -m money_mintter.main --scan
~~~

The paper-only launcher checks the account, inventory, clock, SPY history and a fresh streaming SIP quote. It then performs one production discovery and scanner pass. It can refresh local caches. It cannot submit or cancel orders in this mode. Use `--check` for just the connection checks. Exit code 3 means the check was incomplete, for example because markets were closed. A successful scan can return zero signals. It does not confirm fills or order protection.

To start one actual trading session on the dedicated paper account, run this separately.

~~~powershell
python -m money_mintter.main --session
~~~

The existing `python run_live_market.py` entry point supports both live and paper accounts. The paper-only launcher rejects live mode.

The session checks broker exposure before discovery. A qualifying order uses a marketable limit with immediate-or-cancel (IOC) duration. After an entry fills, the bot separately requests a linked take-profit and stop-loss pair (OCO) for the filled shares. This creates a brief exposure window. Verify support for both order types on the selected paper account.

**Start timing matters.** The session uses Alpaca's market clock. If the market is closed and the next open is more than `MAX_WAIT_FOR_OPEN_MINUTES` away (45 minutes by default), the run is skipped. Start during regular US-equity hours or no more than 45 minutes before the next open. The scheduler uses US market time and the broker clock; do not hard-code a UTC or India-local opening time because daylight-saving changes shift the local conversion.

#### Restart after an emergency exit

Keep the original log directory and journal. Stop any other instance and confirm the dedicated paper account has no open orders or positions. During market hours run the following command from the same checkout.

~~~powershell
python -m money_mintter.main --reconcile
~~~

This takes the session lock, performs the paper and SIP checks, and can append verified events to the local journal. It cannot submit, cancel or close orders. It requires an existing journal with a filled sweep. Confirm that the printed latest sweep matches the expected session. If the check fails, preserve the journal and investigate before restarting. After a pass, start one `--session`. Previously filled sweeps remain excluded. A different setup in the same symbol can still qualify.

An Alpaca stop may be `held` while waiting for its trigger. The bot checks the linked stop and take-profit together using a nested broker lookup. Two canceled, unfilled legs never prove an exit. To settle an ambiguous protection request after emergency cleanup, the bot requires matching broker order identities, owned entry and exit fills, a flat account and no open orders.

### 5.3 What happens during a session

- The bot checks each minute, normally 20 seconds after the boundary. Setup confirmation still requires completed 5m bars. A new 1m close during a scan requires revalidation before submission.
- New entries stop at `NO_NEW_ENTRIES_MINUTES_BEFORE_CLOSE` (30 minutes before close by default). Account and exit monitoring continue until liquidation.
- The session attempts to flatten positions `FLATTEN_MINUTES_BEFORE_CLOSE` (5 minutes before close by default).
- Completion requires a fresh broker snapshot with zero open orders and positions. If cleanup is incomplete, check the dedicated account immediately.
- The process then exits and releases its session lock.

Keep the terminal open. A normal `Ctrl+C` while trading is active invokes an emergency-cleanup attempt, but do not use interruption as the normal end-of-day procedure. A forced process termination, machine shutdown or network failure can prevent cleanup from completing. Always verify positions and orders in Alpaca after an abnormal shutdown.

### 5.4 Understand the process result

The current runner uses these exit codes:

| Exit code | Meaning |
|---:|---|
| `0` | Session completed, or market was closed and the run was skipped |
| `2` | Session halted by a safety condition |
| `3` | Session error or end-of-session flatten could not be verified as complete |
| `4` | Another local session holds the lock or the lock file cannot be accessed |
| `130` | Session interrupted by the user |

A skipped session is not a completed trading session. A halted, interrupted or error result requires log review. If the terminal reports remaining positions, `UNKNOWN`, or an incomplete flatten, open the selected Alpaca account dashboard immediately, reconcile open orders and positions, and close anything that remains before restarting Money Mintter.

### 5.5 Container deployment

Build from the repository root. Docker defaults to a paper connection check. Use a separate command to run a session. Mount the same logs volume for each run so the lock and order journal survive restarts. Only one instance may use the account.

~~~powershell
docker build -t money-mintter .
docker run --rm --env-file .env -v mm-logs:/app/logs -v mm-cache:/app/data/cache money-mintter --scan
docker run --rm --env-file .env -v mm-logs:/app/logs -v mm-cache:/app/data/cache money-mintter --session
~~~

The runtime image excludes development tools and tests. Keep credentials outside the image. The container runs once per invocation. No recurring job is installed.

## 6. Configuration reference

`.env.example` is the starting point and should be treated as the baseline. The following settings are the most operationally important:

| Variable | Default | Meaning |
|---|---:|---|
| `MIN_UNIVERSE_HEALTH` | `50` | Minimum healthy Layer 1 symbol count |
| `MAX_UNIVERSE_CACHE_AGE_HOURS` | `24` | Maximum accepted Layer 1 cache age |
| `MAX_DAILY_POOL_SIZE` | `50` | Maximum Layer 2 qualified symbols |
| `MAX_DEEP_CANDIDATES` | `5` | Maximum ICT candidates per scan, capped at eight |
| `MIN_REWARD_RISK` | `0` | Optional stricter execution floor above 1.10R |
| `MIN_TARGET_PCT` | `0` | Minimum reward distance as a percentage of entry price |
| `MAX_OPEN_POSITIONS` | `5` | Maximum occupied execution slots |
| `RISK_PER_TRADE_PCT` | `0.50` | Per-trade risk as a percentage |
| `MAX_PORTFOLIO_RISK_PCT` | `2.0` | Maximum portfolio risk as a percentage |
| `MAX_POSITION_PCT` | `20.0` | Maximum position allocation as a percentage |
| `QUOTE_MAX_AGE_SECONDS` | `10` | Maximum quote age |
| `QUOTE_MAX_FUTURE_SKEW_SECONDS` | `2` | Maximum quote timestamp lead |
| `MAX_EXECUTION_PRICE_DEVIATION_PCT` | `1` | Maximum executable-price deviation, percent |
| `MAX_QUOTE_SPREAD_PCT` | `1` | Maximum quote spread, percent |
| `MIN_GROSS_TO_COST_MULTIPLE` | `3.0` | Minimum expected gross-to-cost multiple |
| `NO_NEW_ENTRIES_MINUTES_BEFORE_CLOSE` | `30` | Stop opening new trades before close |
| `FLATTEN_MINUTES_BEFORE_CLOSE` | `5` | End-of-day flatten lead time |
| `MAX_WAIT_FOR_OPEN_MINUTES` | `45` | Maximum wait for the next market open |
| `MAX_OUTAGE_MINUTES` | `15` | Network-outage kill-switch threshold |

Percentage variables are entered as percentage numbers, not decimal fractions: use `0.50` for 0.50%, not `0.005`. The executable order path also has a hard minimum reward/risk check of 1.10 at quote and fill validation. `MIN_REWARD_RISK` is a separate optional configured gate; setting it to zero does not remove the executable 1.10 check.

Change risk, feed and execution settings only after inspecting the code path and testing the consequence. Do not loosen protective limits solely to force more orders.

---

## 7. Caches, logs and runtime state

### Cache files

By default, universe caches are stored under `data/cache/`:

- `structural_universe_cache.json` — validated Layer 1 structural universe.
- `daily_suitability_pool.json` — Layer 2 suitability pool and feed/configuration provenance.

The default location can be overridden with `MM_CACHE_DIR`. The older `MONEY_MINTTER_TEMP_DIR` variable is also recognized as a fallback. These files are stateful runtime inputs, not disposable logs. Do not delete them as a routine troubleshooting step. The application checks their age, universe/configuration signatures and feed compatibility; an invalid cache should be rejected rather than blindly trusted.

### Logs and order journal

By default, runtime records are written under `logs/`. Override the directory with `MM_LOG_DIR`.

| File | Contents |
|---|---|
| `live_market_YYYYMMDD.log` | Date-specific operational log (UTC date) |
| `live_market.log` | Rolling warnings and errors |
| `order_lifecycle.jsonl` | Order submissions, broker order/fill observations, reconciliation and fee-activity events |
| `mm_session.lock` | Single-session lock |

Logs rotate and old log files are pruned by the logging subsystem. Preserve the daily log and order journal when investigating a session; they are often needed to distinguish signal generation, execution rejection, broker rejection and fill outcomes.

The session journal currently reports realized gross P&L and fee-activity information separately and marks `net_pnl=NOT_CALCULATED`. Do not treat a gross trade-P&L line as verified net account return. Use the final Alpaca equity snapshot as the account-level reference and reconcile fills, fees and deposits/withdrawals before calculating performance.

Generated logs and local runtime state should not be committed as source code. Inspect `git status --short` before committing.

---

## 8. Troubleshooting

### `pytest` is not recognized

Use:

~~~powershell
python -m pytest -q
~~~

If the module is missing, install the development extra into the same interpreter:

~~~powershell
python -m pip install -e ".[dev]"
~~~

### Alpaca authentication or permission errors

Verify that the key and secret belong to the same Alpaca environment selected by `MM_TRADING_MODE`, that `APCA_API_BASE_URL` matches that mode, that the credentials are current, and that the account is enabled. Do not mix paper and live credentials.

### Historical data/feed errors

Check the requested feed, account data entitlements, API response and cache provenance. All production equity decisions use SIP. IEX is permitted only in isolated diagnostics, never as a production fallback. A missing SIP entitlement or unavailable SIP response must stop new entries; do not weaken this policy to silence an error.

### No candidates or no orders

A zero-trade session is possible and is not automatically a malfunction. Inspect the logs in order: Layer 1 health, Layer 2 pool size and staleness, Layer 4 selection count, ICT acquisition/evaluation counters, raw entries, entry-mode passes, execution instructions, quote rejections, risk/slot rejections and broker submissions. Do not relax the filters before identifying the stage that removed the candidates.

### `new_entries_disabled=true` or position-management-only mode

Review Layer 1 health, Layer 2 evaluation errors, historical-feed access and cache compatibility. The system is designed to avoid opening new positions when it cannot establish a valid universe.

### Market closed / skipped session

The session runner skips when the next market open is more than the configured wait window away. Check the Alpaca market clock, US exchange holiday schedule and the time at which the process was started.

### Session lock already exists

The lock file stays on disk. The operating system releases ownership when the process exits. Check for another process and verify access to the log directory. Never delete an active lock file.

### Positions remain after shutdown

Check the Alpaca paper account directly. Reconcile and close remaining positions/orders manually before restarting. A log message or process exit is not a substitute for broker-side verification.

---

## 9. Repository map

~~~text
.
├── money_mintter/
│   ├── brokers/              # Broker interfaces and paper broker support
│   ├── core/                 # Universe, scanning, risk, execution and session orchestration
│   ├── data/                 # Data helpers and historical-data utilities
│   ├── domain/               # Shared domain models
│   ├── research/             # Post-session workflow analysis
│   └── strategy/
│       └── ict/              # ICT V106 strategy, acquisition, adapter and integration
├── docs/                     # Architecture, strategy and research notes
├── tests/                    # Unit and integration tests
├── data/cache/               # Persisted universe/suitability caches
├── logs/                     # Local runtime logs and order journal
├── run_live_market.py        # Mode-selectable Alpaca session entry point
├── money_mintter/main.py     # Paper-only checks and session launcher
├── pyproject.toml            # Python package and dependency configuration
└── .env.example              # Local configuration template
~~~

---

## 10. Development rules

- Keep `ict-rebuild` as the default working branch unless there is a deliberate repository-level decision to change it.
- Prefer small, focused commits on the existing branch. Create another branch only for a substantial change that genuinely needs isolation.
- Keep strategy changes separate from data-adapter, execution, risk and operational changes.
- Do not silently alter ICT V106 strategy logic while fixing surrounding data or execution infrastructure.
- Add or update tests for behavioural changes and run the focused tests before the full suite.
- Preserve cache, log and order-journal evidence when investigating a session.
- Treat paper results as observations that require repeated, out-of-sample validation, realistic costs and drawdown analysis before any live activation.

## Disclaimer

Money Mintter is experimental software for research and paper-trading evaluation. Market data may be delayed, incomplete or unavailable; paper fills may differ from live execution; fees, slippage and liquidity can materially affect results. No return is guaranteed, and no paper-trading result should be treated as a promise of future performance.

### Paper decision review

The ICT scanner reranks the eligible intraday pool on each completed minute.
Recent participation and directional persistence each contribute 10% to the
shortlist score. The original score contributes 80%. The shortlist includes
at most one spot Bitcoin ETF. If a symbol fails evaluation, reserves can fill
the evaluation budget up to eight attempts. A completed evaluation with no
signal uses its slot. Missing sector comparisons remain neutral. The proxy
map is curated and includes industry and thematic ETFs.

MIN_ICT_SIGNAL_SCORE controls ICT admission. MIN_CANDIDATE_SCORE belongs to
the legacy bracket engine. Trade priority incorporates signed market, sector,
relative strength and session direction plus existing exposure. A reversal
against both the open and VWAP needs aligned momentum and either a structural shift or
a close beyond the preceding five bars. A quote that more than halves the
original reward/risk by chasing a move requires momentum or a fresh breakout.
The quote check measures spread and remaining stop room against original risk.
For extended reversals, a nearer intervening session VWAP can replace a remote
objective. The remaining range estimate uses 5-minute ATR times the square
root of the remaining five-minute intervals to flatten. This is a heuristic.
The new target goes through the standard cost and reward checks and is verified
again after the fill. Position and account limits are unchanged.

Search the daily log for [ICT setup], [ICT filters], [ICT quote decision],
[ICT economics], [SIP timing] and [Profit review]. The lifecycle entry intent
also records context, confirmations and execution metrics. Profit review uses
only complete SIP minutes between the full entry and first exit. Missing bars
are reported. The proposed trail follows three completed bars after a close
at 1R and two at 2R, only locking favorable levels. A later close through that
level records a shadow decision. The broker still manages the actual linked
stop and target. Shadow decisions are observations, never broker fills or P&L.
No new environment variables are required.
