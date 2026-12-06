"""SQLite persistence for El Grande Stock Trader (watchlist, live movers, orders, Long/Short simulator & trailing stops)."""

from __future__ import annotations

from datetime import datetime
import sqlite3
from typing import Any

from storage import store as base_store

DEFAULT_WATCHLIST: tuple[tuple[str, str], ...] = (
    ("SPY", "S&P 500 Core Index ETF"),
    ("QQQ", "Nasdaq-100 Growth ETF"),
    ("TQQQ", "3x Bull Nasdaq-100 (Short-Term)"),
    ("SQQQ", "3x Inverse Nasdaq-100 (Short Proxy)"),
    ("SOXL", "3x Bull Semiconductors"),
    ("SOXS", "3x Inverse Semiconductors"),
    ("NVDA", "NVIDIA Corp."),
    ("TSLA", "Tesla Inc."),
    ("SCHD", "US Dividend Equity ETF (Long-Term)"),
    ("VOO", "Vanguard S&P 500 ETF (Long-Term)"),
)

DDL = """
CREATE TABLE IF NOT EXISTS trading_watchlist (
    symbol TEXT PRIMARY KEY,
    label TEXT NOT NULL DEFAULT '',
    active INTEGER NOT NULL DEFAULT 1,
    is_mover INTEGER NOT NULL DEFAULT 0,
    last_price REAL NOT NULL DEFAULT 0.0,
    change_pct REAL NOT NULL DEFAULT 0.0,
    sma20 REAL NOT NULL DEFAULT 0.0,
    sma50 REAL NOT NULL DEFAULT 0.0,
    vwap REAL NOT NULL DEFAULT 0.0,
    rvol REAL NOT NULL DEFAULT 1.0,
    atr_pct REAL NOT NULL DEFAULT 0.0,
    rsi14 REAL NOT NULL DEFAULT 50.0,
    conviction INTEGER NOT NULL DEFAULT 0,
    last_signal TEXT NOT NULL DEFAULT 'HOLD',
    signal_reason TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS trading_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'sim',
    strategy TEXT NOT NULL DEFAULT 'intraday_scalp_both',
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
    cash REAL NOT NULL DEFAULT 1.0,
    starting_equity REAL NOT NULL DEFAULT 1.0,
    day_start_equity REAL NOT NULL DEFAULT 1.0,
    day_date TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS trading_profit_sweeps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mode TEXT NOT NULL DEFAULT 'sim',
    equity_before REAL NOT NULL DEFAULT 0.0,
    swept_usd REAL NOT NULL DEFAULT 0.0,
    retained_base_usd REAL NOT NULL DEFAULT 1.0,
    target_usd REAL NOT NULL DEFAULT 100.0,
    action TEXT NOT NULL DEFAULT 'flatten_sweep_pause',
    status TEXT NOT NULL DEFAULT 'swept',
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS trading_sim_positions (
    symbol TEXT PRIMARY KEY,
    side TEXT NOT NULL DEFAULT 'long',
    qty REAL NOT NULL DEFAULT 0.0,
    avg_entry_price REAL NOT NULL DEFAULT 0.0,
    last_price REAL NOT NULL DEFAULT 0.0,
    peak_price REAL NOT NULL DEFAULT 0.0,
    opened_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS trading_position_peaks (
    symbol TEXT PRIMARY KEY,
    side TEXT NOT NULL DEFAULT 'long',
    peak_price REAL NOT NULL DEFAULT 0.0,
    updated_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS trading_macro_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    regime TEXT NOT NULL DEFAULT 'BALANCED',
    summary TEXT NOT NULL DEFAULT '',
    vix REAL NOT NULL DEFAULT 16.0,
    vol_stop_mult REAL NOT NULL DEFAULT 1.0,
    macro_json TEXT NOT NULL DEFAULT '{}',
    sec_8k_json TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_trading_orders_created ON trading_orders(created_at);
CREATE INDEX IF NOT EXISTS idx_trading_orders_symbol ON trading_orders(symbol);
"""

