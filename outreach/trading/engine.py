"""Deterministic Stock Trading Engine with Hard Risk Guardrails & Owner Alerts.

Hard Safety Rules (enforced BEFORE every automated order):
  - Long-only, cash-backed equities/ETFs (no margin, no shorting, no options).
  - Hard per-order dollar cap (TRADING_MAX_ORDER_USD).
  - Protected cash reserve floor (TRADING_MIN_CASH_RESERVE_USD).
  - Max concurrent open positions cap (TRADING_MAX_POSITIONS).
  - Max daily order count cap (TRADING_MAX_DAILY_ORDERS).
  - Intraday equity loss circuit breaker (TRADING_DAILY_LOSS_LIMIT_PCT).
  - Automatic per-position stop-loss & take-profit exit checks every tick.
  - Market-hours enforcement for live/paper automated execution.
"""

from __future__ import annotations

from datetime import datetime
import os
from typing import Any

import httpx

from config import SMTP
from core.logbook import get_logger
from sequencer import mailer
from trading import broker, market_data, store as trading_store

log = get_logger(__name__)


def _cfg_float(key: str, default: float, lo: float, hi: float) -> float:
    try:
        v = float(str(os.environ.get(key, str(default)) or str(default)).strip())
    except (ValueError, TypeError):
        v = default
    return max(lo, min(hi, v))


def _cfg_int(key: str, default: int, lo: int, hi: int) -> int:
    try:
        v = int(float(str(os.environ.get(key, str(default)) or str(default)).strip()))
    except (ValueError, TypeError):
        v = default
    return max(lo, min(hi, v))


def active_rules() -> dict[str, Any]:
    strategy = os.environ.get("TRADING_STRATEGY", "momentum_sma").strip().lower()
    if strategy not in ("momentum_sma", "mean_reversion_rsi", "dividend_dca"):
        strategy = "momentum_sma"
    return {
        "mode": broker.active_mode(),
        "enabled": os.environ.get("TRADING_AUTOPILOT_ENABLED", "0").strip() == "1",
        "strategy": strategy,
        "max_order_usd": _cfg_float("TRADING_MAX_ORDER_USD", 250.0, 10.0, 50000.0),
        "max_positions": _cfg_int("TRADING_MAX_POSITIONS", 6, 1, 30),
        "max_daily_orders": _cfg_int("TRADING_MAX_DAILY_ORDERS", 4, 1, 25),
        "min_cash_reserve_usd": _cfg_float("TRADING_MIN_CASH_RESERVE_USD", 500.0, 0.0, 1_000_000.0),
        "daily_loss_limit_pct": _cfg_float("TRADING_DAILY_LOSS_LIMIT_PCT", 2.0, 0.25, 25.0),
        "stop_loss_pct": _cfg_float("TRADING_STOP_LOSS_PCT", 5.0, 0.5, 40.0),
        "take_profit_pct": _cfg_float("TRADING_TAKE_PROFIT_PCT", 12.0, 1.0, 200.0),
    }


def _notify_owner(subject: str, body: str, *, urgent: bool = False) -> bool:
    alert_email = (
        os.environ.get("ACQ_ALERT_EMAIL", "").strip()
        or os.environ.get("ABD_OWNER_REPORT_TO", "").strip()
        or os.environ.get("SMTP_EMAIL", "").strip()
        or SMTP.get("email", "").strip()
    )
    push_url = os.environ.get("ACQ_PUSH_URL", "").strip()
    smtp_user = os.environ.get("SMTP_EMAIL", "").strip() or SMTP.get("email", "").strip()
    smtp_pass = os.environ.get("SMTP_APP_PASSWORD", "").strip() or SMTP.get("password", "").strip()
    sent = False
    if alert_email and smtp_user and smtp_pass:
        try:
            res = mailer.send_email(alert_email, subject, body, dry_run=False)
            sent = res.status == "sent"
        except Exception as exc:
            log.debug("Trading owner email alert skipped: %s", exc)
    if push_url.startswith(("http://", "https://")):
        try:
            httpx.post(
                push_url,
                content=body[:400].encode("utf-8"),
                headers={"Title": subject[:80], "Priority": "urgent" if urgent else "default"},
                timeout=8.0,
            )
            sent = True
        except Exception as exc:
            log.debug("Trading push alert skipped: %s", exc)
    return sent


