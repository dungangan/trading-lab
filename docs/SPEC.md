# AI Trading Lab: v0 Spec (paper-trading core)

Status: DRAFT. Items marked (PROPOSED) are defaults chosen by the mentor, to be confirmed or changed by the owner.

## 1. Purpose

Build and run a pipeline end to end to learn how it behaves:
signal -> deterministic decision -> risk rules -> own paper portfolio -> log -> daily e-mail report.

Signal source for v0 (DECIDED): the same SMA rule computed in Python from daily bars. The owner has the free TradingView plan, which cannot send webhook alerts (webhooks need a paid plan, Essential or higher, plus 2FA). TradingView webhook ingestion stays in the design as an OPTIONAL later SignalSource, not a v0 dependency.

This is a learning/infrastructure project, NOT an attempt to find trading edge. Do not draw conclusions about strategy quality from v0 results (see section 9).

## 2. Non-goals (v0)

- No LLM / AI agents anywhere in the decision path. (LLM comes later, in a narrow role, only after v0 is measurable.)
- No real broker connection, no real money.
- No attempt to automate TradingView's own Paper Trading account (no public API; browser automation is fragile and ToS-risky).
- No web dashboard. CLI + daily text/Telegram/e-mail report is enough.
- No EVE Online code yet, but the core must not block it (see section 8).
- No shorting, no leverage, no options. Intraday only in the paper `orb_intraday` portfolio (changed 2026-10-02, see 12).

## 3. Instruments and timeframe

- 5 liquid US symbols (PROPOSED): SPY, QQQ, AAPL, MSFT, NVDA.
- Timeframe (PROPOSED): daily bars only. Alert fires on daily bar close. Exception: `orb_intraday` uses 5-minute bars (section 12, 2026-10-02).
- Account currency (PROPOSED): USD, no FX modelling, to avoid a hidden complexity source. Start capital 10,000 USD.

## 4. Signal source

### 4a. v0: Python-computed signals (DECIDED)

A daily job (after US market close) fetches daily bars via the PriceSource, evaluates the rule below for each symbol, and emits normalized signals (`entry_long` / `exit_long`) using the same schema as section 4b. Because it is the same rule on the same daily bars, this is functionally equivalent to a Pine alert, with fewer moving parts (no tunnel, no secret, no paid plan, no third-party delivery risk).

### 4b. Optional later: TradingView webhook (Pine)

Only built if the owner later gets a paid plan and wants to compare TradingView alerts against the Python signals (a useful cross-check for lookahead/bar-timing bugs). Not part of v0 acceptance.

Pine strategy (PROPOSED, intentionally boring; same rule used by 4a):
- entry_long: close crosses above SMA(50) AND SMA(50) > SMA(200)
- exit_long: close crosses below SMA(50)

TradingView's webhook cannot set custom headers (as far as known), so the shared secret goes in the JSON body.
NOTE: webhook alerts require a paid TradingView plan (Essential or higher, verified Oct 2026) and 2FA. The owner is on the free plan, so everything in 4b is deferred. M1 must work with replayed signals from a CSV/JSON file and the Python signal job, and must not depend on TradingView.

### Webhook payload schema (PROPOSED, to be frozen)

```json
{
  "secret": "<shared secret>",
  "symbol": "{{exchange}}:{{ticker}}",
  "timeframe": "{{interval}}",
  "bar_time": "{{time}}",
  "close": {{close}},
  "signal": "entry_long",
  "rule": "sma50_cross_up_sma200_filter",
  "indicators": { "sma50": {{plot("sma50")}}, "sma200": {{plot("sma200")}}, "rsi14": {{plot("rsi14")}} }
}
```

`signal` is one of: `entry_long`, `exit_long`. Validate with a strict pydantic model; reject anything else.

Handling rules:
- Wrong secret -> 401, log and drop.
- Duplicate alert (same symbol + bar_time + signal) -> ignored (idempotent), logged.
- Stale alert (bar_time older than 3 days) -> rejected, logged.
- Store the raw payload before any processing.

## 5. Decision logic (v0, no AI)

For each valid alert:
- `entry_long`: propose BUY if no open position in that symbol; otherwise ignore.
- `exit_long`: propose SELL of the full position if one is open; otherwise ignore.
- Proposed orders pass through risk checks (section 6). Every outcome (accepted, rejected + reason) is written to the decision log.

## 6. Risk rules (hard-coded functions, NOT agents) (PROPOSED values)

- Max position size: 20% of current equity.
- Max total exposure: 80% of equity (rest stays cash).
- Max open positions: 4.
- Max new entries per day: 3.
- Protective stop: 8% below fill price; evaluated on daily bars (if low <= stop, fill at the stop, or at the open if the bar gaps below it).
- Long only, no leverage, no negative cash.
- Each rule is a small pure function with unit tests, returning (allowed: bool, reason: str).

