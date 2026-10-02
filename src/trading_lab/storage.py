"""SQLite persistence (spec section 8), stdlib sqlite3 only.

Everything is append-only except `positions`, which is a snapshot of current
holdings and is rewritten on every save. Decimals are stored as TEXT so they
round-trip exactly.
"""

from __future__ import annotations

import sqlite3
from datetime import date
from decimal import Decimal
from pathlib import Path

from .engine import EngineResult
from .models import EquitySnapshot, FillRecord, Position

SCHEMA = """
CREATE TABLE IF NOT EXISTS alerts (
    id            INTEGER PRIMARY KEY,
    received_at   TEXT NOT NULL,
    raw_payload   TEXT NOT NULL,
    symbol        TEXT,
    timeframe     TEXT,
    bar_time      TEXT,
    close         TEXT,
    signal        TEXT,
    rule          TEXT,
    status        TEXT NOT NULL CHECK (status IN ('accepted','rejected','duplicate')),
    reject_reason TEXT
);
CREATE TABLE IF NOT EXISTS decisions (
    id              INTEGER PRIMARY KEY,
    alert_id        INTEGER NOT NULL REFERENCES alerts(id),
    decision_date   TEXT NOT NULL,
    proposed_action TEXT NOT NULL,
    accepted        INTEGER NOT NULL,
    reason          TEXT NOT NULL,
    rule_snapshot   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS orders (
    id            INTEGER PRIMARY KEY,
    decision_id   INTEGER REFERENCES decisions(id),  -- NULL for protective-stop exits
    origin        TEXT NOT NULL CHECK (origin IN ('signal','stop')),
    symbol        TEXT NOT NULL,
    side          TEXT NOT NULL CHECK (side IN ('BUY','SELL')),
    qty           INTEGER,
    created_at    TEXT NOT NULL,
    status        TEXT NOT NULL,
    reject_reason TEXT
);
CREATE TABLE IF NOT EXISTS fills (
    id          INTEGER PRIMARY KEY,
    order_id    INTEGER NOT NULL REFERENCES orders(id),
    symbol      TEXT NOT NULL,
    side        TEXT NOT NULL,
    qty         INTEGER NOT NULL,
    fill_date   TEXT NOT NULL,
    raw_price   TEXT NOT NULL,
    fill_price  TEXT NOT NULL,
    commission  TEXT NOT NULL,
    slippage    TEXT NOT NULL,
    stop_price  TEXT  -- BUY only: protective stop set at entry
);
CREATE TABLE IF NOT EXISTS positions (
    symbol     TEXT PRIMARY KEY,
    qty        INTEGER NOT NULL CHECK (qty > 0),
    avg_price  TEXT NOT NULL,
    stop_price TEXT NOT NULL,
    opened_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS corporate_actions (
    symbol      TEXT NOT NULL,
    date        TEXT NOT NULL,
    kind        TEXT NOT NULL CHECK (kind IN ('split','dividend')),
    value       TEXT NOT NULL,
    qty_before  INTEGER NOT NULL,
    qty_after   INTEGER NOT NULL,
    cash        TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS equity_snapshots (
    date            TEXT PRIMARY KEY,
    cash            TEXT NOT NULL,
    positions_value TEXT NOT NULL,
    equity          TEXT NOT NULL
);
"""


def connect(path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    return conn


def save_result(conn: sqlite3.Connection, result: EngineResult, received_at: str) -> None:
    """Persist one full replay into an empty database (one replay = one DB in M1)."""
    if conn.execute("SELECT COUNT(*) FROM alerts").fetchone()[0]:
        raise RuntimeError("database already contains a run; replay into a fresh file")
    with conn:
        for a in result.alerts:
            s = a.signal
            conn.execute(
                "INSERT INTO alerts VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (a.id, received_at, a.raw_payload,
                 s and s.symbol, s and s.timeframe, s and s.bar_time.isoformat(),
                 s and str(s.close), s and s.signal, s and s.rule, a.status, a.reject_reason))
        conn.executemany(
            "INSERT INTO decisions VALUES (?,?,?,?,?,?,?)",
            [(d.id, d.alert_id, d.decision_date.isoformat(), d.proposed_action, int(d.accepted),
              d.reason, d.rule_snapshot) for d in result.decisions])
        conn.executemany(
            "INSERT INTO orders VALUES (?,?,?,?,?,?,?,?,?)",
            [(o.id, o.decision_id, o.origin, o.symbol, o.side, o.qty, o.created_on.isoformat(),
              o.status, o.reject_reason) for o in result.orders])
        conn.executemany(
            "INSERT INTO fills VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [(f.id, f.order_id, f.symbol, f.side, f.qty, f.fill_date.isoformat(), str(f.raw_price),
              str(f.fill_price), str(f.commission), str(f.slippage),
              None if f.stop_price is None else str(f.stop_price)) for f in result.fills])
        conn.executemany(
            "INSERT INTO equity_snapshots VALUES (?,?,?,?)",
            [(s.date.isoformat(), str(s.cash), str(s.positions_value), str(s.equity))
             for s in result.snapshots])
        conn.executemany(
            "INSERT INTO corporate_actions VALUES (?,?,?,?,?,?,?)",
            [(x.action.symbol, x.action.date.isoformat(), x.action.kind, str(x.action.value),
              x.qty_before, x.qty_after, str(x.cash)) for x in result.applied_actions])
        conn.execute("DELETE FROM positions")
        conn.executemany(
            "INSERT INTO positions VALUES (?,?,?,?,?)",
            [(p.symbol, p.qty, str(p.avg_price), str(p.stop_price), p.opened_at.isoformat())
             for p in result.positions.values()])


def load_fills(conn: sqlite3.Connection) -> list[FillRecord]:
    rows = conn.execute(
        "SELECT id, order_id, symbol, side, qty, fill_date, raw_price, fill_price, commission,"
        " slippage, stop_price FROM fills ORDER BY id").fetchall()
    return [FillRecord(id=r[0], order_id=r[1], symbol=r[2], side=r[3], qty=r[4],
                       fill_date=date.fromisoformat(r[5]), raw_price=Decimal(r[6]),
                       fill_price=Decimal(r[7]), commission=Decimal(r[8]), slippage=Decimal(r[9]),
                       stop_price=None if r[10] is None else Decimal(r[10]))
            for r in rows]


def load_snapshots(conn: sqlite3.Connection) -> list[EquitySnapshot]:
    rows = conn.execute(
        "SELECT date, cash, positions_value, equity FROM equity_snapshots ORDER BY date").fetchall()
    return [EquitySnapshot(date=date.fromisoformat(r[0]), cash=Decimal(r[1]),
                           positions_value=Decimal(r[2]), equity=Decimal(r[3])) for r in rows]


def load_positions(conn: sqlite3.Connection) -> dict[str, Position]:
    rows = conn.execute(
        "SELECT symbol, qty, avg_price, stop_price, opened_at FROM positions").fetchall()
    return {r[0]: Position(symbol=r[0], qty=r[1], avg_price=Decimal(r[2]),
                           stop_price=Decimal(r[3]), opened_at=date.fromisoformat(r[4]))
            for r in rows}