def check_buy_guardrails(
    conn,
    *,
    symbol: str,
    notional_usd: float,
    account: dict[str, Any],
    positions: list[dict[str, Any]],
    rules: dict[str, Any],
    manual: bool = False,
) -> tuple[bool, str]:
    """Verify every hard risk guardrail BEFORE any buy order is allowed."""
    if not account.get("connected"):
        return False, str(account.get("error") or "Brokerage account not connected.")
    if notional_usd <= 0:
        return False, "Order amount must be greater than $0."
    if notional_usd > rules["max_order_usd"]:
        return False, f"Blocked: ${notional_usd:,.2f} exceeds Max Position Order cap (${rules['max_order_usd']:,.2f})."
    # Daily loss circuit breaker
    if float(account.get("day_pl_pct") or 0.0) <= -abs(rules["daily_loss_limit_pct"]):
        return False, f"Circuit Breaker: Intraday P&L ({account['day_pl_pct']:.2f}%) hit -{rules['daily_loss_limit_pct']:.1f}% daily loss limit."
    # Cash reserve floor (never spend protected company cash!)
    cash_after = float(account.get("cash") or 0.0) - notional_usd
    if cash_after < rules["min_cash_reserve_usd"]:
        return False, (
            f"Blocked: Cash after trade (${cash_after:,.2f}) would breach protected Cash Reserve Floor "
            f"(${rules['min_cash_reserve_usd']:,.2f})."
        )
    if notional_usd > float(account.get("buying_power") or 0.0):
        return False, f"Blocked: Insufficient cash buying power (${account.get('buying_power', 0):,.2f})."
    held_symbols = {p["symbol"] for p in positions}
    if not manual:
        if symbol not in held_symbols and len(positions) >= rules["max_positions"]:
            return False, f"Blocked: Max Open Positions limit reached ({len(positions)}/{rules['max_positions']})."
        if trading_store.orders_today_count(conn, mode=rules["mode"]) >= rules["max_daily_orders"]:
            return False, f"Blocked: Daily order cap reached ({rules['max_daily_orders']}/day)."
    return True, "OK"


def scan_watchlist(conn, *, strategy: str | None = None) -> dict[str, Any]:
    """Fetch live daily prices & update deterministic BUY/SELL/HOLD signals for all active watchlist symbols."""
    started = datetime.now().isoformat(timespec="seconds")
    rules = active_rules()
    strat = strategy or rules["strategy"]
    watchlist = trading_store.list_watchlist(conn, active_only=True)
    scanned = 0
    buys = 0
    sells = 0
    errors = 0
    results: list[dict[str, Any]] = []
    with httpx.Client(timeout=12.0) as client:
        for item in watchlist:
            sym = item["symbol"]
            closes, source = market_data.fetch_daily_closes(sym, client=client)
            if not closes:
                errors += 1
                continue
            sig = market_data.evaluate_signal(closes, strategy=strat)
            trading_store.update_watchlist_quote(
                conn,
                sym,
                last_price=sig["last_price"],
                change_pct=sig["change_pct"],
                sma20=sig["sma20"],
                sma50=sig["sma50"],
                rsi14=sig["rsi14"],
                signal=sig["signal"],
                reason=f"[{source}] {sig['reason']}",
            )
            scanned += 1
            if sig["signal"] == "BUY":
                buys += 1
            elif sig["signal"] == "SELL":
                sells += 1
            results.append({"symbol": sym, "source": source, **sig})
    trading_store.record_run(
        conn,
        kind="scan",
        mode=rules["mode"],
        scanned_count=scanned,
        outcome="ok" if scanned > 0 or not watchlist else "partial",
        detail=f"{scanned} scanned, {buys} BUY, {sells} SELL ({errors} unavailable)",
        started_at=started,
        ended_at=datetime.now().isoformat(timespec="seconds"),
    )
    return {"scanned": scanned, "buys": buys, "sells": sells, "errors": errors, "items": results}


