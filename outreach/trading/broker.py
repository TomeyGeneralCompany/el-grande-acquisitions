"""Unified brokerage connector: Built-in Cash Simulator ('sim') + Alpaca Paper ('paper') + Alpaca Live ('live')."""

from __future__ import annotations

from datetime import datetime
import os
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from core.logbook import get_logger
from trading import store as trading_store

log = get_logger(__name__)

_ALPACA_URLS = {
    "paper": "https://paper-api.alpaca.markets",
    "live": "https://api.alpaca.markets",
}


def active_mode() -> str:
    m = os.environ.get("TRADING_MODE", "sim").strip().lower()
    return m if m in ("sim", "paper", "live") else "sim"


def _alpaca_headers() -> dict[str, str]:
    key = os.environ.get("ALPACA_API_KEY", "").strip()
    secret = os.environ.get("ALPACA_API_SECRET", "").strip()
    return {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}


def alpaca_configured() -> bool:
    return bool(os.environ.get("ALPACA_API_KEY", "").strip() and os.environ.get("ALPACA_API_SECRET", "").strip())


def is_us_market_open_clock() -> bool:
    """Deterministic US equity regular market hours check (Mon-Fri 09:35-15:55 America/New_York)."""
    try:
        now_et = datetime.now(ZoneInfo("America/New_York"))
    except Exception:
        now_et = datetime.now()
    if now_et.weekday() >= 5:
        return False
    mins = now_et.hour * 60 + now_et.minute
    return (9 * 60 + 35) <= mins <= (15 * 60 + 55)


def is_market_open(mode: str | None = None) -> bool:
    m = mode or active_mode()
    if m in ("paper", "live") and alpaca_configured():
        try:
            r = httpx.get(f"{_ALPACA_URLS[m]}/v2/clock", headers=_alpaca_headers(), timeout=8.0)
            if r.status_code == 200:
                return bool((r.json() or {}).get("is_open"))
        except Exception as exc:
            log.debug("Alpaca clock check fell back to local NYSE hours: %s", exc)
    return is_us_market_open_clock()


def get_account(conn, mode: str | None = None) -> dict[str, Any]:
    m = mode or active_mode()
    if m == "sim":
        return trading_store.sim_get_account(conn)
    if not alpaca_configured():
        return {
            "mode": m,
            "connected": False,
            "error": "Enter your Alpaca API Key & Secret in Trading Settings (or switch to Built-In Simulator).",
            "account_label": f"Alpaca {m.upper()} (Not Connected)",
            "cash": 0.0,
            "buying_power": 0.0,
            "equity": 0.0,
            "last_equity": 0.0,
            "day_pl": 0.0,
            "day_pl_pct": 0.0,
            "total_pl": 0.0,
            "positions_count": 0,
        }
    try:
        r = httpx.get(f"{_ALPACA_URLS[m]}/v2/account", headers=_alpaca_headers(), timeout=10.0)
        if r.status_code != 200:
            return {
                "mode": m,
                "connected": False,
                "error": f"Alpaca HTTP {r.status_code}: {r.text[:140]}",
                "account_label": f"Alpaca {m.upper()} (Auth Error)",
                "cash": 0.0, "buying_power": 0.0, "equity": 0.0, "last_equity": 0.0,
                "day_pl": 0.0, "day_pl_pct": 0.0, "total_pl": 0.0, "positions_count": 0,
            }
        a = r.json() or {}
        equity = float(a.get("equity") or 0.0)
        last_eq = float(a.get("last_equity") or equity)
        cash = float(a.get("cash") or 0.0)
        # Enforce cash-only buying power (never margin!)
        bp = min(cash, float(a.get("non_marginable_buying_power") or cash))
        day_pl = round(equity - last_eq, 2)
        day_pct = round((day_pl / last_eq * 100.0), 2) if last_eq > 0 else 0.0
        return {
            "mode": m,
            "connected": True,
            "account_label": f"Alpaca {m.upper()} ({a.get('account_number', '')})",
            "cash": round(cash, 2),
            "buying_power": round(max(0.0, bp), 2),
            "equity": round(equity, 2),
            "last_equity": round(last_eq, 2),
            "day_pl": day_pl,
            "day_pl_pct": day_pct,
            "total_pl": day_pl,
            "positions_count": 0,
        }
    except Exception as exc:
        return {
            "mode": m,
            "connected": False,
            "error": str(exc),
            "account_label": f"Alpaca {m.upper()} (Offline)",
            "cash": 0.0, "buying_power": 0.0, "equity": 0.0, "last_equity": 0.0,
            "day_pl": 0.0, "day_pl_pct": 0.0, "total_pl": 0.0, "positions_count": 0,
        }


