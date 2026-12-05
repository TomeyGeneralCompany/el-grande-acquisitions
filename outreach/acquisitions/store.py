"""SQLite persistence for seller-financing acquisition deals, outreach steps, and owner alerts."""

from __future__ import annotations

from datetime import datetime, timedelta
import json
import sqlite3
from typing import Any

from storage import store as base_store

DDL = """
CREATE TABLE IF NOT EXISTS acquisition_deals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    deal_key TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    asset_type TEXT NOT NULL DEFAULT 'business',
    platform TEXT NOT NULL DEFAULT '',
    listing_url TEXT NOT NULL DEFAULT '',
    location TEXT NOT NULL DEFAULT '',
    asking_price TEXT NOT NULL DEFAULT '',
    asking_price_num INTEGER,
    cash_flow TEXT NOT NULL DEFAULT '',
    terms_note TEXT NOT NULL DEFAULT '',
    financing_score INTEGER NOT NULL DEFAULT 0,
    financing_signals TEXT NOT NULL DEFAULT '',
    zero_down INTEGER NOT NULL DEFAULT 0,
    priority_tier TEXT NOT NULL DEFAULT 'standard',
    broker_name TEXT NOT NULL DEFAULT '',
    broker_email TEXT NOT NULL DEFAULT '',
    email_status TEXT NOT NULL DEFAULT 'unknown',
    broker_phone TEXT NOT NULL DEFAULT '',
    excerpt TEXT NOT NULL DEFAULT '',
    stage TEXT NOT NULL DEFAULT 'queued',
    step_sent INTEGER NOT NULL DEFAULT 0,
    last_sent_at TEXT NOT NULL DEFAULT '',
    next_send_at TEXT NOT NULL DEFAULT '',
    last_message_id TEXT NOT NULL DEFAULT '',
    reply_classification TEXT NOT NULL DEFAULT '',
    reply_snippet TEXT NOT NULL DEFAULT '',
    replied_at TEXT NOT NULL DEFAULT '',
    alerted_at TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    discovered_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS acquisition_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    deal_id INTEGER NOT NULL,
    direction TEXT NOT NULL,
    step INTEGER NOT NULL DEFAULT 0,
    subject TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL DEFAULT '',
    message_id TEXT NOT NULL DEFAULT '',
    classification TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    FOREIGN KEY(deal_id) REFERENCES acquisition_deals(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS acquisition_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    query TEXT NOT NULL DEFAULT '',
    found_count INTEGER NOT NULL DEFAULT 0,
    new_count INTEGER NOT NULL DEFAULT 0,
    sent_count INTEGER NOT NULL DEFAULT 0,
    replies_count INTEGER NOT NULL DEFAULT 0,
    alerts_count INTEGER NOT NULL DEFAULT 0,
    outcome TEXT NOT NULL DEFAULT 'ok',
    detail TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL,
    ended_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_acq_deals_stage ON acquisition_deals(stage);
CREATE INDEX IF NOT EXISTS idx_acq_deals_email ON acquisition_deals(broker_email);
CREATE INDEX IF NOT EXISTS idx_acq_deals_msgid ON acquisition_deals(last_message_id);
"""


def connect() -> sqlite3.Connection:
    conn = base_store.connect()
    conn.row_factory = sqlite3.Row
    conn.executescript(DDL)
    return conn