def execute_manual_order(conn, symbol: str, side: str, *, notional_usd: float | None = None) -> dict[str, Any]:
    """Execute one explicit user-triggered BUY or SELL order with full guardrail validation."""
    rules = active_rules()
    sym = trading_store.clean_symbol(symbol)
    if not sym:
        return {"ok": False, "error": "Invalid ticker symbol"}
    side_clean = str(side or "").strip().lower()
    if side_clean not in ("buy", "sell"):
        return {"ok": False, "error": "Side must be 'buy' or 'sell'"}

    # Ensure we have a fresh reference price
    wl_map = {w["symbol"]: w for w in trading_store.list_watchlist(conn)}
    ref_price = float((wl_map.get(sym) or {}).get("last_price") or 0.0)
    if ref_price <= 0:
        closes, _ = market_data.fetch_daily_closes(sym)
        if closes:
            ref_price = float(closes[-1])
    if side_clean == "buy" and ref_price <= 0:
        return {"ok": False, "error": f"Could not fetch a live price for {sym}."}

    account = broker.get_account(conn, mode=rules["mode"])
    positions = broker.list_positions(conn, mode=rules["mode"])

    if side_clean == "buy":
        amt = float(notional_usd) if notional_usd is not None else rules["max_order_usd"]
        ok_guard, reason = check_buy_guardrails(
            conn, symbol=sym, notional_usd=amt, account=account, positions=positions, rules=rules, manual=True
        )
        if not ok_guard:
            trading_store.record_order(
                conn, symbol=sym, side="buy", mode=rules["mode"], strategy="manual",
                notional_usd=amt, qty=0.0, fill_price=ref_price, status="blocked", reason=reason,
            )
            return {"ok": False, "error": reason}
        ok_ord, info = broker.submit_notional_buy(conn, sym, amt, ref_price=ref_price, mode=rules["mode"])
        if not ok_ord:
            return {"ok": False, "error": info.get("error", "Order rejected")}
        trading_store.record_order(
            conn, symbol=sym, side="buy", mode=rules["mode"], strategy="manual",
            notional_usd=info["notional_usd"], qty=info["qty"], fill_price=info["fill_price"],
            status=info["status"], broker_order_id=info.get("broker_order_id", ""),
            reason="Manual buy order from El Grande Stock Trader",
        )
        return {"ok": True, "order": info, "message": f"BUY {sym} (${info['notional_usd']:,.2f} @ ${info['fill_price']:,.2f}) submitted in {rules['mode'].upper()} mode."}

    # SELL (close full position)
    ok_cls, info = broker.close_position(conn, sym, ref_price=ref_price, mode=rules["mode"])
    if not ok_cls:
        return {"ok": False, "error": info.get("error", "Could not close position")}
    trading_store.record_order(
        conn, symbol=sym, side="sell", mode=rules["mode"], strategy="manual",
        notional_usd=info.get("notional_usd", 0.0), qty=info.get("qty", 0.0), fill_price=info.get("fill_price", ref_price),
        status=info.get("status", "filled"), broker_order_id=info.get("broker_order_id", ""),
        reason="Manual close position from El Grande Stock Trader",
    )
    return {"ok": True, "order": info, "message": f"SELL / CLOSE {sym} submitted in {rules['mode'].upper()} mode."}