_WL_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("is_mover", "INTEGER NOT NULL DEFAULT 0"),
    ("vwap", "REAL NOT NULL DEFAULT 0.0"),
    ("rvol", "REAL NOT NULL DEFAULT 1.0"),
    ("atr_pct", "REAL NOT NULL DEFAULT 0.0"),
    ("conviction", "INTEGER NOT NULL DEFAULT 0"),
    ("intel_score", "INTEGER NOT NULL DEFAULT 0"),
    ("catalyst_summary", "TEXT NOT NULL DEFAULT ''"),
    ("days_to_cover", "REAL NOT NULL DEFAULT 0.0"),
    ("sector", "TEXT NOT NULL DEFAULT ''"),
)

_POS_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("side", "TEXT NOT NULL DEFAULT 'long'"),
    ("peak_price", "REAL NOT NULL DEFAULT 0.0"),
)


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def connect() -> sqlite3.Connection:
    conn = base_store.connect()
    conn.row_factory = sqlite3.Row
    ensure_tables(conn)
    return conn


def ensure_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(DDL)
    wl_cols = {r[1] for r in conn.execute("PRAGMA table_info(trading_watchlist)").fetchall()}
    for col, coldef in _WL_MIGRATIONS:
        if col not in wl_cols:
            conn.execute(f"ALTER TABLE trading_watchlist ADD COLUMN {col} {coldef}")
    pos_cols = {r[1] for r in conn.execute("PRAGMA table_info(trading_sim_positions)").fetchall()}
    for col, coldef in _POS_MIGRATIONS:
        if col not in pos_cols:
            conn.execute(f"ALTER TABLE trading_sim_positions ADD COLUMN {col} {coldef}")

    ts = _now()
    today = ts[:10]
    row = conn.execute("SELECT id FROM trading_sim_state WHERE id = 1").fetchone()
    if not row:
        conn.execute(
            """INSERT INTO trading_sim_state (id, cash, starting_equity, day_start_equity, day_date, updated_at)
               VALUES (1, 1.0, 1.0, 1.0, ?, ?)""",
            (today, ts),
        )
    wl_count = conn.execute("SELECT COUNT(*) FROM trading_watchlist").fetchone()[0]
    if wl_count == 0:
        for sym, label in DEFAULT_WATCHLIST:
            conn.execute(
                "INSERT OR IGNORE INTO trading_watchlist (symbol, label, active, is_mover, updated_at) VALUES (?, ?, 1, 0, ?)",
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
    sql += (
        " ORDER BY CASE last_signal WHEN 'BUY' THEN 0 WHEN 'SHORT' THEN 1 WHEN 'SELL' THEN 2 ELSE 3 END,"
        " ABS(conviction) DESC, symbol ASC"
    )
    return [dict(r) for r in conn.execute(sql).fetchall()]


def upsert_watchlist_symbol(conn: sqlite3.Connection, symbol: str, label: str = "", *, is_mover: bool = False) -> str:
    ensure_tables(conn)
    sym = clean_symbol(symbol)
    if not sym:
        raise ValueError("Valid ticker symbol is required (e.g. SPY, NVDA, SQQQ)")
    ts = _now()
    conn.execute(
        """INSERT INTO trading_watchlist (symbol, label, active, is_mover, updated_at)
           VALUES (?, ?, 1, ?, ?)
           ON CONFLICT(symbol) DO UPDATE SET
             label = CASE WHEN excluded.label != '' THEN excluded.label ELSE label END,
             active = 1,
             updated_at = excluded.updated_at""",
        (sym, str(label or "")[:80], 1 if is_mover else 0, ts),
    )
    conn.commit()
    return sym


def clear_stale_movers(conn: sqlite3.Connection, keep_symbols: set[str]) -> None:
    """Keep auto-discovered mover list lean while preserving user-pinned watchlist symbols & open positions."""
    ensure_tables(conn)
    rows = conn.execute("SELECT symbol FROM trading_watchlist WHERE is_mover = 1").fetchall()
    for r in rows:
        sym = r["symbol"]
        if sym not in keep_symbols:
            conn.execute("DELETE FROM trading_watchlist WHERE symbol = ? AND is_mover = 1", (sym,))
    conn.commit()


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
    vwap: float = 0.0,
    rvol: float = 1.0,
    atr_pct: float = 0.0,
    conviction: int = 0,
    intel_score: int = 0,
    catalyst_summary: str = "",
    days_to_cover: float = 0.0,
    sector: str = "",
) -> None:
    ensure_tables(conn)
    ts = _now()
    sym = clean_symbol(symbol)
    px = round(float(last_price), 4)
    conn.execute(
        """UPDATE trading_watchlist
           SET last_price = ?, change_pct = ?, sma20 = ?, sma50 = ?,
               vwap = ?, rvol = ?, atr_pct = ?, rsi14 = ?, conviction = ?,
               intel_score = ?, catalyst_summary = ?, days_to_cover = ?, sector = ?,
               last_signal = ?, signal_reason = ?, updated_at = ?
           WHERE symbol = ?""",
        (
            px,
            round(float(change_pct), 2),
            round(float(sma20), 4),
            round(float(sma50), 4),
            round(float(vwap), 4),
            round(float(rvol), 2),
            round(float(atr_pct), 2),
            round(float(rsi14), 2),
            int(conviction),
            int(intel_score),
            str(catalyst_summary or "")[:260],
            round(float(days_to_cover), 2),
            str(sector or "")[:60],
            str(signal or "HOLD").upper()[:12],
            str(reason or "")[:240],
            ts,
            sym,
        ),
    )
    # Keep simulator position mark-to-market price & favorable peak fresh
    pos = conn.execute("SELECT side, peak_price FROM trading_sim_positions WHERE symbol = ?", (sym,)).fetchone()
    if pos:
        side = str(pos["side"] or "long")
        prev_pk = float(pos["peak_price"] or px)
        new_pk = max(prev_pk, px) if side == "long" else min(prev_pk, px) if prev_pk > 0 else px
        conn.execute(
            "UPDATE trading_sim_positions SET last_price = ?, peak_price = ?, updated_at = ? WHERE symbol = ?",
            (px, new_pk, ts, sym),
        )
    conn.commit()