def ensure_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(DDL)
    cols = {row[1] for row in conn.execute("PRAGMA table_info(acquisition_deals)").fetchall()}
    if "zero_down" not in cols:
        conn.execute("ALTER TABLE acquisition_deals ADD COLUMN zero_down INTEGER NOT NULL DEFAULT 0")
    if "priority_tier" not in cols:
        conn.execute("ALTER TABLE acquisition_deals ADD COLUMN priority_tier TEXT NOT NULL DEFAULT 'standard'")


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def upsert_deal(conn: sqlite3.Connection, deal: dict[str, Any], *, now: str | None = None) -> tuple[int, bool]:
    ensure_tables(conn)
    ts = now or _now()
    key = str(deal.get("deal_key") or "").strip()
    if not key:
        raise ValueError("deal_key is required")
    existing = conn.execute(
        "SELECT id, broker_email, email_status, broker_phone, stage FROM acquisition_deals WHERE deal_key = ?",
        (key,),
    ).fetchone()
    if existing:
        did = int(existing["id"])
        # Enrich missing contact info without overwriting active pursuit stage
        new_email = str(deal.get("broker_email") or "").strip() or existing["broker_email"]
        new_status = str(deal.get("email_status") or "").strip() if deal.get("broker_email") else existing["email_status"]
        new_phone = str(deal.get("broker_phone") or "").strip() or existing["broker_phone"]
        conn.execute(
            """UPDATE acquisition_deals
               SET title = COALESCE(NULLIF(?, ''), title),
                   asking_price = COALESCE(NULLIF(?, ''), asking_price),
                   asking_price_num = COALESCE(?, asking_price_num),
                   cash_flow = COALESCE(NULLIF(?, ''), cash_flow),
                   terms_note = COALESCE(NULLIF(?, ''), terms_note),
                   financing_score = MAX(financing_score, ?),
                   financing_signals = COALESCE(NULLIF(?, ''), financing_signals),
                   broker_name = COALESCE(NULLIF(?, ''), broker_name),
                   broker_email = ?,
                   email_status = ?,
                   broker_phone = ?,
                   excerpt = COALESCE(NULLIF(?, ''), excerpt),
                   updated_at = ?
               WHERE id = ?""",
            (
                str(deal.get("title") or "").strip(),
                str(deal.get("asking_price") or "").strip(),
                deal.get("asking_price_num"),
                str(deal.get("cash_flow") or "").strip(),
                str(deal.get("terms_note") or "").strip(),
                int(deal.get("financing_score") or 0),
                str(deal.get("financing_signals") or "").strip(),
                1 if deal.get("zero_down") else 0,
                1 if deal.get("zero_down") else 0,
                str(deal.get("priority_tier") or "standard").strip(),
                str(deal.get("broker_name") or "").strip(),
                new_email,
                new_status or "unknown",
                new_phone,
                str(deal.get("excerpt") or "").strip()[:1200],
                ts,
                did,
            ),
        )
        conn.commit()
        return did, False

    cur = conn.execute(
        """INSERT INTO acquisition_deals (
               deal_key, title, asset_type, platform, listing_url, location,
               asking_price, asking_price_num, cash_flow, terms_note,
               financing_score, financing_signals, zero_down, priority_tier,
               broker_name, broker_email, email_status, broker_phone, excerpt,
               stage, discovered_at, updated_at
           ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            key,
            str(deal.get("title") or "Untitled Opportunity").strip()[:220],
            str(deal.get("asset_type") or "business").strip(),
            str(deal.get("platform") or "").strip()[:120],
            str(deal.get("listing_url") or "").strip()[:600],
            str(deal.get("location") or "").strip()[:160],
            str(deal.get("asking_price") or "").strip()[:80],
            deal.get("asking_price_num"),
            str(deal.get("cash_flow") or "").strip()[:80],
            str(deal.get("terms_note") or "").strip()[:240],
            int(deal.get("financing_score") or 0),
            str(deal.get("financing_signals") or "").strip()[:300],
            1 if deal.get("zero_down") else 0,
            str(deal.get("priority_tier") or ("zero_down" if deal.get("zero_down") else "standard")).strip()[:32],
            str(deal.get("broker_name") or "").strip()[:120],
            str(deal.get("broker_email") or "").strip()[:200],
            str(deal.get("email_status") or "unknown").strip(),
            str(deal.get("broker_phone") or "").strip()[:60],
            str(deal.get("excerpt") or "").strip()[:1200],
            str(deal.get("stage") or "queued").strip(),
            ts,
            ts,
        ),
    )
    conn.commit()
    return int(cur.lastrowid), True


def list_deals(
    conn: sqlite3.Connection,
    *,
    stage: str = "",
    zero_down_only: bool = False,
    limit: int = 200,
) -> list[dict[str, Any]]:
    ensure_tables(conn)
    sql = "SELECT * FROM acquisition_deals"
    clauses: list[str] = []
    params: list[Any] = []
    if stage and stage != "all":
        clauses.append("stage = ?")
        params.append(stage)
    if zero_down_only:
        clauses.append("zero_down = 1")
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += (
        " ORDER BY CASE stage WHEN 'interested' THEN 0 WHEN 'info_requested' THEN 1 "
        "WHEN 'under_contract' THEN 2 WHEN 'pursuing' THEN 3 WHEN 'queued' THEN 4 ELSE 5 END, "
        "zero_down DESC, financing_score DESC, updated_at DESC LIMIT ?"
    )
    params.append(max(1, int(limit)))
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def get_deal(conn: sqlite3.Connection, deal_id: int) -> dict[str, Any] | None:
    ensure_tables(conn)
    row = conn.execute("SELECT * FROM acquisition_deals WHERE id = ?", (int(deal_id),)).fetchone()
    return dict(row) if row else None


def update_deal_stage(conn: sqlite3.Connection, deal_id: int, stage: str, *, notes: str | None = None) -> None:
    ensure_tables(conn)
    ts = _now()
    if notes is not None:
        conn.execute(
            "UPDATE acquisition_deals SET stage = ?, notes = ?, updated_at = ? WHERE id = ?",
            (stage, notes[:1000], ts, int(deal_id)),
        )
    else:
        conn.execute(
            "UPDATE acquisition_deals SET stage = ?, updated_at = ? WHERE id = ?",
            (stage, ts, int(deal_id)),
        )
    conn.commit()


def deals_due_for_pursuit(
    conn: sqlite3.Connection,
    *,
    now: str | None = None,
    limit: int = 10,
    max_steps: int = 3,
    zero_down_only: bool = False,
) -> list[dict[str, Any]]:
    ensure_tables(conn)
    ts = now or _now()
    zd_clause = " AND zero_down = 1" if zero_down_only else ""
    rows = conn.execute(
        f"""SELECT * FROM acquisition_deals
           WHERE stage IN ('queued', 'pursuing')
             AND broker_email != ''
             AND email_status IN ('valid', 'manual', 'unknown')
             AND step_sent < ?
             AND (next_send_at = '' OR next_send_at <= ?){zd_clause}
           ORDER BY zero_down DESC, financing_score DESC, step_sent ASC, id ASC
           LIMIT ?""",
        (int(max_steps), ts, max(1, int(limit))),
    ).fetchall()
    return [dict(r) for r in rows]


def record_outbound(
    conn: sqlite3.Connection,
    deal_id: int,
    *,
    step: int,
    subject: str,
    body: str,
    message_id: str,
    followup_days: int = 3,
    now: str | None = None,
) -> None:
    ensure_tables(conn)
    ts = now or _now()
    next_dt = (datetime.fromisoformat(ts) + timedelta(days=max(1, int(followup_days)))).isoformat(timespec="seconds")
    conn.execute(
        """INSERT INTO acquisition_messages (deal_id, direction, step, subject, body, message_id, created_at)
           VALUES (?, 'outbound', ?, ?, ?, ?, ?)""",
        (int(deal_id), int(step), subject, body, message_id, ts),
    )
    conn.execute(
        """UPDATE acquisition_deals
           SET stage = 'pursuing',
               step_sent = ?,
               last_sent_at = ?,
               next_send_at = ?,
               last_message_id = ?,
               updated_at = ?
           WHERE id = ?""",
        (int(step), ts, next_dt, message_id, ts, int(deal_id)),
    )
    conn.commit()


def record_inbound_reply(
    conn: sqlite3.Connection,
    deal_id: int,
    *,
    subject: str,
    body: str,
    message_id: str,
    classification: str,
    alerted: bool,
    now: str | None = None,
) -> None:
    ensure_tables(conn)
    ts = now or _now()
    stage_map = {
        "interested": "interested",
        "info_requested": "info_requested",
        "declined": "declined",
        "opt_out": "opt_out",
    }
    new_stage = stage_map.get(classification, "info_requested")
    snippet = " ".join(str(body or "").split())[:500]
    conn.execute(
        """INSERT INTO acquisition_messages (deal_id, direction, step, subject, body, message_id, classification, created_at)
           VALUES (?, 'inbound', 0, ?, ?, ?, ?, ?)""",
        (int(deal_id), subject, body[:6000], message_id, classification, ts),
    )
    conn.execute(
        """UPDATE acquisition_deals
           SET stage = ?,
               reply_classification = ?,
               reply_snippet = ?,
               replied_at = ?,
               alerted_at = CASE WHEN ? THEN ? ELSE alerted_at END,
               next_send_at = '',
               updated_at = ?
           WHERE id = ?""",
        (new_stage, classification, snippet, ts, 1 if alerted else 0, ts, ts, int(deal_id)),
    )
    conn.commit()


def has_seen_inbound_message(conn: sqlite3.Connection, message_id: str) -> bool:
    if not message_id:
        return False
    ensure_tables(conn)
    row = conn.execute(
        "SELECT 1 FROM acquisition_messages WHERE direction = 'inbound' AND message_id = ? LIMIT 1",
        (message_id,),
    ).fetchone()
    return row is not None


def sent_today_count(conn: sqlite3.Connection, day_prefix: str | None = None) -> int:
    ensure_tables(conn)
    prefix = day_prefix or datetime.now().strftime("%Y-%m-%d")
    row = conn.execute(
        "SELECT COUNT(*) FROM acquisition_messages WHERE direction = 'outbound' AND created_at LIKE ?",
        (prefix + "%",),
    ).fetchone()
    return int(row[0] or 0)


def record_run(
    conn: sqlite3.Connection,
    *,
    kind: str,
    query: str = "",
    found_count: int = 0,
    new_count: int = 0,
    sent_count: int = 0,
    replies_count: int = 0,
    alerts_count: int = 0,
    outcome: str = "ok",
    detail: str = "",
    started_at: str | None = None,
    ended_at: str | None = None,
) -> None:
    ensure_tables(conn)
    now = _now()
    conn.execute(
        """INSERT INTO acquisition_runs
           (kind, query, found_count, new_count, sent_count, replies_count, alerts_count, outcome, detail, started_at, ended_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (kind, query[:300], found_count, new_count, sent_count, replies_count, alerts_count, outcome, detail[:400], started_at or now, ended_at or now),
    )
    conn.commit()


def last_scan_time(conn: sqlite3.Connection) -> str | None:
    ensure_tables(conn)
    row = conn.execute(
        "SELECT ended_at FROM acquisition_runs WHERE kind = 'scan' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return str(row["ended_at"]) if row else None


def recent_runs(conn: sqlite3.Connection, limit: int = 12) -> list[dict[str, Any]]:
    ensure_tables(conn)
    rows = conn.execute(
        "SELECT * FROM acquisition_runs ORDER BY id DESC LIMIT ?", (max(1, int(limit)),)
    ).fetchall()
    return [dict(r) for r in rows]


def summary_stats(conn: sqlite3.Connection) -> dict[str, int]:
    ensure_tables(conn)
    counts = {
        "total": 0,
        "queued": 0,
        "pursuing": 0,
        "interested": 0,
        "info_requested": 0,
        "under_contract": 0,
        "declined": 0,
        "zero_down": 0,
        "with_email": 0,
        "sent_today": sent_today_count(conn),
    }
    for row in conn.execute("SELECT stage, COUNT(*) AS n FROM acquisition_deals GROUP BY stage").fetchall():
        st = str(row["stage"] or "")
        n = int(row["n"] or 0)
        counts["total"] += n
        if st in counts:
            counts[st] = n
    row_zd = conn.execute("SELECT COUNT(*) FROM acquisition_deals WHERE zero_down = 1 AND stage NOT IN ('declined', 'opt_out')").fetchone()
    counts["zero_down"] = int(row_zd[0] or 0)
    row_em = conn.execute("SELECT COUNT(*) FROM acquisition_deals WHERE broker_email != ''").fetchone()
    counts["with_email"] = int(row_em[0] or 0)
    return counts
