"""High-Velocity 2-Way (LONG & SHORT) Short-Term + Long-Term Stock Trading Engine.

Supports:
  - Short-Term Intraday Strategies (5-min bars, VWAP/ORB/EMA/MACD/RVOL/RSI7):
      * intraday_scalp_both (2-way LONG & SHORT momentum scalp — default)
      * orb_breakout        (2-way Opening Range Breakout + volume surge)
      * vwap_reversion      (2-way extreme VWAP 1.8σ snapback)
  - Long-Term Swing/Hold Strategies (daily bars):
      * momentum_sma, mean_reversion_rsi, dividend_dca
  - Market-Wide Live Mover Screener (US equities, global ADRs, 2x/3x bull & inverse ETFs).
  - Dynamic % Equity Compounding (down to $1.00 fractional shares for $1 -> $100 runs) OR Fixed $.
  - Dynamic Trailing Stop-Loss, Hard Stop-Loss, Take-Profit, EOD Flat, Daily Loss Breaker & Legal PDT Guard.
"""

from __future__ import annotations

from datetime import datetime
import os
import threading
import time
from typing import Any

import httpx

from config import SMTP
from core.logbook import get_logger
from sequencer import mailer
from trading import broker, intelligence, market_data, screener, store as trading_store

log = get_logger(__name__)

ALL_STRATEGIES = (
    "hayek_price_discovery",
    "intraday_scalp_both",
    "orb_breakout",
    "vwap_reversion",
    "momentum_sma",
    "mean_reversion_rsi",
    "dividend_dca",
)

_fast_thread_started = False
_fast_thread_lock = threading.Lock()
_tick_exec_lock = threading.Lock()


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


def _cfg_bool(key: str, default: bool) -> bool:
    raw = os.environ.get(key)
    if raw is None or str(raw).strip() == "":
        return default
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def active_rules() -> dict[str, Any]:
    strategy = os.environ.get("TRADING_STRATEGY", "hayek_price_discovery").strip().lower()
    if strategy not in ALL_STRATEGIES:
        strategy = "hayek_price_discovery"
    sizing_mode = os.environ.get("TRADING_SIZING_MODE", "pct_equity").strip().lower()
    if sizing_mode not in ("pct_equity", "fixed_usd"):
        sizing_mode = "pct_equity"
    target_action = os.environ.get("TRADING_TARGET_ACTION", "flatten_sweep_pause").strip().lower()
    if target_action not in ("flatten_sweep_pause", "flatten_sweep_continue"):
        target_action = "flatten_sweep_pause"
    return {
        "mode": broker.active_mode(),
        "enabled": _cfg_bool("TRADING_AUTOPILOT_ENABLED", False),
        "strategy": strategy,
        "is_short_term": strategy in market_data.SHORT_TERM_STRATEGIES,
        "allow_short": _cfg_bool("TRADING_ALLOW_SHORT", True),
        "discover_movers": _cfg_bool("TRADING_DISCOVER_MOVERS", True),
        "use_live_intel": _cfg_bool("TRADING_USE_LIVE_INTEL", True),
        "include_leveraged": _cfg_bool("TRADING_INCLUDE_LEVERAGED", True),
        "sizing_mode": sizing_mode,
        "position_size_pct": _cfg_float("TRADING_POSITION_SIZE_PCT", 45.0, 1.0, 99.0),
        "max_order_usd": _cfg_float("TRADING_MAX_ORDER_USD", 500.0, 1.0, 100000.0),
        "max_positions": _cfg_int("TRADING_MAX_POSITIONS", 5, 1, 30),
        "max_daily_orders": _cfg_int("TRADING_MAX_DAILY_ORDERS", 20, 1, 200),
        "min_cash_reserve_usd": _cfg_float("TRADING_MIN_CASH_RESERVE_USD", 0.0, 0.0, 1_000_000.0),
        "daily_loss_limit_pct": _cfg_float("TRADING_DAILY_LOSS_LIMIT_PCT", 8.0, 0.5, 50.0),
        "stop_loss_pct": _cfg_float("TRADING_STOP_LOSS_PCT", 2.5, 0.3, 40.0),
        "take_profit_pct": _cfg_float("TRADING_TAKE_PROFIT_PCT", 6.0, 0.5, 200.0),
        "trailing_stop_pct": _cfg_float("TRADING_TRAILING_STOP_PCT", 1.5, 0.0, 25.0),
        "flatten_eod": _cfg_bool("TRADING_FLATTEN_EOD", True),
        "pdt_guard": _cfg_bool("TRADING_PDT_GUARD", False),
        "poll_seconds": _cfg_int("TRADING_POLL_SECONDS", 60, 15, 900),
        "daily_target_usd": _cfg_float("TRADING_DAILY_TARGET_USD", 100.0, 0.0, 10_000_000.0),
        "target_reset_base_usd": _cfg_float("TRADING_TARGET_RESET_BASE_USD", 1.0, 1.0, 100_000.0),
        "target_action": target_action,
    }


