"""Real-Data Historical 5-Minute Intraday Walk-Forward Backtester for El Grande Stock Trader.

Pulls ACTUAL historical 5-minute OHLCV bars (last 5 trading sessions, ~390 bars/symbol)
from live exchange feeds (Alpaca / Yahoo query2), replays the selected strategy bar-by-bar
chronologically (including SPY benchmark-relative Hayekian dispersion), applies realistic
0.05% spread/slippage, stop-loss, trailing stop, take-profit, % equity compounding, and
$100 profit-sweep vault rules, and returns empirical win rate, profit factor, drawdown,
and trade-by-trade audit log.
"""

from __future__ import annotations

from typing import Any

import httpx

from trading import engine, market_data, store as trading_store


def run_real_data_backtest(
    conn=None,
    *,
    symbols: list[str] | None = None,
    strategy: str | None = None,
    starting_cash: float = 100.0,
    max_symbols: int = 8,
    slippage_bps: float = 5.0,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Replay actual historical 5-minute market bars through the live strategy engine."""
    rules = engine.active_rules()
    strat = str(strategy or rules["strategy"]).strip().lower()
    if strat not in engine.ALL_STRATEGIES:
        strat = "hayek_price_discovery"
    use_intraday = strat in market_data.SHORT_TERM_STRATEGIES
    allow_short = bool(rules["allow_short"])
    stop_loss_pct = float(rules["stop_loss_pct"])
    take_profit_pct = float(rules["take_profit_pct"])
    trailing_stop_pct = float(rules["trailing_stop_pct"])
    pos_size_pct = float(rules["position_size_pct"])
    sizing_mode = str(rules["sizing_mode"])
    max_order_usd = float(rules["max_order_usd"])
    max_positions = int(rules["max_positions"])
    daily_target = float(rules["daily_target_usd"])
    reset_base = float(rules["target_reset_base_usd"])

    if not symbols:
        if conn is not None:
            wl = trading_store.list_watchlist(conn, active_only=True)
            symbols = [w["symbol"] for w in wl[:max_symbols]]
        else:
            symbols = ["NVDA", "TSLA", "TQQQ", "SQQQ", "SOXL", "SOXS", "SPY", "QQQ"][:max_symbols]

    clean_syms = [trading_store.clean_symbol(s) for s in symbols if trading_store.clean_symbol(s)]
    clean_syms = list(dict.fromkeys(clean_syms))[:max_symbols]

    owns_client = client is None
    if owns_client:
        client = httpx.Client(timeout=12.0, follow_redirects=True)

    series: dict[str, list[dict[str, float]]] = {}
    spy_bars: list[dict[str, float]] = []
    sources: dict[str, str] = {}
    try:
        if use_intraday:
            spy_bars, spy_src = market_data.fetch_intraday_bars("SPY", interval="5m", client=client)
            if spy_bars:
                sources["SPY"] = spy_src
            for sym in clean_syms:
                if sym == "SPY" and spy_bars:
                    series[sym] = spy_bars
                    continue
                bars, src = market_data.fetch_intraday_bars(sym, interval="5m", client=client)
                if len(bars) >= 35:
                    series[sym] = bars
                    sources[sym] = src
        else:
            for sym in clean_syms:
                closes, src = market_data.fetch_daily_closes(sym, client=client)
                if len(closes) >= 55:
                    series[sym] = [{"o": c, "h": c, "l": c, "c": c, "v": 100000.0} for c in closes]
                    sources[sym] = src
    finally:
        if owns_client:
            client.close()

    if not series:
        return {
            "ok": False,
            "error": "Could not fetch enough historical bars for backtest symbols.",
            "strategy": strat,
        }

    # Align on shortest bar count across symbols so we step chronologically without look-ahead bias
    min_len = min(len(v) for v in series.values())
    if spy_bars:
        min_len = min(min_len, len(spy_bars))
    warmup = 30 if use_intraday else 52
    if min_len <= warmup + 2:
        return {
            "ok": False,
            "error": f"Insufficient bar history ({min_len} bars) to replay {strat}.",
            "strategy": strat,
        }

    aligned = {sym: bars[-min_len:] for sym, bars in series.items()}
    aligned_spy = spy_bars[-min_len:] if spy_bars else []

    slip = max(0.0, float(slippage_bps)) / 10000.0
    cash = max(1.0, float(starting_cash))
    start_eq = cash
    vault = 0.0
    sweep_count = 0
    open_pos: dict[str, dict[str, Any]] = {}
    trades: list[dict[str, Any]] = []
    peak_total = cash
    max_dd_pct = 0.0

    def _equity_at(step_i: int) -> float:
        eq = cash
        for sym, pos in open_pos.items():
            px = aligned[sym][step_i]["c"]
            cost = pos["qty"] * pos["entry"]
            if pos["side"] == "short":
                pnl = (pos["entry"] - px) * pos["qty"]
                eq += max(0.0, cost + pnl)
            else:
                eq += pos["qty"] * px
        return eq

    def _close_pos(sym: str, raw_px: float, reason: str, step_i: int) -> None:
        nonlocal cash
        pos = open_pos.pop(sym)
        side = pos["side"]
        fill = raw_px * (1.0 + slip) if side == "short" else raw_px * (1.0 - slip)
        cost = pos["qty"] * pos["entry"]
        pnl = (pos["entry"] - fill) * pos["qty"] if side == "short" else (fill - pos["entry"]) * pos["qty"]
        proceeds = max(0.0, cost + pnl)
        cash += proceeds
        pnl_pct = (pnl / cost * 100.0) if cost > 0 else 0.0
        trades.append({
            "bar": step_i,
            "symbol": sym,
            "side": side.upper(),
            "entry": round(pos["entry"], 3),
            "exit": round(fill, 3),
            "pnl_usd": round(pnl, 2),
            "pnl_pct": round(pnl_pct, 2),
            "reason": reason,
        })

    for i in range(warmup, min_len):
        bench_s, bench_sess = (0.0, 0.0)
        if aligned_spy and strat == "hayek_price_discovery":
            bench_s, bench_sess = market_data.benchmark_returns(aligned_spy[: i + 1])

        # 1. Evaluate signals for all symbols strictly using bars[:i+1] (zero look-ahead!)
        signals: list[tuple[str, dict[str, Any], float]] = []
        for sym, bars in aligned.items():
            window = bars[: i + 1]
            px = window[-1]["c"]
            if use_intraday:
                sig = market_data.evaluate_intraday_signal(
                    window,
                    strategy=strat,
                    allow_short=allow_short,
                    bench_ret_short=bench_s if sym != "SPY" else 0.0,
                    bench_ret_session=bench_sess if sym != "SPY" else 0.0,
                )
            else:
                sig = market_data.evaluate_signal([b["c"] for b in window], strategy=strat)
            signals.append((sym, sig, px))
        sig_map = {sym: sig for sym, sig, _ in signals}

        # 2. Check automatic $100 target sweep (only if started below target)
        cur_eq = _equity_at(i)
        if daily_target > 0 and start_eq < daily_target and cur_eq >= daily_target:
            for sym in list(open_pos.keys()):
                _close_pos(sym, aligned[sym][i]["c"], f"Target ${daily_target:,.0f} Sweep", i)
            swept = round(max(0.0, cash - reset_base), 2)
            vault += swept
            cash = round(min(cash, reset_base), 2)
            sweep_count += 1
            cur_eq = cash

        # 3. Manage open positions (Hard SL, Take-Profit, Trailing Stop, Signal Flip)
        for sym in list(open_pos.keys()):
            pos = open_pos[sym]
            px = aligned[sym][i]["c"]
            side = pos["side"]
            entry = pos["entry"]
            if side == "long":
                pos["peak"] = max(pos["peak"], px)
                plpc = ((px - entry) / entry) * 100.0
                trail_hit = (
                    trailing_stop_pct > 0
                    and pos["peak"] > entry * 1.015
                    and ((pos["peak"] - px) / pos["peak"]) * 100.0 >= trailing_stop_pct
                )
            else:
                pos["peak"] = min(pos["peak"], px)
                plpc = ((entry - px) / entry) * 100.0
                trail_hit = (
                    trailing_stop_pct > 0
                    and pos["peak"] < entry * 0.985
                    and ((px - pos["peak"]) / pos["peak"]) * 100.0 >= trailing_stop_pct
                )
            s_now = sig_map.get(sym, {}).get("signal", "HOLD")
            reason = ""
            if plpc <= -abs(stop_loss_pct):
                reason = f"Stop-Loss ({plpc:.1f}%)"
            elif plpc >= abs(take_profit_pct):
                reason = f"Take-Profit ({plpc:+.1f}%)"
            elif trail_hit:
                reason = f"Trailing Stop ({plpc:+.1f}%)"
            elif side == "long" and s_now in ("SELL", "SHORT"):
                reason = f"Flip {s_now}"
            elif side == "short" and s_now == "BUY":
                reason = "Flip BUY"
            if reason:
                _close_pos(sym, px, reason, i)

        # 4. Open new highest-conviction entries
        signals.sort(key=lambda x: abs(int(x[1].get("conviction") or 0)), reverse=True)
        for sym, sig, px in signals:
            if len(open_pos) >= max_positions or sym in open_pos:
                continue
            s_dir = sig["signal"]
            if s_dir not in ("BUY", "SHORT"):
                continue
            if cash < 1.0 or px <= 0:
                break
            eq_now = _equity_at(i)
            if sizing_mode == "pct_equity":
                target_sz = max(1.0, eq_now * (pos_size_pct / 100.0))
                notional = min(target_sz, cash, max_order_usd)
            else:
                notional = min(max_order_usd, cash)
            if notional < 1.0:
                continue
            side = "short" if s_dir == "SHORT" else "long"
            fill = px * (1.0 - slip) if side == "short" else px * (1.0 + slip)
            qty = notional / fill
            cash -= notional
            open_pos[sym] = {"side": side, "qty": qty, "entry": fill, "peak": fill}

        tot_wealth = _equity_at(i) + vault
        if tot_wealth > peak_total:
            peak_total = tot_wealth
        dd = ((peak_total - tot_wealth) / peak_total * 100.0) if peak_total > 0 else 0.0
        if dd > max_dd_pct:
            max_dd_pct = dd

    # Flatten any open positions at final bar for clean mark-to-market accounting
    for sym in list(open_pos.keys()):
        _close_pos(sym, aligned[sym][-1]["c"], "End of Backtest Window", min_len - 1)

    end_eq = round(cash, 2)
    total_wealth = round(end_eq + vault, 2)
    ret_pct = round(((total_wealth - start_eq) / start_eq) * 100.0, 2) if start_eq > 0 else 0.0
    wins = [t for t in trades if t["pnl_usd"] > 0]
    losses = [t for t in trades if t["pnl_usd"] <= 0]
    gross_win = sum(t["pnl_usd"] for t in wins)
    gross_loss = abs(sum(t["pnl_usd"] for t in losses))
    pf = round(gross_win / gross_loss, 2) if gross_loss > 0 else (99.0 if gross_win > 0 else 0.0)
    win_rate = round((len(wins) / len(trades)) * 100.0, 1) if trades else 0.0

    return {
        "ok": True,
        "strategy": strat,
        "timeframe": "5m intraday (last 5 trading days)" if use_intraday else "1d daily",
        "symbols_tested": list(aligned.keys()),
        "bars_replayed": min_len - warmup,
        "starting_equity": round(start_eq, 2),
        "ending_equity": end_eq,
        "swept_vault_usd": round(vault, 2),
        "sweep_count": sweep_count,
        "total_wealth_usd": total_wealth,
        "total_return_pct": ret_pct,
        "trades_count": len(trades),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_pct": win_rate,
        "profit_factor": pf,
        "max_drawdown_pct": round(max_dd_pct, 2),
        "recent_trades": trades[-15:][::-1],
        "message": (
            f"Real-Data Backtest ({strat}, {len(aligned)} symbols, {min_len - warmup} bars): "
            f"${start_eq:,.2f} -> ${total_wealth:,.2f} ({ret_pct:+.2f}%) · "
            f"{len(trades)} trades ({win_rate:.1f}% win rate, PF {pf:.2f}, Max DD -{max_dd_pct:.2f}%)."
        ),
    }
