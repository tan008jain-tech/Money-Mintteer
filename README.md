# Money Mintter

Money Mintter runs one US equity morning strategy on a dedicated Alpaca paper account. The session banner identifies it as `morning.v1`. The branch name is historical. Neither the scheduled session nor the scanner loads an ICT strategy.

The paper session can submit orders. It can also cancel orders and close **every position in the account** during cleanup. Keep unrelated trades and other bots out of this account. Use one machine, one process and one persistent log directory. The lock only coordinates processes using the same directory.

## Install or update on Windows

Use Windows PowerShell inside the Money-Mintteer repository, with the same Python interpreter used by the scheduled task. Use Python 3.12 or 3.13. Finish the previous session and confirm there are no open positions or working orders before switching versions.

```powershell
Set-Location "$HOME\Downloads\Money-Mintteer"
git pull --ff-only origin ict-rebuild
python -m pip install -e .
python -m money_mintter.main --help
```

A new checkout needs a private `.env` made from `.env.example`. Keep an existing working paper `.env`. The two paper keys, paper endpoint, SIP historical and realtime feeds, and disabled feed fallback are required. No new switch enables the morning strategy. Old ICT score and shortlist settings have no effect. Leave the order journal in place.

## Verify and run

During market hours, run the optional read-only check in the same PowerShell window when the scheduler is idle and the account is flat.

```powershell
python -m money_mintter.main --scan
```

This checks the account, clock, completed SPY minutes and a fresh SIP quote. It can build the monthly panel. Before 10 AM New York time expect a panel message. Later it reports the latest completed decision. A closed market or a missing data check gives an incomplete result. A successful check cannot prove fill handling.

For one paper session run the following command **once**, manually or via Task Scheduler. An existing task using this command already selects the new strategy.

```powershell
python -m money_mintter.main --session
```

Start about ten minutes before the regular open. The default wait limit is 45 minutes. The first monthly data load can take several minutes. Eight scheduled decisions run every 15 minutes from 10 AM to 11:45 AM New York time. Confirmations can arrive through 11:59 AM. Expect the session to continue monitoring positions after noon. The default flatten time is five minutes before the broker close, including early closes. Keep the computer awake and online.

An eligible multi-share fill can place **two** linked exit pairs and later update the remaining stop in paper. This is a forward test. Monitor the first session and verify acceptance, quantities and cancellation of siblings on Alpaca. If protection fails the session halts and attempts account cleanup. Check actual inventory and orders before restarting.

## Operating modes and evidence

| Option | Purpose |
|---|---|
| No argument or `--check` | Read-only paper account and SIP checks |
| `--scan` | Read-only panel and prediction check |
| `--session` | Paper trading and supervision |
| `--reconcile` | When flat during market hours, compare existing saved fills with broker history and update the local journal without trading |
| `--observe` | Reconstruct a morning using completed SIP data while flat. Model results are separate from broker fills |

The compatibility script `python run_live_market.py` starts a paper session. Prefer the explicit module command. Never run both.

The default evidence directory is `logs`. Preserve `order_lifecycle.jsonl`, the date-specific `decisions-YYYY-MM-DD.jsonl` and `live_market_YYYYMMDD.log`. Do not commit credentials, logs, account records or research archives. Read [the paper verification checklist](docs/PAPER_READINESS_GAPS.md) before the first run.

See [the strategy](docs/STRATEGY.md) and [the runtime architecture](docs/ARCHITECTURE.md). The separate research and legacy laboratory modules do not authorize session orders.

## Development

```powershell
python -m pip install -e ".[dev]"
python -m pytest
```

Unit tests block unmocked broker HTTP. The Docker image defaults to a read-only check. If running a container, mount persistent log and cache directories and supply private credentials at runtime. Desktop and container instances must never compete for the same account.