def compute_order_notional(account: dict[str, Any], rules: dict[str, Any]) -> float:
    """Calculate next trade dollar size: supports $1 fractional % compounding OR fixed dollar sizing."""
    avail_cash = max(0.0, float(account.get("cash") or 0.0) - rules["min_cash_reserve_usd"])
    bp = min(avail_cash, float(account.get("buying_power") or avail_cash))
    if bp < 1.0:
        return 0.0
    if rules["sizing_mode"] == "pct_equity":
        eq = max(float(account.get("equity") or 0.0), bp)
        target = max(1.0, eq * (rules["position_size_pct"] / 100.0))
        notional = min(target, bp, rules["max_order_usd"])
    else:
        notional = min(rules["max_order_usd"], bp)
    return round(notional, 2) if notional >= 1.0 else 0.0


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


def check_entry_guardrails(
    conn,
    *,
    symbol: str,
    side: str,
    notional_usd: float,
    account: dict[str, Any],
    positions: list[dict[str, Any]],
    rules: dict[str, Any],
    manual: bool = False,
) -> tuple[bool, str]:
    """Verify configured risk & legal rules BEFORE any LONG or SHORT entry executes."""
    if not account.get("connected"):
        return False, str(account.get("error") or "Brokerage account not connected.")
    if side == "short" and not rules["allow_short"] and not manual:
        return False, "Blocked: Short selling is disabled in Trading Settings."
    if notional_usd < 1.0:
        return False, "Order amount must be at least $1.00."
    if notional_usd > rules["max_order_usd"] + 0.01:
        return False, f"Blocked: ${notional_usd:,.2f} exceeds Max Position Order cap (${rules['max_order_usd']:,.2f})."
    # Daily loss circuit breaker
    if float(account.get("day_pl_pct") or 0.0) <= -abs(rules["daily_loss_limit_pct"]):
        return False, f"Circuit Breaker: Intraday P&L ({account['day_pl_pct']:.2f}%) hit -{rules['daily_loss_limit_pct']:.1f}% daily loss limit."
    # Optional cash reserve floor
    cash_after = float(account.get("cash") or 0.0) - notional_usd
    if cash_after < rules["min_cash_reserve_usd"] - 0.01:
        return False, (
            f"Blocked: Cash after trade (${cash_after:,.2f}) would breach Cash Reserve Floor "
            f"(${rules['min_cash_reserve_usd']:,.2f})."
        )
    if notional_usd > float(account.get("buying_power") or 0.0) + 0.01:
        return False, f"Blocked: Insufficient buying power (${account.get('buying_power', 0):,.2f})."
    # Optional FINRA PDT guard on Alpaca margin accounts < $25k
    if (
        rules["pdt_guard"]
        and rules["mode"] in ("paper", "live")
        and float(account.get("equity") or 0.0) < 25000.0
        and int(account.get("daytrade_count") or 0) >= 3
    ):
        return False, "PDT Guard: Account under $25k has 3 rolling day trades. Pause or switch to Cash Account."
    held_symbols = {p["symbol"] for p in positions}
    if not manual:
        if symbol not in held_symbols and len(positions) >= rules["max_positions"]:
            return False, f"Blocked: Max Open Positions limit reached ({len(positions)}/{rules['max_positions']})."
        if trading_store.orders_today_count(conn, mode=rules["mode"]) >= rules["max_daily_orders"]:
            return False, f"Blocked: Daily order cap reached ({rules['max_daily_orders']}/day)."
    return True, "OK"


# Backward-compatible alias for existing tests/callers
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
    return check_entry_guardrails(
        conn, symbol=symbol, side="long", notional_usd=notional_usd,
        account=account, positions=positions, rules=rules, manual=manual,
    )


