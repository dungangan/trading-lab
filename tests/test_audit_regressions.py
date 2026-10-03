"""Regressions from the external review of 2026-10-03 (ChatGPT, nine findings).

Written by the reviewer against the bundle of commit d137ac2, where all ten
cases failed; kept unchanged apart from the module rename daily -> live.
"""
from datetime import date, datetime, timedelta
from decimal import Decimal as D
from zoneinfo import ZoneInfo
import pandas as pd
import pytest
from trading_lab import live as daily
from trading_lab.engine import run
from trading_lab.models import Bar, CorporateAction, EngineConfig, FeeModel, RiskConfig
from trading_lab.sources import InMemoryPriceSource, ListSignalSource, CsvPriceSource
from trading_lab.orb import IBar, DayContext, OrbConfig, simulate_day
from trading_lab.metrics import buy_and_hold, curve_stats
from trading_lab.orb_live import run_orb_live

NY = ZoneInfo('America/New_York')
DAY = date(2026, 10, 2)
MON = date(2026, 10, 5)
EX = date(2026, 10, 6)
END = date(2026, 10, 7)
ZERO = FeeModel(commission_rate=D('0'), slippage_rate=D('0'))
CTX = DayContext(D('100'), D('4'), D('3'), D('1000'))

def signal(sym, day, kind='entry_long', atr=None):
    row = dict(symbol=sym, timeframe='1D', bar_time=day.isoformat(), close='100', signal=kind, rule='audit')
    if atr is not None:
        row['indicators'] = {'atr10': D(atr)}
    return row

def flat(sym, day, price):
    p = D(str(price))
    return Bar(symbol=sym, date=day, open=p, high=p, low=p, close=p)

def ibars(sym, rows):
    # Explicit times, so gaps in data are visible.
    return [IBar(sym, datetime(2026, 10, 2, hh, mm, tzinfo=NY),
                 *[D(str(x)) for x in prices], 3000)
            for hh, mm, prices in rows]

def standard(sym='X', tail=None):
    rows = [(9,30,(103,104,102.5,103.5)),
            (9,35,(103.5,104.6,103.4,104.5)),
            (9,40,(104.6,105,104.5,104.8))]
    return ibars(sym, rows + (tail or []))

def adjusted_fetch(kind):
    def fetch(sym, start, end):
        ds = [DAY, MON, EX, END]
        rows = []
        for d in ds:
            if not start <= d <= end:
                continue
            raw = 100 if d < EX else (50 if kind == 'split' else 99)
            factor = (D('0.5') if kind == 'split' else D('0.99')) if d < EX <= end else D('1')
            p = float(D(raw) * factor)
            rows.append((d,p,p,p,p,2 if kind == 'split' and d == EX else 0,
                         1 if kind == 'dividend' and d == EX else 0))
        return pd.DataFrame([r[1:] for r in rows],
             index=pd.DatetimeIndex([pd.Timestamp(r[0], tz=NY) for r in rows]),
             columns=['Open','High','Low','Close','Stock Splits','Dividends'])
    return fetch

def one_signal(rule, prices, start=None, end=None, **kwargs):
    return [signal('X', DAY)] if start <= DAY <= end else []

def nightly(root, d, fetch, first=False):
    args = dict(paper_start=DAY, symbols=['X'], portfolios=['sma50_200']) if first else {}
    return daily.run_live(root, datetime(d.year,d.month,d.day,19,tzinfo=NY), fetch=fetch, **args)

@pytest.mark.parametrize('kind', ['split','dividend'])
def test_catchup_uses_traded_prices_not_later_adjusted_history(tmp_path, monkeypatch, kind):
    monkeypatch.setattr(daily, 'signal_rows', one_signal)
    fetch = adjusted_fetch(kind)
    a,b = tmp_path/'incremental', tmp_path/'catchup'
    nightly(a, DAY, fetch, True)
    nightly(a, MON, fetch)
    incremental = nightly(a, END, fetch).portfolios[0].result
    catchup = nightly(b, END, fetch, True).portfolios[0].result
    assert catchup.fills == incremental.fills
    assert catchup.snapshots == incremental.snapshots


def test_pending_atr_entry_normalizes_signal_atr_on_split():
    ps = InMemoryPriceSource([flat('X',DAY,100), flat('X',MON,50)])
    cfg = EngineConfig(risk=RiskConfig(stop_atr_multiple=D('4')))
    split = CorporateAction(symbol='X',date=MON,kind='split',value=D('2'))
    r = run(ListSignalSource([signal('X',DAY,atr='2')]).alerts(), ps, cfg, [split])
    # Pre-split ATR 2 is post-split ATR 1. 50.025 - 4*1 rounds to 46.02.
    assert r.fills[0].stop_price == D('46.02')