def update_position_peak(conn: sqlite3.Connection, symbol: str, side: str, current_price: float) -> float:
    """Track highest price (for longs) or lowest price (for shorts) for trailing-stop protection."""
    ensure_tables(conn)
    sym = clean_symbol(symbol)
    s = "short" if str(side).lower() == "short" else "long"
    px = float(current_price)
    if px <= 0:
        return 0.0
    row = conn.execute("SELECT side, peak_price FROM trading_position_peaks WHERE symbol = ?", (sym,)).fetchone()
    if not row or str(row["side"]) != s or float(row["peak_price"] or 0.0) <= 0:
        peak = px
    else:
        prev = float(row["peak_price"])
        peak = max(prev, px) if s == "long" else min(prev, px)
    conn.execute(
        """INSERT INTO trading_position_peaks (symbol, side, peak_price, updated_at)
           VALUES (?, ?, ?, ?)
           ON CONFLICT(symbol) DO UPDATE SET side = excluded.side, peak_price = excluded.peak_price, updated_at = excluded.updated_at""",
        (sym, s, round(peak, 4), _now()),
    )
    conn.commit()
    return round(peak, 4)


def clear_position_peak(conn: sqlite3.Connection, symbol: str) -> None:
    ensure_tables(conn)
    conn.execute("DELETE FROM trading_position_peaks WHERE symbol = ?", (clean_symbol(symbol),))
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
    rows = conn.execute("SELECT * FROM trading_orders ORDER BY id DESC LIMIT ?", (max(1, int(limit)),)).fetchall()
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


# --- Two-Way (LONG & SHORT) Local Simulator Helpers ---

