"""SQLite persistence for El Grande Stock Trader (watchlist, orders, runs, & local simulator)."""

from __future__ import annotations

from datetime import datetime
import sqlite3
from typing import Any

from storage import store as base_store

DEFAULT_WATCHLIST: tuple[tuple[str, str], ...] = (
    ("SPY", "S&P 500 Core Index ETF"),
    ("VOO", "Vanguard S&P 500 Low-Cost ETF"),
    ("SCHD", "US Dividend Equity Cash-Flow ETF"),
    ("QQQ", "Nasdaq-100 Growth ETF"),
    ("AAPL", "Apple Inc."),
    ("MSFT", "Microsoft Corp."),
    ("NVDA", "NVIDIA Corp."),
    ("XLE", "Energy Select Sector SPDR ETF"),
)

DDL = """
CREATE TABLE IF NOT EXISTS trading_watchlist (
    symbol TEXT PRIMARY KEY,
    label TEXT NOT NULL DEFAULT '',
    active INTEGER NOT NULL DEFAULT 1,
    last_price REAL NOT NULL DEFAULT 0.0,
    change_pct REAL NOT NULL DEFAULT 0.0,
    sma20 REAL NOT NULL DEFAULT 0.0,
    sma50 REAL NOT NULL DEFAULT 0.0,
    rsi14 REAL NOT NULL DEFAULT 50.0,
    last_signal TEXT NOT NULL DEFAULT 'HOLD',
    signal_reason TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS trading_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'sim',
    strategy TEXT NOT NULL DEFAULT 'momentum_sma',
    notional_usd REAL NOT NULL DEFAULT 0.0,
    qty REAL NOT NULL DEFAULT 0.0,
    fill_price REAL NOT NULL DEFAULT 0.0,
    status TEXT NOT NULL DEFAULT 'filled',
    broker_order_id TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS trading_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'sim',
    scanned_count INTEGER NOT NULL DEFAULT 0,
    orders_count INTEGER NOT NULL DEFAULT 0,
    blocked_count INTEGER NOT NULL DEFAULT 0,
    outcome TEXT NOT NULL DEFAULT 'ok',
    detail TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL,
    ended_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS trading_sim_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    cash REAL NOT NULL DEFAULT 25000.0,
    starting_equity REAL NOT NULL DEFAULT 25000.0,
    day_start_equity REAL NOT NULL DEFAULT 25000.0,
    day_date TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS trading_sim_positions (
    symbol TEXT PRIMARY KEY,
    qty REAL NOT NULL DEFAULT 0.0,
    avg_entry_price REAL NOT NULL DEFAULT 0.0,
    last_price REAL NOT NULL DEFAULT 0.0,
    opened_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_trading_orders_created ON trading_orders(created_at);
CREATE INDEX IF NOT EXISTS idx_trading_orders_symbol ON trading_orders(symbol);
"""


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def connect() -> sqlite3.Connection:
    conn = base_store.connect()
    conn.row_factory = sqlite3.Row
    ensure_tables(conn)
    return conn


def ensure_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(DDL)
    ts = _now()
    today = ts[:10]
    row = conn.execute("SELECT id FROM trading_sim_state WHERE id = 1").fetchone()
    if not row:
        conn.execute(
            """INSERT INTO trading_sim_state (id, cash, starting_equity, day_start_equity, day_date, updated_at)
               VALUES (1, 25000.0, 25000.0, 25000.0, ?, ?)""",
            (today, ts),
        )
    wl_count = conn.execute("SELECT COUNT(*) FROM trading_watchlist").fetchone()[0]
    if wl_count == 0:
        for sym, label in DEFAULT_WATCHLIST:
            conn.execute(
                "INSERT OR IGNORE INTO trading_watchlist (symbol, label, active, updated_at) VALUES (?, ?, 1, ?)",
                (sym, label, ts),
            )
    conn.commit()


def clean_symbol(raw: str) -> str:
    sym = "".join(ch for ch in str(raw or "").upper().strip() if ch.isalnum() or ch in (".", "-"))
    return sym[:10]


def list_watchlist(conn: sqlite3.Connection, *, active_only: bool = False) -> list[dict[str, Any]]:
    ensure_tables(conn)
    sql = "SELECT * FROM trading_watchlist"
    if active_only:
        sql += " WHERE active = 1"
    sql += " ORDER BY CASE last_signal WHEN 'BUY' THEN 0 WHEN 'SELL' THEN 1 ELSE 2 END, symbol ASC"
    return [dict(r) for r in conn.execute(sql).fetchall()]


def upsert_watchlist_symbol(conn: sqlite3.Connection, symbol: str, label: str = "") -> str:
    ensure_tables(conn)
    sym = clean_symbol(symbol)
    if not sym:
        raise ValueError("Valid ticker symbol is required (e.g. SPY, AAPL)")
    ts = _now()
    conn.execute(
        """INSERT INTO trading_watchlist (symbol, label, active, updated_at)
           VALUES (?, ?, 1, ?)
           ON CONFLICT(symbol) DO UPDATE SET
             label = CASE WHEN excluded.label != '' THEN excluded.label ELSE label END,
             active = 1,
             updated_at = excluded.updated_at""",
        (sym, str(label or "")[:80], ts),
    )
    conn.commit()
    return sym