## 7. Paper engine (PROPOSED values)

- Start cash: 10,000 USD.
- Fill rule: BUY/SELL fills at the NEXT trading day's open after the alert bar. Never at the alert bar's close (that is lookahead).
- Costs: commission 0.05% per side + slippage 0.05% per side, configurable.
- Position size: floor(min(20% of equity, available exposure room) / fill price) whole shares.
- Corporate actions: use split/dividend-adjusted data; document the choice in code.
- Engine must be pure and deterministic: same alerts + same prices -> same portfolio. Replaying the log reproduces the state exactly.

### Source independence (important)

The engine knows nothing about TradingView or any specific market. Define interfaces:

- `PriceSource`: returns open/high/low/close for (instrument, date). First implementation: yfinance (daily).
- `SignalSource`: yields normalized signals. First implementation: TradingView webhook; second: CSV replay.
- `Instrument`: symbol, currency, lot size, fee model.

This keeps a later EVE Online adapter (different fees/taxes, order-book liquidity) a drop-in, not a rewrite.

## 8. Storage (SQLite, stdlib `sqlite3` + pydantic models)

Tables:
- `alerts` (id, received_at, raw_payload, parsed fields, status, reject_reason)
- `decisions` (id, alert_id, proposed_action, accepted, reason, rule_snapshot)
- `orders` (id, decision_id, side, qty, created_at, status)
- `fills` (id, order_id, fill_date, fill_price, commission, slippage)
- `positions` (symbol, qty, avg_price, stop_price, opened_at)
- `equity_snapshots` (date, cash, positions_value, equity)

Nothing is ever updated destructively except `positions`; everything else is append-only so the history can be audited.

## 9. Success criteria (PROPOSED; written now to avoid fooling ourselves later)