def scan_watchlist(
    conn,
    *,
    strategy: str | None = None,
    discover_movers: bool | None = None,
) -> dict[str, Any]:
    """Scan live market-wide movers + pinned watchlist on 5m intraday (short-term) or daily (long-term) bars."""
    started = datetime.now().isoformat(timespec="seconds")
    rules = active_rules()
    strat = strategy or rules["strategy"]
    use_intraday = strat in market_data.SHORT_TERM_STRATEGIES
    do_discover = rules["discover_movers"] if discover_movers is None else discover_movers

    scanned = 0
    buys = 0
    shorts = 0
    sells = 0
    errors = 0
    movers_added = 0
    results: list[dict[str, Any]] = []

    with httpx.Client(timeout=12.0) as client:
        # 1. Live Market-Wide Mover Discovery (gainers, losers, global ADRs, small caps, 2x/3x ETFs)
        if do_discover:
            movers = screener.discover_market_movers(
                limit=16,
                include_leveraged=rules["include_leveraged"],
                client=client,
            )
            open_syms = {p["symbol"] for p in broker.list_positions(conn, mode=rules["mode"])}
            fresh_syms = {m["symbol"] for m in movers} | open_syms
            trading_store.clear_stale_movers(conn, keep_symbols=fresh_syms)
            for m in movers:
                trading_store.upsert_watchlist_symbol(conn, m["symbol"], m["label"], is_mover=True)
                movers_added += 1

        # Pull live Cross-Asset Macro Regime & SEC EDGAR 8-K Material Events once per scan
        macro_data: dict[str, Any] = {}
        sec_by_sym: dict[str, dict[str, Any]] = {}
        sec_recent: list[dict[str, Any]] = []
        if rules["use_live_intel"]:
            try:
                macro_data = intelligence.fetch_macro_regime(client=client)
                sec_pack = intelligence.fetch_recent_sec_8k(client=client)
                sec_by_sym = sec_pack.get("by_symbol") or {}
                sec_recent = sec_pack.get("recent") or []
                trading_store.save_macro_state(conn, macro_data, sec_recent)
                if do_discover:
                    injected = 0
                    for ev in sec_recent:
                        if abs(int(ev.get("score") or 0)) >= 12 and injected < 4:
                            trading_store.upsert_watchlist_symbol(
                                conn, ev["symbol"], f"SEC 8-K: {ev['summary'][:45]}", is_mover=True
                            )
                            movers_added += 1
                            injected += 1
            except Exception as exc:
                log.debug("Live macro/SEC intelligence skipped: %s", exc)

        bench_short, bench_sess = 0.0, 0.0
        cached_spy: tuple[list[dict[str, float]], str] | None = None
        if strat == "hayek_price_discovery":
            spy_bars, spy_src = market_data.fetch_intraday_bars("SPY", interval="5m", client=client)
            if spy_bars:
                bench_short, bench_sess = market_data.benchmark_returns(spy_bars)
                cached_spy = (spy_bars, spy_src)

        watchlist = trading_store.list_watchlist(conn, active_only=True)
        for item in watchlist:
            sym = item["symbol"]
            intel: dict[str, Any] = {}
            if rules["use_live_intel"]:
                try:
                    intel = intelligence.gather_ticker_intelligence(
                        sym, macro=macro_data, sec_by_symbol=sec_by_sym, client=client
                    )
                except Exception as exc:
                    log.debug("Ticker intelligence skipped for %s: %s", sym, exc)

            if use_intraday:
                if sym == "SPY" and cached_spy is not None:
                    bars, source = cached_spy
                else:
                    bars, source = market_data.fetch_intraday_bars(sym, interval="5m", client=client)
                if not bars:
                    errors += 1
                    continue
                sig = market_data.evaluate_intraday_signal(
                    bars,
                    strategy=strat,
                    allow_short=rules["allow_short"],
                    bench_ret_short=bench_short if sym != "SPY" else 0.0,
                    bench_ret_session=bench_sess if sym != "SPY" else 0.0,
                    intel_score=int(intel.get("intel_score") or 0),
                    squeeze_fuel=bool(intel.get("squeeze_fuel")),
                )
            else:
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
                vwap=sig.get("vwap", 0.0),
                rvol=sig.get("rvol", 1.0),
                atr_pct=sig.get("atr_pct", 0.0),
                rsi14=sig["rsi14"],
                conviction=sig.get("conviction", 0),
                intel_score=int(intel.get("intel_score") or 0),
                catalyst_summary=str(intel.get("summary") or ""),
                days_to_cover=float(intel.get("days_to_cover") or 0.0),
                sector=str(intel.get("sector") or ""),
                signal=sig["signal"],
                reason=f"[{source}] {sig['reason']}",
            )
            scanned += 1
            if sig["signal"] == "BUY":
                buys += 1
            elif sig["signal"] == "SHORT":
                shorts += 1
            elif sig["signal"] == "SELL":
                sells += 1
            results.append({"symbol": sym, "source": source, **sig})

    trading_store.record_run(
        conn,
        kind="scan",
        mode=rules["mode"],
        scanned_count=scanned,
        outcome="ok" if scanned > 0 or not watchlist else "partial",
        detail=f"{scanned} scanned ({movers_added} live movers): {buys} LONG, {shorts} SHORT, {sells} EXIT",
        started_at=started,
        ended_at=datetime.now().isoformat(timespec="seconds"),
    )
    return {
        "scanned": scanned,
        "movers_discovered": movers_added,
        "buys": buys,
        "shorts": shorts,
        "sells": sells,
        "errors": errors,
        "items": results,
    }