def run_tick(conn=None, *, force: bool = False, ignore_market_hours: bool = False) -> dict[str, Any]:
    """Run one guarded autonomous trading cycle (called every 15 minutes when TRADING_AUTOPILOT_ENABLED=1)."""
    rules = active_rules()
    if not rules["enabled"] and not force:
        return {"ok": True, "ran": False, "reason": "paused"}

    owns = conn is None
    if conn is None:
        conn = trading_store.connect()
    started = datetime.now().isoformat(timespec="seconds")
    try:
        # Step 1: Always scan latest market quotes & signals
        scan_res = scan_watchlist(conn, strategy=rules["strategy"])
        market_open = ignore_market_hours or (rules["mode"] == "sim" and force) or broker.is_market_open(rules["mode"])
        if not market_open:
            trading_store.record_run(
                conn, kind="autopilot", mode=rules["mode"], scanned_count=scan_res["scanned"],
                outcome="market_closed", detail="US equity market closed — signals updated, no orders placed.",
                started_at=started, ended_at=datetime.now().isoformat(timespec="seconds"),
            )
            return {"ok": True, "ran": True, "market_open": False, "scan": scan_res, "orders": 0, "blocked": 0}

        account = broker.get_account(conn, mode=rules["mode"])
        if not account.get("connected"):
            return {"ok": True, "ran": True, "error": account.get("error"), "scan": scan_res, "orders": 0, "blocked": 0}

        positions = broker.list_positions(conn, mode=rules["mode"])
        wl_map = {w["symbol"]: w for w in trading_store.list_watchlist(conn)}
        orders_placed: list[str] = []
        blocked_notes: list[str] = []

        # Step 2: Check Stop-Loss, Take-Profit, and SELL signals on open positions FIRST (capital protection!)
        for pos in list(positions):
            sym = pos["symbol"]
            plpc = float(pos.get("unrealized_plpc") or 0.0)
            cur_price = float(pos.get("current_price") or (wl_map.get(sym) or {}).get("last_price") or 0.0)
            wl_sig = str((wl_map.get(sym) or {}).get("last_signal") or "HOLD")
            sell_reason = ""
            if plpc <= -abs(rules["stop_loss_pct"]):
                sell_reason = f"Stop-Loss triggered ({plpc:.2f}% <= -{rules['stop_loss_pct']:.1f}%)"
            elif plpc >= abs(rules["take_profit_pct"]):
                sell_reason = f"Take-Profit target hit ({plpc:.2f}% >= +{rules['take_profit_pct']:.1f}%)"
            elif wl_sig == "SELL" and rules["strategy"] != "dividend_dca":
                sell_reason = f"Strategy SELL signal: {(wl_map.get(sym) or {}).get('signal_reason', '')}"
            if sell_reason:
                ok_s, info = broker.close_position(conn, sym, ref_price=cur_price, mode=rules["mode"])
                if ok_s:
                    trading_store.record_order(
                        conn, symbol=sym, side="sell", mode=rules["mode"], strategy=rules["strategy"],
                        notional_usd=info.get("notional_usd", 0.0), qty=info.get("qty", 0.0),
                        fill_price=info.get("fill_price", cur_price), status=info.get("status", "filled"),
                        broker_order_id=info.get("broker_order_id", ""), reason=sell_reason,
                    )
                    orders_placed.append(f"SELL {sym} ({sell_reason})")

        # Refresh account & positions after any protective exits
        account = broker.get_account(conn, mode=rules["mode"])
        positions = broker.list_positions(conn, mode=rules["mode"])
        held_syms = {p["symbol"] for p in positions}

        # Step 3: Check intraday loss circuit breaker BEFORE evaluating any new buys
        if float(account.get("day_pl_pct") or 0.0) <= -abs(rules["daily_loss_limit_pct"]):
            msg = f"CIRCUIT BREAKER ACTIVE: Intraday equity {account['day_pl_pct']:.2f}% hit -{rules['daily_loss_limit_pct']:.1f}% limit. Automated buying halted."
            blocked_notes.append(msg)
            _notify_owner(f"[El Grande Trading] Circuit Breaker Halted ({rules['mode'].upper()})", msg, urgent=True)
        else:
            # Step 4: Evaluate BUY signals under strict risk guardrails
            for item in trading_store.list_watchlist(conn, active_only=True):
                if item["last_signal"] != "BUY":
                    continue
                sym = item["symbol"]
                # Avoid doubling into same symbol unless using steady dividend_dca strategy
                if sym in held_syms and rules["strategy"] != "dividend_dca":
                    continue
                price = float(item.get("last_price") or 0.0)
                if price <= 0:
                    continue
                ok_g, reason = check_buy_guardrails(
                    conn,
                    symbol=sym,
                    notional_usd=rules["max_order_usd"],
                    account=account,
                    positions=positions,
                    rules=rules,
                    manual=False,
                )
                if not ok_g:
                    blocked_notes.append(f"{sym}: {reason}")
                    continue
                ok_b, info = broker.submit_notional_buy(
                    conn, sym, rules["max_order_usd"], ref_price=price, mode=rules["mode"]
                )
                if ok_b:
                    trading_store.record_order(
                        conn, symbol=sym, side="buy", mode=rules["mode"], strategy=rules["strategy"],
                        notional_usd=info["notional_usd"], qty=info["qty"], fill_price=info["fill_price"],
                        status=info["status"], broker_order_id=info.get("broker_order_id", ""),
                        reason=f"Auto BUY ({rules['strategy']}): {item.get('signal_reason', '')}",
                    )
                    orders_placed.append(f"BUY {sym} ${info['notional_usd']:,.2f} @ ${info['fill_price']:,.2f}")
                    account = broker.get_account(conn, mode=rules["mode"])
                    positions = broker.list_positions(conn, mode=rules["mode"])
                    held_syms = {p["symbol"] for p in positions}

        if orders_placed:
            _notify_owner(
                f"[El Grande Trading] {len(orders_placed)} Order(s) Executed ({rules['mode'].upper()})",
                "TOMEY GENERAL COMPANY — AUTOMATED STOCK TRADER\n\n"
                + "\n".join(f"- {o}" for o in orders_placed)
                + f"\n\nAccount Equity: ${account['equity']:,.2f} | Cash: ${account['cash']:,.2f} | Day P&L: ${account['day_pl']:+,.2f} ({account['day_pl_pct']:+.2f}%)",
            )

        trading_store.record_run(
            conn,
            kind="autopilot",
            mode=rules["mode"],
            scanned_count=scan_res["scanned"],
            orders_count=len(orders_placed),
            blocked_count=len(blocked_notes),
            outcome="ok",
            detail=("; ".join(orders_placed or blocked_notes) or "Checked signals — no trades triggered")[:300],
            started_at=started,
            ended_at=datetime.now().isoformat(timespec="seconds"),
        )
        return {
            "ok": True,
            "ran": True,
            "market_open": True,
            "mode": rules["mode"],
            "scan": scan_res,
            "orders": len(orders_placed),
            "order_list": orders_placed,
            "blocked": len(blocked_notes),
            "blocked_notes": blocked_notes,
        }
    finally:
        if owns:
            conn.close()


def companion_snapshot(conn) -> dict[str, Any]:
    """Compact read-only status summary for the KaiOS flip-phone companion feed."""
    rules = active_rules()
    acct = broker.get_account(conn, mode=rules["mode"])
    positions = broker.list_positions(conn, mode=rules["mode"]) if acct.get("connected") else []
    return {
        "mode": rules["mode"],
        "autopilot_running": rules["enabled"],
        "strategy": rules["strategy"],
        "equity": acct.get("equity", 0.0),
        "cash": acct.get("cash", 0.0),
        "day_pl": acct.get("day_pl", 0.0),
        "day_pl_pct": acct.get("day_pl_pct", 0.0),
        "open_positions": len(positions),
        "orders_today": trading_store.orders_today_count(conn, mode=rules["mode"]),
    }
