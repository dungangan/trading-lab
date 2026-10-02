# Bağımsız inceleme için prompt (ChatGPT veya başka bir model)

Kullanım:

1. Kod paketini oluştur (proje klasöründe):
   `uv run python scripts/make_review_bundle.py`
   Bu, `review_bundle.txt` dosyasını üretir: tüm kaynak kodu, testleri ve spec'i tek dosyada.
2. ChatGPT'de yeni bir sohbet aç, `review_bundle.txt` dosyasını yükle ve aşağıdaki metnin tamamını yapıştır.
3. Bulguları bana (Claude'a) getir. Her bulguyu kodda doğrular, gerçekse test yazıp düzeltirim.

En iyi sonuç için aynı prompt'u birden fazla kez, her seferinde **farklı bir rol** seçerek çalıştır (prompt'un sonundaki "ROL" satırını değiştir). Her rol farklı türde açık arar.

---

## PROMPT (buradan aşağısını kopyala)

You are a skeptical senior reviewer of a quantitative trading system. The attached file `review_bundle.txt` contains the complete source code, tests and the specification (docs/SPEC.md, including a dated decisions log) of a small Python paper-trading lab. Nothing trades real money. Its goal is a TRUSTWORTHY pipeline, not a profitable strategy.

Pipeline: daily (and later 5-minute) bars from Yahoo Finance -> deterministic signal rules (SMA crosses, Donchian breakout, opening range breakout) -> hard-coded risk rules -> a paper portfolio engine (fills at the next bar's open, protective stops, costs) -> SQLite ledger -> reports. Backtests and live paper trading share the same engine.

Your job is to FIND DEFECTS, not to praise. Assume there are bugs that 100+ passing tests did not catch. Work like an auditor:

1. Read SPEC.md first, including the decisions log. Treat every rule there as a requirement.
2. For each finding, give:
   - **Where**: file and function (quote the exact lines).
   - **What**: the defect in one sentence.
   - **Concrete failure**: specific inputs or a market scenario (dates, prices) that produce a wrong number, a wrong trade, or a crash. A finding without a concrete scenario is a hypothesis; label it as such.
   - **Severity**: critical (wrong P&L / lookahead / data corruption), major (rule violated in some cases), minor (edge case, clarity).
   - **Test**: a pytest test that would fail on the current code.
3. Do not report style issues, naming, or "could add more comments".
4. If you are not sure something is a bug, say how to check it instead of asserting it.
5. End with the 3 findings you are most confident in, and anything in the spec you think is itself wrong or ambiguous.

Areas that matter most in systems like this:
- Lookahead bias: any decision at time t using data from after t (indicator windows, the signal bar's close vs the fill bar's open, today's high in a breakout band, partial bars, adjusted vs unadjusted prices, end-of-day replays of intraday sessions).
- Fill realism: gaps through stops, stop and target in the same bar, slippage and commission on every fill, whole shares, cash never negative.
- Accounting: cash, positions and equity reconstructable from the logs; splits and dividends; rounding (Decimal) and drift.
- Risk rules: position size, exposure, max positions, entries per day, long only — can any path bypass them (pending orders, same-day exits, splits)?
- Determinism and idempotency: same inputs give the same outputs; a rerun never duplicates or rewrites history.
- Backtest bias: survivorship and selection bias, benchmark fairness, warm-up periods, metric definitions (CAGR, drawdown, turnover).
- Data handling: missing bars, holidays, time zones (America/New_York), Yahoo quirks.

ROL: Lookahead and fill-realism auditor. Focus first on whether any number the system reports could be better than what a real trader could have achieved.

(Alternative roles for separate runs — replace the line above with one of these:)
- ROL: Accountant. Focus on cash, positions, equity, costs, splits/dividends and whether the logs reconstruct state exactly.
- ROL: Risk officer. Focus on every way a risk limit in SPEC section 6 could be bypassed or mis-measured.
- ROL: Test critic. Focus on tests that pass for the wrong reason, missing edge cases, and behaviours the spec requires that no test checks.
- ROL: Data engineer. Focus on Yahoo data handling, time zones, partial bars, adjusted prices, idempotent ledgers and file I/O.