def remove_watchlist_symbol(conn: sqlite3.Connection, symbol: str) -> None:
    ensure_tables(conn)
    sym = clean_symbol(symbol)
    if sym:
        conn.execute("DELETE FROM trading_watchlist WHERE symbol = ?", (sym,))
        conn.commit()


def update_watchlist_quote(
    conn: sqlite3.Connection,
    symbol: str,
    *,
    last_price: float,
    change_pct: float,
    sma20: float,
    sma50: float,
    rsi14: float,
    signal: str,
    reason: str,
) -> None:
    ensure_tables(conn)
    ts = _now()
    sym = clean_symbol(symbol)
    conn.execute(
        """UPDATE trading_watchlist
           SET last_price = ?, change_pct = ?, sma20 = ?, sma50 = ?, rsi14 = ?,
               last_signal = ?, signal_reason = ?, updated_at = ?
           WHERE symbol = ?""",
        (
            round(float(last_price), 4),
            round(float(change_pct), 2),
            round(float(sma20), 4),
            round(float(sma50), 4),
            round(float(rsi14), 2),
            str(signal or "HOLD").upper()[:12],
            str(reason or "")[:240],
            ts,
            sym,
        ),
    )
    # Keep simulator position mark-to-market price fresh too
    conn.execute(
        "UPDATE trading_sim_positions SET last_price = ?, updated_at = ? WHERE symbol = ?",
        (round(float(last_price), 4), ts, sym),
    )
    conn.commit()