def list_positions(conn, mode: str | None = None) -> list[dict[str, Any]]:
    m = mode or active_mode()
    if m == "sim":
        return trading_store.sim_list_positions(conn)
    if not alpaca_configured():
        return []
    try:
        r = httpx.get(f"{_ALPACA_URLS[m]}/v2/positions", headers=_alpaca_headers(), timeout=10.0)
        if r.status_code != 200:
            return []
        out: list[dict[str, Any]] = []
        for p in r.json() or []:
            out.append({
                "symbol": str(p.get("symbol") or "").upper(),
                "qty": round(float(p.get("qty") or 0.0), 6),
                "avg_entry_price": round(float(p.get("avg_entry_price") or 0.0), 4),
                "current_price": round(float(p.get("current_price") or 0.0), 4),
                "market_value": round(float(p.get("market_value") or 0.0), 2),
                "unrealized_pl": round(float(p.get("unrealized_pl") or 0.0), 2),
                "unrealized_plpc": round(float(p.get("unrealized_plpc") or 0.0) * 100.0, 2),
            })
        return out
    except Exception as exc:
        log.warning("Alpaca list_positions failed: %s", exc)
        return []


def submit_notional_buy(
    conn,
    symbol: str,
    notional_usd: float,
    *,
    ref_price: float,
    mode: str | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Submit a strictly long-only, cash-backed market buy order."""
    m = mode or active_mode()
    sym = trading_store.clean_symbol(symbol)
    if m == "sim":
        try:
            fill = trading_store.sim_buy(conn, sym, notional_usd, ref_price)
            return True, {**fill, "status": "filled", "broker_order_id": f"sim-buy-{sym}"}
        except Exception as exc:
            return False, {"error": str(exc)}
    if not alpaca_configured():
        return False, {"error": "Alpaca API keys not configured"}
    try:
        r = httpx.post(
            f"{_ALPACA_URLS[m]}/v2/orders",
            headers=_alpaca_headers(),
            json={
                "symbol": sym,
                "notional": f"{round(float(notional_usd), 2):.2f}",
                "side": "buy",
                "type": "market",
                "time_in_force": "day",
            },
            timeout=12.0,
        )
        if r.status_code in (200, 201):
            d = r.json() or {}
            qty = float(d.get("filled_qty") or d.get("qty") or (notional_usd / ref_price if ref_price > 0 else 0.0))
            return True, {
                "symbol": sym,
                "notional_usd": round(float(notional_usd), 2),
                "qty": round(qty, 6),
                "fill_price": float(d.get("filled_avg_price") or ref_price),
                "status": str(d.get("status") or "accepted"),
                "broker_order_id": str(d.get("id") or ""),
            }
        return False, {"error": f"Alpaca HTTP {r.status_code}: {r.text[:160]}"}
    except Exception as exc:
        return False, {"error": str(exc)}


def close_position(
    conn,
    symbol: str,
    *,
    ref_price: float = 0.0,
    mode: str | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Close an open long position cleanly."""
    m = mode or active_mode()
    sym = trading_store.clean_symbol(symbol)
    if m == "sim":
        try:
            fill = trading_store.sim_sell_all(conn, sym, ref_price)
            return True, {**fill, "status": "filled", "broker_order_id": f"sim-sell-{sym}"}
        except Exception as exc:
            return False, {"error": str(exc)}
    if not alpaca_configured():
        return False, {"error": "Alpaca API keys not configured"}
    try:
        r2 = httpx.delete(
            f"{_ALPACA_URLS[m]}/v2/positions/{sym}",
            params={"cancel_orders": "true"},
            headers=_alpaca_headers(),
            timeout=12.0,
        )
        if r2.status_code in (200, 201, 204):
            d = r2.json() if r2.text and "json" in (r2.headers.get("content-type") or "") else {}
            return True, {
                "symbol": sym,
                "notional_usd": round(float(d.get("notional") or 0.0), 2),
                "qty": round(float(d.get("qty") or 0.0), 6),
                "fill_price": float(d.get("filled_avg_price") or ref_price),
                "status": str(d.get("status") or "closing"),
                "broker_order_id": str(d.get("id") or ""),
            }
        return False, {"error": f"Alpaca HTTP {r2.status_code}: {r2.text[:160]}"}
    except Exception as exc:
        return False, {"error": str(exc)}