def execute_manual_order(conn, symbol: str, side: str, *, notional_usd: float | None = None) -> dict[str, Any]:
    """Execute one explicit user-triggered BUY (Long), SHORT, or SELL/CLOSE order."""
    rules = active_rules()
    sym = trading_store.clean_symbol(symbol)
    if not sym:
        return {"ok": False, "error": "Invalid ticker symbol"}
    side_clean = str(side or "").strip().lower()
    if side_clean not in ("buy", "short", "sell", "close"):
        return {"ok": False, "error": "Side must be 'buy', 'short', or 'sell' (close)"}

    wl_map = {w["symbol"]: w for w in trading_store.list_watchlist(conn)}
    ref_price = float((wl_map.get(sym) or {}).get("last_price") or 0.0)
    if ref_price <= 0:
        bars, _ = market_data.fetch_intraday_bars(sym)
        if bars:
            ref_price = float(bars[-1]["c"])
    if side_clean in ("buy", "short") and ref_price <= 0:
        return {"ok": False, "error": f"Could not fetch a live price for {sym}."}

    account = broker.get_account(conn, mode=rules["mode"])
    positions = broker.list_positions(conn, mode=rules["mode"])

    if side_clean in ("buy", "short"):
        amt = float(notional_usd) if notional_usd is not None else compute_order_notional(account, rules)
        if amt < 1.0:
            amt = min(rules["max_order_usd"], float(account.get("buying_power") or 0.0))
        entry_side = "short" if side_clean == "short" else "long"
        ok_guard, reason = check_entry_guardrails(
            conn, symbol=sym, side=entry_side, notional_usd=amt,
            account=account, positions=positions, rules=rules, manual=True,
        )
        if not ok_guard:
            trading_store.record_order(
                conn, symbol=sym, side=side_clean, mode=rules["mode"], strategy="manual",
                notional_usd=amt, qty=0.0, fill_price=ref_price, status="blocked", reason=reason,
            )
            return {"ok": False, "error": reason}
        if entry_side == "short":
            ok_ord, info = broker.submit_short_entry(conn, sym, amt, ref_price=ref_price, mode=rules["mode"])
        else:
            ok_ord, info = broker.submit_notional_buy(conn, sym, amt, ref_price=ref_price, mode=rules["mode"])
        if not ok_ord:
            return {"ok": False, "error": info.get("error", "Order rejected")}
        trading_store.update_position_peak(conn, sym, entry_side, info["fill_price"])
        trading_store.record_order(
            conn, symbol=sym, side=side_clean, mode=rules["mode"], strategy="manual",
            notional_usd=info["notional_usd"], qty=info["qty"], fill_price=info["fill_price"],
            status=info["status"], broker_order_id=info.get("broker_order_id", ""),
            reason=f"Manual {entry_side.upper()} entry from El Grande Stock Trader",
        )
        return {
            "ok": True,
            "order": info,
            "message": f"{entry_side.upper()} {sym} (${info['notional_usd']:,.2f} @ ${info['fill_price']:,.2f}) submitted in {rules['mode'].upper()} mode.",
        }

    # CLOSE / SELL full position (works for both LONG and SHORT)
    ok_cls, info = broker.close_position(conn, sym, ref_price=ref_price, mode=rules["mode"])
    if not ok_cls:
        return {"ok": False, "error": info.get("error", "Could not close position")}
    trading_store.clear_position_peak(conn, sym)
    trading_store.record_order(
        conn, symbol=sym, side="close", mode=rules["mode"], strategy="manual",
        notional_usd=info.get("notional_usd", 0.0), qty=info.get("qty", 0.0), fill_price=info.get("fill_price", ref_price),
        status=info.get("status", "filled"), broker_order_id=info.get("broker_order_id", ""),
        reason="Manual position close from El Grande Stock Trader",
    )
    return {"ok": True, "order": info, "message": f"CLOSED {sym} in {rules['mode'].upper()} mode."}