def test_orb_does_not_invent_a_close_for_truncated_session():
    r = simulate_day(DAY, {'X':standard()}, {'X':CTX}, D('10000'))
    # A 09:45 data outage is not a 16:00 closing auction.
    assert not any(t.exit_reason == 'close' and t.exit_ts.time().hour < 15 for t in r.trades)


def test_orb_target_gap_has_priority_over_later_intrabar_stop():
    b = standard(tail=[(9,45,(110,112,101,105)), (15,55,(105,105,105,105))])
    r = simulate_day(DAY, {'X':b}, {'X':CTX}, D('10000'))
    t, = r.trades
    assert (t.exit_reason,t.exit_raw) == ('target',D('110'))


def test_orb_position_cap_uses_current_equity_after_loss():
    # A loses 19*(104.6-102.5) = 39.9 at 09:45; B buys at 09:50.
    a = standard('A', [(9,45,(104.8,105,102,103)), (15,55,(103,103,103,103))])
    b = ibars('B',[(9,30,(98,99,97.5,98.5)), (9,35,(98.5,99,98,98.5)),
                  (9,40,(98.5,99,98,98.5)), (9,45,(98.5,100,98,99.5)),
                  (9,50,(100,101,99,100)), (15,55,(100,100,100,100))])
    r = simulate_day(DAY, {'A':a,'B':b}, {'A':CTX,'B':CTX},D('10000'),OrbConfig(fees=ZERO))
    ta = next(t for t in r.trades if t.symbol=='A')
    tb = next(t for t in r.trades if t.symbol=='B')
    assert ta.pnl == D('-39.9')
    assert tb.qty * tb.entry_price <= D('0.2')*(D('10000')+ta.pnl)


def test_daily_entry_limit_is_enforced_on_fill_day():
    # A/B/C lack Monday rows, so Friday's pending entries all join D on Tuesday.
    rows = [flat(s,d,100) for s in ['A','B','C'] for d in [DAY,EX]]
    rows += [flat('D',d,100) for d in [MON,EX]]
    alerts = [signal(s,DAY) for s in ['A','B','C']] + [signal('D',MON)]
    r = run(ListSignalSource(alerts).alerts(),InMemoryPriceSource(rows))
    assert sum(f.side=='BUY' and f.fill_date==EX for f in r.fills) <= 3


def test_daily_retry_after_crash_does_not_duplicate_prices(tmp_path,monkeypatch):
    def crash(*args,**kwargs):
        raise RuntimeError('process died after price/action append')
    monkeypatch.setattr(daily,'signal_rows',crash)
    with pytest.raises(RuntimeError):
        nightly(tmp_path,DAY,adjusted_fetch('dividend'),True)
    monkeypatch.setattr(daily,'signal_rows',one_signal)
    # Must recover the already appended row; currently raises duplicate-bars ValueError.
    nightly(tmp_path,DAY,adjusted_fetch('dividend'),True)
    assert len(list(CsvPriceSource(tmp_path/'live'/'prices.csv').bars())) == 1


def test_orb_transient_download_failure_does_not_skip_session_forever(tmp_path):
    def no_data(*args):
        return pd.DataFrame()
    _,_,missing = run_orb_live(tmp_path,DAY,start=DAY,fetch_5m=no_data,
                              fetch_daily=adjusted_fetch('dividend'),universe=['X'])
    assert missing == ['X']
    calls=[]
    def recovered(*args):
        calls.append(args)
        bars=standard(tail=[(15,55,(104.8,104.8,104.8,104.8))])
        return pd.DataFrame([(float(b.open),float(b.high),float(b.low),float(b.close),b.volume) for b in bars],
                 index=pd.DatetimeIndex([b.ts for b in bars]),columns=['Open','High','Low','Close','Volume'])
    _,added,_ = run_orb_live(tmp_path,DAY,fetch_5m=recovered,
                            fetch_daily=adjusted_fetch('dividend'))
    assert calls and added == [DAY]


def test_benchmark_return_includes_first_day_costs_and_price_move():
    ps=InMemoryPriceSource([
        Bar(symbol='SPY',date=DAY,open=D('100'),high=D('110'),low=D('100'),close=D('110')),
        flat('SPY',MON,110)])
    dates,curve,costs=buy_and_hold(ps,['SPY'],D('10000'))
    stats=curve_stats(dates,curve)
    # Actual benchmark buys 99 shares at 100.05, ending equity 10980.097525.
    assert stats.total_return == pytest.approx(curve[-1]/10000-1)
