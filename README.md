# AI Trading Lab v0

A deterministic paper-trading lab: price data -> mechanical rules -> risk rules ->
own paper portfolio -> append-only ledger -> report. No real money, no broker, no
AI in the decision path. The source of truth for every rule and number is
[docs/SPEC.md](docs/SPEC.md); every change is in its section 12 decisions log.

## The five live paper portfolios (from 2026-10-02, 10,000 USD each)

| Portfolio | Bars | Rule | Stop |
|---|---|---|---|
| `sma50_200` | daily | close crosses SMA50, only while SMA50 > SMA200 (spec baseline) | 8% |
| `sma50_100_atr` | daily | SMA50 crosses SMA100 | 4 x ATR10 |
| `donchian100_atr` | daily | close above the previous 100-day high; exit below the 100-day low | 4 x ATR10 |
| `test_sma5_20` | daily | SMA5 crosses SMA20: plumbing test, not evaluated | 2 x ATR10 |
| `orb_intraday` | 5-minute | opening range breakout, flat by the close | opening range low, target 2R |

Daily portfolios trade SPY, QQQ, AAPL, MSFT, NVDA. ORB trades a fixed list of
30 liquid US stocks (`orb_live.UNIVERSE`). All five obey the same section 6
limits: 20% per position, 80% total, 4 open positions, 3 new entries a day,
cash never negative, long only.

## Code layout (`src/trading_lab/`)

Pure logic, no I/O:

| File | What it does |
|---|---|
| `models.py` | Data types: Signal, Bar, configs, ledger records |
| `risk.py` | Section 6 risk checks, sizing, stop prices, gap-through-stop fill |
| `indicators.py` | SMA, ATR, highest/lowest of earlier bars |
| `rules.py` | Daily rules and the `STRATEGIES` table (rule + stop) |
| `engine.py` | Daily portfolio engine: next-open fills, stops, splits/dividends, equity |
| `orb.py` | Intraday ORB session loop; uses `risk.py` for limits and stop fills |
| `metrics.py` | CAGR, drawdown, trade statistics, buy & hold |

Data in and out:

| File | What it does |
|---|---|
| `sources.py` | Signal/price source interfaces, CSV and in-memory sources |
| `yfinance_source.py` | Adjusted daily bars from Yahoo, with checks |
| `storage.py` | Writes one engine run into SQLite |
| `backtest.py` | Runs a strategy over history and formats the report |
| `live.py` | Nightly job for the four daily portfolios, append-only ledgers |
| `orb_live.py` | Nightly job for ORB: freezes each 5-minute session once |
| `__main__.py` | Command line: `replay`, `fetch-prices`, `signals`, `backtest`, `orb-backtest`, `live` |

## One night (`scripts/run_live.ps1`, Task Scheduler "TradingLab Live", 01:30 Turkey time)

1. `as_of` = last US session closed before 18:00 New York time.
2. Download adjusted daily bars; append only new days to `data/live/prices.csv`,
   new splits/dividends to `actions.csv`, new signals to `<portfolio>/signals.csv`.
3. Replay each daily portfolio from its ledgers into `<portfolio>/run.sqlite`.
   Past rows never change, so past results never change.
4. ORB: freeze each new 5-minute session in `data/live/orb/bars/` and
   `context/`, replay all frozen sessions into `orb/run.sqlite`. An ORB failure
   never stops the daily portfolios.
5. Log to `data/live/logs/<date>.log`.

A missed night is caught up by the next run (ORB: up to ~60 days, Yahoo's limit).

## Run

```
uv run pytest                                   # all tests
uv run python -m trading_lab live               # nightly run by hand
uv run python -m trading_lab backtest --prices prices.csv --start 2006-01-03 --end 2026-09-30
uv run python scripts/make_review_bundle.py     # one file for an outside review
```

## Roadmap (spec section 11)

- [x] M1 engine, risk rules, SQLite, CSV replay
- [x] M2 Yahoo prices, next-open fills, stops, equity snapshots
- [x] M3 rules from price data, backtests 2006-2026
- [x] Live paper: four daily portfolios + ORB (owner's decision, 2026-10-02)
- [ ] M4 morning e-mail report for all five portfolios
- [ ] M5 TradingView webhook (optional, needs a paid plan)
- [ ] M6 narrow AI layer, measured against the no-AI baseline
- [ ] M7 EVE Online adapter (advisor only)