def _should_trigger_target_sweep(account: dict[str, Any], rules: dict[str, Any]) -> bool:
    """True when account started below daily_target_usd (e.g. $1 -> $100) and equity reached/exceeded target."""
    target = float(rules.get("daily_target_usd") or 0.0)
    if target <= 0.0:
        return False
    eq = float(account.get("equity") or 0.0)
    if eq < target:
        return False
    day_start = float(account.get("last_equity") or account.get("starting_equity") or 0.0)
    if day_start >= target:
        return False
    return True


def execute_profit_sweep(
    conn,
    *,
    reason: str = "",
    manual: bool = False,
) -> dict[str, Any]:
    """Flatten all open positions to cash and sweep profits above base ($1) into the Profit Vault."""
    rules = active_rules()
    mode = rules["mode"]
    base = float(rules["target_reset_base_usd"])
    target = float(rules["daily_target_usd"])
    action = rules["target_action"]

    account = broker.get_account(conn, mode=mode)
    if not account.get("connected"):
        return {"ok": False, "error": account.get("error") or "Brokerage not connected."}

    positions = broker.list_positions(conn, mode=mode)
    closed: list[str] = []
    for pos in list(positions):
        sym = pos["symbol"]
        pos_side = str(pos.get("side") or "long").lower()
        cur_px = float(pos.get("current_price") or pos.get("avg_entry_price") or 0.0)
        ok_c, info = broker.close_position(conn, sym, ref_price=cur_px, mode=mode)
        if ok_c:
            trading_store.clear_position_peak(conn, sym)
            trading_store.record_order(
                conn, symbol=sym, side="close", mode=mode, strategy=rules["strategy"],
                notional_usd=info.get("notional_usd", 0.0), qty=info.get("qty", 0.0),
                fill_price=info.get("fill_price", cur_px), status=info.get("status", "filled"),
                broker_order_id=info.get("broker_order_id", ""),
                reason=reason or f"Target ${target:,.2f} Hit — Flatten & Profit Sweep",
            )
            closed.append(f"CLOSE {pos_side.upper()} {sym}")

    account = broker.get_account(conn, mode=mode)
    eq_before = float(account.get("equity") or 0.0)
    swept = round(max(0.0, eq_before - base), 2)
    note_extra = ""
    status = "swept"

    if mode == "sim":
        swept = trading_store.sim_withdraw_to_base(conn, retain_base_usd=base)
        note_extra = f"Withdrew ${swept:,.2f} to Vault; simulator cash reset to ${base:,.2f}."
    else:
        new_floor = max(float(rules["min_cash_reserve_usd"]), swept)
        os.environ["TRADING_MIN_CASH_RESERVE_USD"] = f"{new_floor:.2f}"
        status = "locked_for_withdrawal"
        note_extra = (
            f"Flattened to cash & locked ${new_floor:,.2f} protected cash reserve floor. "
            "Withdraw via https://app.alpaca.markets/live/dashboard/banking"
        )

    sweep_reason = reason or (
        f"Manual profit sweep (${eq_before:,.2f} -> keep ${base:,.2f})"
        if manual else
        f"Daily Target ${target:,.2f} HIT (${eq_before:,.2f} >= ${target:,.2f})"
    )
    trading_store.record_profit_sweep(
        conn,
        mode=mode,
        equity_before=eq_before,
        swept_usd=swept,
        retained_base_usd=base,
        target_usd=target,
        action="manual_sweep" if manual else action,
        status=status,
        note=f"{sweep_reason}. {note_extra}",
    )
    vault_tot = trading_store.total_swept_profit(conn, mode=mode)
    _notify_owner(
        f"[El Grande Trading] TARGET HIT — ${swept:,.2f} Profit Swept ({mode.upper()})",
        f"TOMEY GENERAL COMPANY — DAILY TARGET PROFIT SWEEP\n\n"
        f"{sweep_reason}\n"
        f"Positions Flattened: {len(closed)}\n"
        f"Equity Before Sweep: ${eq_before:,.2f}\n"
        f"Profit Swept / Locked: ${swept:,.2f}\n"
        f"Base Retained In Play: ${base:,.2f}\n"
        f"Cumulative Vault Total ({mode.upper()}): ${vault_tot:,.2f}\n\n"
        f"{note_extra}",
        urgent=True,
    )
    return {
        "ok": True,
        "swept_usd": swept,
        "equity_before": eq_before,
        "retained_base_usd": base,
        "closed_positions": closed,
        "vault_total_usd": vault_tot,
        "action": action,
        "message": f"TARGET HIT! Flattened {len(closed)} position(s), swept ${swept:,.2f} into Profit Vault (kept ${base:,.2f}).",
    }