Functional (v0 is "done" when all hold):
1. A CSV of historical alerts can be replayed and produces the same portfolio on every run.
2. Duplicate, stale, malformed and wrong-secret alerts are handled as in section 4 (tested).
3. Every risk rule has unit tests including edge cases (gap through stop, insufficient cash, exposure cap).
4. A daily report is produced (equity, open positions, today's decisions with reasons, rejected alerts).
5. Equity at any date can be recomputed from the log alone and matches the stored snapshot.

Performance (what we may and may not claim):
- No performance conclusions before at least 6 months of live paper operation AND at least 30 closed trades.
- Always report next to: buy-and-hold SPY and equal-weight buy-and-hold of the 5 symbols; include max drawdown, turnover, and total costs paid.
- In addition, backtest the same rule in Python on 10+ years of daily data and compare with live paper behaviour as a sanity check (large divergence = bug or lookahead).
- Expected honest outcome: the strategy probably does not beat buy-and-hold. That is fine; the goal is a trustworthy pipeline.

## 10. Stack

Python 3.12, FastAPI (webhook), pydantic, sqlite3, pytest, uv for env management. Public URL for the webhook: ngrok/cloudflared for development; small VPS or cloud function for permanent use.

## 11. Milestones

Status 2026-10-02: M1, M2, M3 and live paper DONE; M4 next.

- M1: core engine + risk functions + SQLite + CSV replay of signals + tests. No network, no TradingView.
- M2: yfinance PriceSource, next-open fills, stop handling, daily equity snapshots.
- M3: Python SignalSource (SMA rule on daily bars) + idempotent daily job; backtest of the same rule on 10+ years for sanity comparison.
- Live paper (inserted before M4 on 2026-10-02, owner's decision): nightly append-only run of four daily portfolios plus the intraday `orb_intraday` portfolio. DONE.
- M4: daily e-mail report (plain text first; SMTP or a transactional e-mail API; credentials via environment variables, never in the repo).
- M5 (optional, needs paid TradingView plan + 2FA): FastAPI webhook SignalSource with validation, secret, idempotency, tunnel; Pine strategy; compare with M3 signals.
- M6 (later): narrow LLM layer (news summary, "why this setup is good/bad"), evaluated against the no-AI baseline.
- M7 (later): EVE Online adapter on the same engine, advisor-only (never automate the game client).

## 12. Decisions log

- Daily report channel: e-mail (DECIDED).
- TradingView plan: free, no webhooks, so Python-computed signals for v0 (DECIDED).
- Risk and cost numbers in sections 6 and 7: accepted as proposed (DECIDED).
- Symbols, daily timeframe, USD account, SMA rule: accepted as proposed (DECIDED, no objections raised).

Spec is considered frozen for M1 once the owner starts implementation. Changes after that go in this log with a date.

### 2026-10-01 (after M1)

- Next-open fill rule (section 7) implemented in M1 instead of M2: the engine needs a fill rule, and any other rule would be lookahead or throwaway code (DECIDED).
- Replay does not check the shared secret or staleness; both are properties of live delivery and belong to the M5 webhook. Malformed and duplicate alerts are checked in replay (DECIDED).
- Protective stop is evaluated on the entry fill day too. The entry fills at the open and the stop is 8% below it, so on that day only the intraday low can trigger it, never a gap (DECIDED by owner).
- Stop vs exit_long on the same day: no priority rule; events are processed in time order. Per trading day: (1) pending orders fill at the open, (2) stops are checked for positions still open, (3) signals at the close are decided. A stop that fires intraday makes a same-day exit_long a no-op ("no open position"); a pending exit_long fills at the open before any stop. A position is never sold twice (DECIDED).
- Stop fills pay the same slippage as any other fill (0.05% per side, configurable), including gap fills at the open. Without it, stop exits would look cheaper than normal exits and flatter results (DECIDED).

### 2026-10-01 (M2)

- yfinance adjusted history is re-scaled retroactively on every new dividend/split, so a live download is not reproducible. Prices are fetched once (`fetch-prices`) and frozen to CSV; replays always read the frozen file (DECIDED).
- Downloaded rows with missing or non-positive prices are dropped; rows where adjustment rounding puts open/close outside high/low get high/low widened. Both are counted and printed, never silent. Prices are rounded to 4 decimals (DECIDED).
- `orders` gains `origin` (`signal` | `stop`); stop exits have no decision, so `decision_id` is NULL for them (schema change, DECIDED).
- Equity snapshots are end-of-day, one per trading day, positions marked at their last close on or before that day (DECIDED).
- Protective stop prices are rounded DOWN to a whole cent (the US stock tick), so a stop is never tighter than 8% (DECIDED by owner).

### 2026-10-01 (M3)

- Strategies (DECIDED by owner, from the owner's notes): besides the spec baseline `sma50_200` (section 4b rule, 8% stop), two rules from Covel, *Trend Following*: `sma50_100_atr` (SMA50 crosses SMA100; exit on the cross back) and `donchian100_atr` (close above the previous 100 bars' highest high; exit on a close below their lowest low). Both long only (the originals also go short) and both use a stop 4 x ATR(10) below the fill, ATR taken from the entry signal's bar. All three share the section 6 sizing and limits.
- Donchian variant: Covel enters intraday on a stop order at the band; here the breakout is confirmed on the close and filled at the next open, like every other signal (DECIDED).
- ATR = simple average of the last 10 true ranges (Covel's description), not Wilder smoothing (DECIDED).
- Backtests place stops on a 0.0001 grid instead of whole cents: on split-adjusted history NVDA trades near $0.28 in 2006, where one cent is a 3.5% step. Live/paper keeps cents (DECIDED).
- Same-day entries beyond the 3-per-day limit are taken in alphabetical symbol order (a known, minor bias) (DECIDED).
- Daily job: as-of = last session closed before 18:00 New York time; prices frozen per as-of date and reused on rerun; each run replays the whole paper period into a fresh DB. OPEN QUESTION for live operation: a dividend re-scales adjusted history, which slightly restates earlier paper fills in the next day's run.

### 2026-10-02 (live paper start)

- Live paper history never changes (DECIDED by owner; closes the open question above). The live job keeps append-only ledgers: prices (each day's bar as traded), splits and dividends, and each portfolio's signals. Signals are still computed on the freshly adjusted download so a split never looks like a crash. The engine applies splits (shares x ratio, stop / ratio) and credits cash dividends on held shares at the ex-date. Fractional shares from odd split ratios are dropped (cash in lieu not modelled).
- Four live daily portfolios from 2026-10-02, each with its own 10,000 USD: `sma50_200`, `sma50_100_atr`, `donchian100_atr`, and `test_sma5_20` (DECIDED by owner). `test_sma5_20` (SMA5/SMA20 cross, 2 x ATR10 stop) is a plumbing test that trades often so every part of the pipeline runs within days. It is not a strategy and its results are not evaluated.
- Intraday trading moves INTO scope for paper only (DECIDED by owner, changes section 2 "no intraday"): a fifth portfolio will run an opening-range-breakout (ORB) rule from the owner's notes on 5-minute bars, long only, flat by the close, while the US market is open. To be built after the daily portfolios are running; its own rules and limits go in this log before it trades.

### 2026-10-02 (ORB rules, before its first trade)

- Portfolio `orb_intraday`, 10,000 USD, from 2026-10-02. Fixed universe of 30 liquid, often-gapping US stocks (`orb_live.UNIVERSE`), so backtest and live see the same list; chosen in 2026, selection bias applies.
- Candidate at 09:35 (owner's notes, "oyundaki hisseler"): |gap| >= 2% vs the previous daily close; first 5-minute bar volume >= its 10-session average (owner chose 1x on 2026-10-02 after 2x left 3 trades in 42 sessions); daily ATR(14) above its 20-day average; opening range (first bar high - low) < 0.5 x ATR(14).
- Entry: first bar 09:35-11:30 that closes above the opening range high; buy at the next bar's open. One entry per symbol per day. Long only.
- Stop at the opening range low; target entry + 2R (R = entry - stop). Stop is checked before target within a bar (worse outcome assumed when both are inside one bar); a bar opening beyond either fills at its open. Flat at the 16:00 close (last bar's close).
- Size: risk 1% of start-of-day equity per trade (owner's notes: risk 1-2%), capped by section 6 (20% per position, 80% total, 4 open, 3 new entries a day), whole shares, cash never negative. Costs as section 7.
- Runs as an end-of-day bar-by-bar replay of the frozen 5-minute session, from the same nightly task; decisions at bar t read bars up to t only (tested by cutting the session at every bar). Equivalent to a live 5-minute poller without the computer being on during the session. Yahoo keeps ~60 days of 5-minute bars, so nightly gaps up to that are caught up.
- 42-session check (2026-08-04 .. 2026-10-01) with these rules: 15 trades. Too short to say anything about the rule; it only shows the pipeline works.

### 2026-10-02 (cleanup before M4, no behaviour change)

- Sections 2, 3 and 11 updated to match the decisions above, so the top of the spec no longer contradicts the log.
- The live job module is renamed `daily.py` -> `live.py` (it runs all five portfolios, not only daily ones).
- ORB uses the same section 6 code as the daily engine: `OrbConfig.limits` is a `RiskConfig`, and the checks call `risk.check_max_open_positions`, `risk.check_daily_entries`, `risk.size_position`, `risk.max_affordable_qty` and `risk.stop_fill_price`. ORB keeps its own small session loop (5-minute bars, entries and exits inside one session, flat by the close), which does not fit the daily engine's day loop. Checked: identical trades and equity to the previous ORB code on 300 random sessions (865 trades).
- README added: layout, the five portfolios, the nightly flow and the roadmap.

### 2026-10-03 (external review: nine defects fixed)

An outside review (ChatGPT, given the full source bundle) reported nine defects, each with a failing test; all reproduced and are fixed. The tests are kept in `tests/test_audit_regressions.py`. Last night's live results are unchanged by the fixes (checked by replaying the live ledgers).

- Live catch-up (a run covering several days): the download is adjusted for splits/dividends inside those days, and the engine applies them again. Ledger bars and signal indicators are now converted back to as-traded prices before they are written (DECIDED; this is what "prices as traded" in the 2026-10-02 entry meant).
- Live crash safety: the job computes everything first, then appends. Each append skips rows already in the ledger and swaps the file in atomically. Only after that is the checkpoint written. A crash and rerun gives the same files as a clean run.
- A split between an ATR entry signal and its fill now divides the signal's ATR by the split ratio.
- The 3-new-entries-a-day limit is also checked on the fill day, so entries delayed by a missing bar cannot add up to more than 3 fills on one day. Exposure and position caps apply at entry only; a position that grows past 20% through price moves is not trimmed (DECIDED).
- Benchmark curves start at the starting cash before the first open, so the first day's move and the entry costs count. Strategy curves already did, since entries fill the next day.
- ORB, gap exits: a bar that OPENS beyond the stop or the target exits at the open with that reason; stop-first applies only when both are touched inside one bar.
- ORB caps: the 20% / 80% limits use current equity (cash + positions at this open), like the daily engine. The 1% risk budget stays on start-of-day equity.
- ORB, incomplete data: a symbol trades only if its bars reach the session's last bar, and that bar is at 12:55 or later (normal or 13:00 early close). This replaces a "close" exit at whatever bar a download ended on.
- ORB progress is the newest frozen session, not the last run date, so a night with a failed download is retried. Sessions are only ever frozen after the newest frozen one, so an earlier session can never be inserted later.

Clarifications from the same review (known limitations, no code change):
- Backtests trade whole shares on split-adjusted history, which is not the share count tradable at the time. Fine for comparing rules, not an exact replica of history.
- Sizing at a fill reads that same open (size and fill at one price). A real order is sized from an earlier quote; the difference is small next to slippage.
- ORB signal bars are those STARTING 09:35-11:30, i.e. the last one closes at 11:35.
- Ledgers (`prices.csv`, `actions.csv`, `signals.csv`, frozen ORB sessions) are the immutable record. The `run.sqlite` files are derived outputs, deleted and rebuilt from the ledgers on every run. Section 8's "no destructive updates" applies to the ledgers.
- A symbol missing from one day's live download leaves no bar in the ledger for that day (append-only); a pending order for it waits for the next bar. Rare with Yahoo daily data; the nightly log shows it.