def record_order(
    conn: sqlite3.Connection,
    *,
    symbol: str,
    side: str,
    mode: str,
    strategy: str,
    notional_usd: float,
    qty: float,
    fill_price: float,
    status: str,
    broker_order_id: str = "",
    reason: str = "",
) -> int:
    ensure_tables(conn)
    cur = conn.execute(
        """INSERT INTO trading_orders
           (symbol, side, mode, strategy, notional_usd, qty, fill_price, status, broker_order_id, reason, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            clean_symbol(symbol),
            str(side).lower(),
            str(mode).lower(),
            str(strategy),
            round(float(notional_usd), 2),
            round(float(qty), 6),
            round(float(fill_price), 4),
            str(status),
            str(broker_order_id)[:80],
            str(reason)[:300],
            _now(),
        ),
    )
    conn.commit()
    return int(cur.lastrowid)


def list_orders(conn: sqlite3.Connection, *, limit: int = 40) -> list[dict[str, Any]]:
    ensure_tables(conn)
    rows = conn.execute(
        "SELECT * FROM trading_orders ORDER BY id DESC LIMIT ?",
        (max(1, int(limit)),),
    ).fetchall()
    return [dict(r) for r in rows]


def orders_today_count(conn: sqlite3.Connection, *, mode: str = "") -> int:
    ensure_tables(conn)
    today = datetime.now().strftime("%Y-%m-%d")
    if mode:
        row = conn.execute(
            "SELECT COUNT(*) FROM trading_orders WHERE created_at LIKE ? AND mode = ? AND status NOT IN ('rejected', 'blocked')",
            (f"{today}%", mode),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT COUNT(*) FROM trading_orders WHERE created_at LIKE ? AND status NOT IN ('rejected', 'blocked')",
            (f"{today}%",),
        ).fetchone()
    return int(row[0]) if row else 0


def record_run(
    conn: sqlite3.Connection,
    *,
    kind: str,
    mode: str,
    scanned_count: int = 0,
    orders_count: int = 0,
    blocked_count: int = 0,
    outcome: str = "ok",
    detail: str = "",
    started_at: str | None = None,
    ended_at: str | None = None,
) -> int:
    ensure_tables(conn)
    st = started_at or _now()
    en = ended_at or _now()
    cur = conn.execute(
        """INSERT INTO trading_runs
           (kind, mode, scanned_count, orders_count, blocked_count, outcome, detail, started_at, ended_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (kind, mode, int(scanned_count), int(orders_count), int(blocked_count), outcome, str(detail)[:300], st, en),
    )
    conn.commit()
    return int(cur.lastrowid)


def recent_runs(conn: sqlite3.Connection, *, limit: int = 12) -> list[dict[str, Any]]:
    ensure_tables(conn)
    rows = conn.execute("SELECT * FROM trading_runs ORDER BY id DESC LIMIT ?", (max(1, int(limit)),)).fetchall()
    return [dict(r) for r in rows]


# --- Local Cash-Only Paper Simulator Helpers ---

def sim_list_positions(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    ensure_tables(conn)
    rows = conn.execute("SELECT * FROM trading_sim_positions WHERE qty > 0.000001 ORDER BY symbol ASC").fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        qty = float(d["qty"])
        entry = float(d["avg_entry_price"])
        cur = float(d["last_price"] or entry)
        mv = qty * cur
        cost = qty * entry
        pnl = mv - cost
        pnl_pct = (pnl / cost * 100.0) if cost > 0 else 0.0
        out.append({
            "symbol": d["symbol"],
            "qty": round(qty, 6),
            "avg_entry_price": round(entry, 4),
            "current_price": round(cur, 4),
            "market_value": round(mv, 2),
            "unrealized_pl": round(pnl, 2),
            "unrealized_plpc": round(pnl_pct, 2),
        })
    return out


def sim_get_account(conn: sqlite3.Connection) -> dict[str, Any]:
    ensure_tables(conn)
    st = dict(conn.execute("SELECT * FROM trading_sim_state WHERE id = 1").fetchone())
    positions = sim_list_positions(conn)
    pos_val = sum(p["market_value"] for p in positions)
    cash = float(st["cash"])
    equity = round(cash + pos_val, 2)
    today = datetime.now().strftime("%Y-%m-%d")
    day_start = float(st["day_start_equity"] or equity)
    if st.get("day_date") != today:
        day_start = equity
        conn.execute(
            "UPDATE trading_sim_state SET day_start_equity = ?, day_date = ?, updated_at = ? WHERE id = 1",
            (equity, today, _now()),
        )
        conn.commit()
    day_pl = round(equity - day_start, 2)
    day_pl_pct = round((day_pl / day_start * 100.0), 2) if day_start > 0 else 0.0
    total_pl = round(equity - float(st["starting_equity"] or 25000.0), 2)
    return {
        "mode": "sim",
        "connected": True,
        "account_label": "Built-In Cash Simulator ($25k Paper)",
        "cash": round(cash, 2),
        "buying_power": round(cash, 2),
        "equity": equity,
        "last_equity": round(day_start, 2),
        "day_pl": day_pl,
        "day_pl_pct": day_pl_pct,
        "total_pl": total_pl,
        "positions_count": len(positions),
    }


def sim_buy(conn: sqlite3.Connection, symbol: str, notional_usd: float, price: float) -> dict[str, Any]:
    ensure_tables(conn)
    sym = clean_symbol(symbol)
    if price <= 0 or notional_usd <= 0:
        raise ValueError("Price and order dollar amount must be positive")
    st = conn.execute("SELECT cash FROM trading_sim_state WHERE id = 1").fetchone()
    cash = float(st["cash"])
    if notional_usd > cash:
        raise ValueError(f"Insufficient simulator cash (${cash:,.2f} available)")
    qty = notional_usd / price
    ts = _now()
    existing = conn.execute("SELECT qty, avg_entry_price FROM trading_sim_positions WHERE symbol = ?", (sym,)).fetchone()
    if existing and float(existing["qty"]) > 0:
        old_qty = float(existing["qty"])
        old_entry = float(existing["avg_entry_price"])
        new_qty = old_qty + qty
        new_avg = ((old_qty * old_entry) + notional_usd) / new_qty
        conn.execute(
            "UPDATE trading_sim_positions SET qty = ?, avg_entry_price = ?, last_price = ?, updated_at = ? WHERE symbol = ?",
            (new_qty, new_avg, price, ts, sym),
        )
    else:
        conn.execute(
            """INSERT OR REPLACE INTO trading_sim_positions (symbol, qty, avg_entry_price, last_price, opened_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (sym, qty, price, price, ts, ts),
        )
    conn.execute("UPDATE trading_sim_state SET cash = ?, updated_at = ? WHERE id = 1", (cash - notional_usd, ts))
    conn.commit()
    return {"symbol": sym, "qty": round(qty, 6), "fill_price": round(price, 4), "notional_usd": round(notional_usd, 2)}


def sim_sell_all(conn: sqlite3.Connection, symbol: str, price: float) -> dict[str, Any]:
    ensure_tables(conn)
    sym = clean_symbol(symbol)
    pos = conn.execute("SELECT qty, avg_entry_price, last_price FROM trading_sim_positions WHERE symbol = ?", (sym,)).fetchone()
    if not pos or float(pos["qty"]) <= 0:
        raise ValueError(f"No open simulator position in {sym}")
    qty = float(pos["qty"])
    fill = price if price > 0 else float(pos["last_price"] or pos["avg_entry_price"])
    proceeds = qty * fill
    ts = _now()
    st = conn.execute("SELECT cash FROM trading_sim_state WHERE id = 1").fetchone()
    conn.execute("UPDATE trading_sim_state SET cash = ?, updated_at = ? WHERE id = 1", (float(st["cash"]) + proceeds, ts))
    conn.execute("DELETE FROM trading_sim_positions WHERE symbol = ?", (sym,))
    conn.commit()
    return {"symbol": sym, "qty": round(qty, 6), "fill_price": round(fill, 4), "notional_usd": round(proceeds, 2)}


def sim_reset(conn: sqlite3.Connection, starting_cash: float = 25000.0) -> None:
    ensure_tables(conn)
    ts = _now()
    amt = max(1000.0, float(starting_cash))
    conn.execute("DELETE FROM trading_sim_positions")
    conn.execute(
        "UPDATE trading_sim_state SET cash = ?, starting_equity = ?, day_start_equity = ?, day_date = ?, updated_at = ? WHERE id = 1",
        (amt, amt, amt, ts[:10], ts),
    )
    conn.commit()