def run_tick(conn=None, *, force: bool = False, ignore_market_hours: bool = False) -> dict[str, Any]:
    """Run one high-velocity 2-way guarded trading cycle (1-min intraday or 15-min swing)."""
    rules = active_rules()
    if not rules["enabled"] and not force:
        return {"ok": True, "ran": False, "reason": "paused"}
    if not _tick_exec_lock.acquire(blocking=False):
        return {"ok": True, "ran": False, "reason": "already_running"}

    owns = conn is None
    try:
        if conn is None:
            conn = trading_store.connect()
        started = datetime.now().isoformat(timespec="seconds")

        # 1. Scan live movers & watchlist on 5m intraday (or daily for long-term strategies)
        scan_res = scan_watchlist(conn, strategy=rules["strategy"])
        market_open = ignore_market_hours or (rules["mode"] == "sim" and force) or broker.is_market_open(rules["mode"])
        if not market_open:
            trading_store.record_run(
                conn, kind="autopilot", mode=rules["mode"], scanned_count=scan_res["scanned"],
                outcome="market_closed", detail="US equity market closed — movers & signals updated, no orders placed.",
                started_at=started, ended_at=datetime.now().isoformat(timespec="seconds"),
            )
            return {"ok": True, "ran": True, "market_open": False, "scan": scan_res, "orders": 0, "blocked": 0}

        account = broker.get_account(conn, mode=rules["mode"])
        if not account.get("connected"):
            return {"ok": True, "ran": True, "error": account.get("error"), "scan": scan_res, "orders": 0, "blocked": 0}

        if (
            rules["daily_target_usd"] > 0
            and rules["target_action"] == "flatten_sweep_pause"
            and trading_store.target_hit_today(conn, mode=rules["mode"])
        ):
            trading_store.record_run(
                conn, kind="autopilot", mode=rules["mode"], scanned_count=scan_res["scanned"],
                outcome="target_locked", detail=f"Daily target ${rules['daily_target_usd']:,.2f} already swept today — staying flat.",
                started_at=started, ended_at=datetime.now().isoformat(timespec="seconds"),
            )
            return {
                "ok": True, "ran": True, "market_open": True, "target_locked": True,
                "mode": rules["mode"], "strategy": rules["strategy"], "scan": scan_res,
                "orders": 0, "blocked": 0, "order_list": [], "blocked_list": [],
            }

        if _should_trigger_target_sweep(account, rules):
            sw = execute_profit_sweep(conn)
            sw_orders = list(sw.get("closed_positions") or []) + [f"SWEEP ${sw.get('swept_usd', 0.0):,.2f} -> Vault"]
            trading_store.record_run(
                conn, kind="target_sweep", mode=rules["mode"], scanned_count=scan_res["scanned"],
                orders_count=len(sw_orders), blocked_count=0, outcome="target_hit",
                detail=sw.get("message", "Daily target swept")[:300],
                started_at=started, ended_at=datetime.now().isoformat(timespec="seconds"),
            )
            if rules["target_action"] == "flatten_sweep_pause":
                return {
                    "ok": True, "ran": True, "market_open": True, "target_hit": True,
                    "sweep": sw, "mode": rules["mode"], "strategy": rules["strategy"],
                    "scan": scan_res, "orders": len(sw_orders), "blocked": 0,
                    "order_list": sw_orders, "blocked_list": [],
                }
            account = broker.get_account(conn, mode=rules["mode"])

        positions = broker.list_positions(conn, mode=rules["mode"])
        wl_map = {w["symbol"]: w for w in trading_store.list_watchlist(conn)}
        orders_placed: list[str] = []
        blocked_notes: list[str] = []

        # 2. End-of-Day flat check for intraday strategies (no overnight gap risk!)
        near_close = (not ignore_market_hours) and rules["is_short_term"] and rules["flatten_eod"] and broker.is_near_market_close()

        # 3. Protect capital FIRST: Trailing Stop-Loss, Hard Stop-Loss, Take-Profit, Signal Flip, or EOD Flat
        for pos in list(positions):
            sym = pos["symbol"]
            pos_side = str(pos.get("side") or "long").lower()
            plpc = float(pos.get("unrealized_plpc") or 0.0)
            cur_price = float(pos.get("current_price") or (wl_map.get(sym) or {}).get("last_price") or 0.0)
            entry_price = float(pos.get("avg_entry_price") or cur_price)
            peak_price = trading_store.update_position_peak(conn, sym, pos_side, cur_price)
            wl_sig = str((wl_map.get(sym) or {}).get("last_signal") or "HOLD")

            macro_state = trading_store.load_macro_state(conn) if rules["use_live_intel"] else {}
            vol_mult = float(macro_state.get("vol_stop_mult") or 1.0)
            eff_stop_loss = round(abs(rules["stop_loss_pct"]) * vol_mult, 2)
            trail_pct = round(abs(rules["trailing_stop_pct"]) * vol_mult, 2) if rules["trailing_stop_pct"] > 0 else 0.0
            trailing_hit = False
            if trail_pct > 0 and peak_price > 0 and cur_price > 0:
                if pos_side == "long" and peak_price > entry_price * 1.015:
                    drawdown = ((peak_price - cur_price) / peak_price) * 100.0
                    trailing_hit = drawdown >= trail_pct
                elif pos_side == "short" and peak_price < entry_price * 0.985:
                    bounce = ((cur_price - peak_price) / peak_price) * 100.0
                    trailing_hit = bounce >= trail_pct

            exit_reason = ""
            if near_close:
                exit_reason = "End-of-Day flat (closing intraday position before 4:00 PM ET bell)"
            elif plpc <= -eff_stop_loss:
                exit_reason = f"Stop-Loss hit ({plpc:.2f}% <= -{eff_stop_loss:.1f}%)"
            elif plpc >= abs(rules["take_profit_pct"]):
                exit_reason = f"Take-Profit target hit ({plpc:+.2f}% >= +{rules['take_profit_pct']:.1f}%)"
            elif trailing_hit:
                exit_reason = f"Trailing Stop locked profit (peak ${peak_price:.2f} -> ${cur_price:.2f}, P&L {plpc:+.2f}%)"
            elif pos_side == "long" and wl_sig in ("SELL", "SHORT") and rules["strategy"] != "dividend_dca":
                exit_reason = f"Signal flipped {wl_sig} on LONG position"
            elif pos_side == "short" and wl_sig == "BUY":
                exit_reason = "Signal flipped BUY on SHORT position"

            if exit_reason:
                ok_s, info = broker.close_position(conn, sym, ref_price=cur_price, mode=rules["mode"])
                if ok_s:
                    trading_store.clear_position_peak(conn, sym)
                    trading_store.record_order(
                        conn, symbol=sym, side="close", mode=rules["mode"], strategy=rules["strategy"],
                        notional_usd=info.get("notional_usd", 0.0), qty=info.get("qty", 0.0),
                        fill_price=info.get("fill_price", cur_price), status=info.get("status", "filled"),
                        broker_order_id=info.get("broker_order_id", ""), reason=exit_reason,
                    )
                    orders_placed.append(f"CLOSE {pos_side.upper()} {sym} ({exit_reason})")

        # Refresh account & positions after exits
        account = broker.get_account(conn, mode=rules["mode"])
        positions = broker.list_positions(conn, mode=rules["mode"])
        held_syms = {p["symbol"] for p in positions}

        # 4. Evaluate NEW HIGH-CONVICTION ENTRIES (LONG & SHORT) unless near close or circuit breaker tripped
        if near_close:
            blocked_notes.append("Near 4:00 PM ET close — skipping new intraday entries.")
        elif float(account.get("day_pl_pct") or 0.0) <= -abs(rules["daily_loss_limit_pct"]):
            msg = f"CIRCUIT BREAKER: Intraday P&L {account['day_pl_pct']:.2f}% hit -{rules['daily_loss_limit_pct']:.1f}% limit. New entries paused."
            blocked_notes.append(msg)
            _notify_owner(f"[El Grande Trading] Circuit Breaker Halted ({rules['mode'].upper()})", msg, urgent=True)
        else:
            # Watchlist is already sorted by BUY/SHORT + highest ABS(conviction) first!
            for item in trading_store.list_watchlist(conn, active_only=True):
                sig = str(item.get("last_signal") or "HOLD").upper()
                if sig not in ("BUY", "SHORT"):
                    continue
                sym = item["symbol"]
                if sym in held_syms and rules["strategy"] != "dividend_dca":
                    continue
                price = float(item.get("last_price") or 0.0)
                if price <= 0:
                    continue
                entry_side = "short" if sig == "SHORT" else "long"
                notional = compute_order_notional(account, rules)
                if notional < 1.0:
                    blocked_notes.append(f"{sym}: Available compounding size under $1.00.")
                    break
                ok_g, reason = check_entry_guardrails(
                    conn, symbol=sym, side=entry_side, notional_usd=notional,
                    account=account, positions=positions, rules=rules, manual=False,
                )
                if not ok_g:
                    blocked_notes.append(f"{sym}: {reason}")
                    continue
                if entry_side == "short":
                    ok_e, info = broker.submit_short_entry(conn, sym, notional, ref_price=price, mode=rules["mode"])
                else:
                    ok_e, info = broker.submit_notional_buy(conn, sym, notional, ref_price=price, mode=rules["mode"])
                if ok_e:
                    trading_store.update_position_peak(conn, sym, entry_side, info["fill_price"])
                    trading_store.record_order(
                        conn, symbol=sym, side=sig.lower(), mode=rules["mode"], strategy=rules["strategy"],
                        notional_usd=info["notional_usd"], qty=info["qty"], fill_price=info["fill_price"],
                        status=info["status"], broker_order_id=info.get("broker_order_id", ""),
                        reason=f"Auto {sig} ({rules['strategy']}): {item.get('signal_reason', '')}",
                    )
                    orders_placed.append(f"{sig} {sym} ${info['notional_usd']:,.2f} @ ${info['fill_price']:,.2f}")
                    account = broker.get_account(conn, mode=rules["mode"])
                    positions = broker.list_positions(conn, mode=rules["mode"])
                    held_syms = {p["symbol"] for p in positions}
                else:
                    blocked_notes.append(f"{sym} ({sig}): {info.get('error', 'rejected')}")

        if orders_placed:
            _notify_owner(
                f"[El Grande Trading] {len(orders_placed)} Order(s) ({rules['mode'].upper()})",
                "TOMEY GENERAL COMPANY — HIGH-VELOCITY 2-WAY STOCK TRADER\n\n"
                + "\n".join(f"- {o}" for o in orders_placed)
                + f"\n\nEquity: ${account['equity']:,.2f} | Cash: ${account['cash']:,.2f} | Day P&L: ${account['day_pl']:+,.2f} ({account['day_pl_pct']:+.2f}%)",
            )

        trading_store.record_run(
            conn,
            kind="autopilot",
            mode=rules["mode"],
            scanned_count=scan_res["scanned"],
            orders_count=len(orders_placed),
            blocked_count=len(blocked_notes),
            outcome="ok",
            detail=("; ".join(orders_placed or blocked_notes) or "Scanned live movers — waiting for high-conviction setup")[:300],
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
        if owns and conn is not None:
            conn.close()
        _tick_exec_lock.release()


def start_fast_trader_thread() -> None:
    """Start daemon loop polling every TRADING_POLL_SECONDS (default 60s) during market hours when enabled."""
    global _fast_thread_started
    with _fast_thread_lock:
        if _fast_thread_started:
            return
        _fast_thread_started = True

    def _loop() -> None:
        time.sleep(15.0)
        while True:
            poll_s = 60
            try:
                rules = active_rules()
                poll_s = rules["poll_seconds"]
                if rules["enabled"] and broker.is_market_open(rules["mode"]):
                    run_tick()
            except Exception as exc:
                log.warning("Fast intraday trader tick error: %s", exc)
            time.sleep(max(15, int(poll_s)))

    threading.Thread(target=_loop, name="eg-fast-trader", daemon=True).start()


def companion_snapshot(conn) -> dict[str, Any]:
    """Compact read-only status summary for the KaiOS flip-phone companion feed."""
    rules = active_rules()
    acct = broker.get_account(conn, mode=rules["mode"])
    positions = broker.list_positions(conn, mode=rules["mode"]) if acct.get("connected") else []
    return {
        "mode": rules["mode"],
        "autopilot_running": rules["enabled"],
        "strategy": rules["strategy"],
        "allow_short": rules["allow_short"],
        "equity": acct.get("equity", 0.0),
        "cash": acct.get("cash", 0.0),
        "day_pl": acct.get("day_pl", 0.0),
        "day_pl_pct": acct.get("day_pl_pct", 0.0),
        "open_positions": len(positions),
        "orders_today": trading_store.orders_today_count(conn, mode=rules["mode"]),
        "daily_target_usd": rules["daily_target_usd"],
        "vault_total_usd": trading_store.total_swept_profit(conn, mode=rules["mode"]),
        "target_hit_today": trading_store.target_hit_today(conn, mode=rules["mode"]),
        "macro_regime": trading_store.load_macro_state(conn).get("regime", "BALANCED"),
        "vix": trading_store.load_macro_state(conn).get("vix", 16.0),
    }