def sim_list_positions(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    ensure_tables(conn)
    rows = conn.execute("SELECT * FROM trading_sim_positions WHERE qty > 0.000001 ORDER BY symbol ASC").fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        side = str(d.get("side") or "long").lower()
        qty = float(d["qty"])
        entry = float(d["avg_entry_price"])
        cur = float(d["last_price"] or entry)
        cost = qty * entry
        if side == "short":
            pnl = (entry - cur) * qty
            mv = max(0.0, cost + pnl)  # collateral + unrealized P&L
        else:
            mv = qty * cur
            pnl = mv - cost
        pnl_pct = (pnl / cost * 100.0) if cost > 0 else 0.0
        out.append({
            "symbol": d["symbol"],
            "side": side,
            "qty": round(qty, 6),
            "avg_entry_price": round(entry, 4),
            "current_price": round(cur, 4),
            "peak_price": round(float(d.get("peak_price") or cur), 4),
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
    starting = float(st["starting_equity"] or 100.0)
    total_pl = round(equity - starting, 2)
    total_pl_pct = round((total_pl / starting * 100.0), 2) if starting > 0 else 0.0
    return {
        "mode": "sim",
        "connected": True,
        "account_label": f"Built-In 2-Way Simulator (Start ${starting:,.2f})",
        "cash": round(cash, 2),
        "buying_power": round(cash, 2),
        "equity": equity,
        "starting_equity": round(starting, 2),
        "last_equity": round(day_start, 2),
        "day_pl": day_pl,
        "day_pl_pct": day_pl_pct,
        "total_pl": total_pl,
        "total_pl_pct": total_pl_pct,
        "positions_count": len(positions),
    }


def sim_open_position(conn: sqlite3.Connection, symbol: str, notional_usd: float, price: float, *, side: str = "long") -> dict[str, Any]:
    ensure_tables(conn)
    sym = clean_symbol(symbol)
    s = "short" if str(side).lower() == "short" else "long"
    if price <= 0 or notional_usd <= 0:
        raise ValueError("Price and order dollar amount must be positive")
    st = conn.execute("SELECT cash FROM trading_sim_state WHERE id = 1").fetchone()
    cash = float(st["cash"])
    if notional_usd > cash + 1e-6:
        raise ValueError(f"Insufficient simulator cash (${cash:,.2f} available)")
    notional_usd = min(notional_usd, cash)
    qty = notional_usd / price
    ts = _now()
    existing = conn.execute("SELECT side, qty, avg_entry_price FROM trading_sim_positions WHERE symbol = ?", (sym,)).fetchone()
    if existing and float(existing["qty"]) > 0 and str(existing["side"] or "long") != s:
        raise ValueError(f"Close existing {existing['side'].upper()} position in {sym} before opening {s.upper()}")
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
            """INSERT OR REPLACE INTO trading_sim_positions
               (symbol, side, qty, avg_entry_price, last_price, peak_price, opened_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (sym, s, qty, price, price, price, ts, ts),
        )
    conn.execute("UPDATE trading_sim_state SET cash = ?, updated_at = ? WHERE id = 1", (max(0.0, cash - notional_usd), ts))
    conn.commit()
    return {"symbol": sym, "side": s, "qty": round(qty, 6), "fill_price": round(price, 4), "notional_usd": round(notional_usd, 2)}


def sim_buy(conn: sqlite3.Connection, symbol: str, notional_usd: float, price: float) -> dict[str, Any]:
    return sim_open_position(conn, symbol, notional_usd, price, side="long")


def sim_short(conn: sqlite3.Connection, symbol: str, notional_usd: float, price: float) -> dict[str, Any]:
    return sim_open_position(conn, symbol, notional_usd, price, side="short")


def sim_close_position(conn: sqlite3.Connection, symbol: str, price: float) -> dict[str, Any]:
    ensure_tables(conn)
    sym = clean_symbol(symbol)
    pos = conn.execute("SELECT side, qty, avg_entry_price, last_price FROM trading_sim_positions WHERE symbol = ?", (sym,)).fetchone()
    if not pos or float(pos["qty"]) <= 0:
        raise ValueError(f"No open simulator position in {sym}")
    side = str(pos["side"] or "long").lower()
    qty = float(pos["qty"])
    entry = float(pos["avg_entry_price"])
    fill = price if price > 0 else float(pos["last_price"] or entry)
    if side == "short":
        pnl = (entry - fill) * qty
        returned_cash = max(0.0, (qty * entry) + pnl)
    else:
        pnl = (fill - entry) * qty
        returned_cash = qty * fill
    ts = _now()
    st = conn.execute("SELECT cash FROM trading_sim_state WHERE id = 1").fetchone()
    conn.execute("UPDATE trading_sim_state SET cash = ?, updated_at = ? WHERE id = 1", (float(st["cash"]) + returned_cash, ts))
    conn.execute("DELETE FROM trading_sim_positions WHERE symbol = ?", (sym,))
    conn.execute("DELETE FROM trading_position_peaks WHERE symbol = ?", (sym,))
    conn.commit()
    return {
        "symbol": sym,
        "closed_side": side,
        "qty": round(qty, 6),
        "fill_price": round(fill, 4),
        "notional_usd": round(returned_cash, 2),
        "realized_pl": round(pnl, 2),
    }


def sim_sell_all(conn: sqlite3.Connection, symbol: str, price: float) -> dict[str, Any]:
    return sim_close_position(conn, symbol, price)


def sim_reset(conn: sqlite3.Connection, starting_cash: float = 100.0) -> None:
    """Reset local simulator to any starting bankroll (down to $1.00 for the $1 -> $100 challenge!)."""
    ensure_tables(conn)
    ts = _now()
    amt = max(1.0, float(starting_cash))
    conn.execute("DELETE FROM trading_sim_positions")
    conn.execute("DELETE FROM trading_position_peaks")
    conn.execute(
        "UPDATE trading_sim_state SET cash = ?, starting_equity = ?, day_start_equity = ?, day_date = ?, updated_at = ? WHERE id = 1",
        (amt, amt, amt, ts[:10], ts),
    )
    conn.commit()


# --- Daily Target ($100) Profit-Sweep Vault Helpers ---

def record_profit_sweep(
    conn: sqlite3.Connection,
    *,
    mode: str,
    equity_before: float,
    swept_usd: float,
    retained_base_usd: float,
    target_usd: float,
    action: str = "flatten_sweep_pause",
    status: str = "swept",
    note: str = "",
) -> int:
    ensure_tables(conn)
    cur = conn.execute(
        """INSERT INTO trading_profit_sweeps
           (mode, equity_before, swept_usd, retained_base_usd, target_usd, action, status, note, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            str(mode or "sim"),
            round(float(equity_before), 2),
            round(max(0.0, float(swept_usd)), 2),
            round(max(0.0, float(retained_base_usd)), 2),
            round(max(0.0, float(target_usd)), 2),
            str(action or "flatten_sweep_pause"),
            str(status or "swept"),
            str(note or "")[:300],
            _now(),
        ),
    )
    conn.commit()
    return int(cur.lastrowid or 0)


def list_profit_sweeps(
    conn: sqlite3.Connection,
    *,
    mode: str | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    ensure_tables(conn)
    if mode:
        rows = conn.execute(
            "SELECT * FROM trading_profit_sweeps WHERE mode = ? ORDER BY id DESC LIMIT ?",
            (mode, max(1, int(limit))),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM trading_profit_sweeps ORDER BY id DESC LIMIT ?",
            (max(1, int(limit)),),
        ).fetchall()
    return [dict(r) for r in rows]


def total_swept_profit(conn: sqlite3.Connection, *, mode: str | None = None) -> float:
    ensure_tables(conn)
    if mode:
        row = conn.execute(
            "SELECT COALESCE(SUM(swept_usd), 0.0) AS tot FROM trading_profit_sweeps WHERE mode = ?",
            (mode,),
        ).fetchone()
    else:
        row = conn.execute("SELECT COALESCE(SUM(swept_usd), 0.0) AS tot FROM trading_profit_sweeps").fetchone()
    return round(float((row["tot"] if row else 0.0) or 0.0), 2)


def target_hit_today(conn: sqlite3.Connection, *, mode: str) -> bool:
    ensure_tables(conn)
    today = _now()[:10]
    row = conn.execute(
        """SELECT COUNT(*) AS cnt FROM trading_profit_sweeps
           WHERE mode = ? AND action = 'flatten_sweep_pause' AND substr(created_at, 1, 10) = ?""",
        (str(mode or "sim"), today),
    ).fetchone()
    return bool(row and int(row["cnt"]) > 0)


def sim_withdraw_to_base(conn: sqlite3.Connection, retain_base_usd: float = 1.0) -> float:
    """Withdraw simulator cash above retain_base_usd into the Swept Profit Vault."""
    ensure_tables(conn)
    row = conn.execute("SELECT cash FROM trading_sim_state WHERE id = 1").fetchone()
    cash = float(row["cash"]) if row else 0.0
    base = max(1.0, float(retain_base_usd))
    swept = round(max(0.0, cash - base), 2)
    new_cash = round(min(cash, base), 2)
    ts = _now()
    conn.execute(
        "UPDATE trading_sim_state SET cash = ?, starting_equity = ?, day_start_equity = ?, day_date = ?, updated_at = ? WHERE id = 1",
        (new_cash, new_cash, new_cash, ts[:10], ts),
    )
    conn.commit()
    return swept


# --- Live Cross-Asset Macro & SEC 8-K Intelligence Snapshot ---

def save_macro_state(
    conn: sqlite3.Connection,
    macro: dict[str, Any],
    sec_recent: list[dict[str, Any]] | None = None,
) -> None:
    import json
    ensure_tables(conn)
    ts = _now()
    conn.execute(
        """INSERT INTO trading_macro_state (id, regime, summary, vix, vol_stop_mult, macro_json, sec_8k_json, updated_at)
           VALUES (1, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(id) DO UPDATE SET
             regime = excluded.regime,
             summary = excluded.summary,
             vix = excluded.vix,
             vol_stop_mult = excluded.vol_stop_mult,
             macro_json = excluded.macro_json,
             sec_8k_json = excluded.sec_8k_json,
             updated_at = excluded.updated_at""",
        (
            str(macro.get("regime") or "BALANCED"),
            str(macro.get("summary") or "")[:240],
            float(macro.get("vix") or 16.0),
            float(macro.get("vol_stop_mult") or 1.0),
            json.dumps(macro or {}),
            json.dumps((sec_recent or [])[:15]),
            ts,
        ),
    )
    conn.commit()


def load_macro_state(conn: sqlite3.Connection) -> dict[str, Any]:
    import json
    ensure_tables(conn)
    row = conn.execute("SELECT * FROM trading_macro_state WHERE id = 1").fetchone()
    if not row:
        return {
            "regime": "BALANCED",
            "summary": "Click Scan Movers & Signals Now to pull live VIX, Oil, 10Y Yield, SEC 8-K & News",
            "vix": 16.0,
            "vol_stop_mult": 1.0,
            "signals": {},
            "sec_recent": [],
            "updated_at": "",
        }
    try:
        macro = json.loads(row["macro_json"] or "{}")
    except Exception:
        macro = {}
    try:
        sec_recent = json.loads(row["sec_8k_json"] or "[]")
    except Exception:
        sec_recent = []
    return {
        "regime": str(row["regime"] or "BALANCED"),
        "summary": str(row["summary"] or ""),
        "vix": float(row["vix"] or 16.0),
        "vol_stop_mult": float(row["vol_stop_mult"] or 1.0),
        "signals": macro.get("signals") or {},
        "sec_recent": sec_recent,
        "updated_at": str(row["updated_at"] or ""),
    }
