"""El Grande Stock Trader web workspace (/trading) & JSON APIs.

Built for Tomey General Company LLC — matches El Grande's pure black (#000000),
teal (#00beb6 / #00c4bf), and red (#c9031e) palette with hard risk guardrails.
"""

from __future__ import annotations

import html
import os
import subprocess
import sys
from typing import Any

from flask import Blueprint, Response, jsonify, request

from pathlib import Path

from trading import broker, engine, store as trading_store
from webui.theme import EL_GRANDE_CSS, shell_close, shell_open

_DESK_DIR = Path(__file__).resolve().parents[2] / "integrations" / "all_by_devoll"

bp = Blueprint("trading", __name__)

_TRADING_KEYS = (
    "TRADING_AUTOPILOT_ENABLED",
    "TRADING_MODE",
    "TRADING_STRATEGY",
    "TRADING_MAX_ORDER_USD",
    "TRADING_MAX_POSITIONS",
    "TRADING_MAX_DAILY_ORDERS",
    "TRADING_MIN_CASH_RESERVE_USD",
    "TRADING_DAILY_LOSS_LIMIT_PCT",
    "TRADING_STOP_LOSS_PCT",
    "TRADING_TAKE_PROFIT_PCT",
    "ALPACA_API_KEY",
    "ALPACA_API_SECRET",
)


def _import_office_settings():
    try:
        import office_settings
        return office_settings
    except ImportError:
        if _DESK_DIR.is_dir() and str(_DESK_DIR) not in sys.path:
            sys.path.insert(0, str(_DESK_DIR))
        import office_settings
        return office_settings


def _load_saved_settings() -> dict[str, str]:
    try:
        return _import_office_settings().existing()
    except Exception:
        return {}


def _save_desk_settings(updates: dict[str, str]) -> None:
    try:
        _import_office_settings().save(updates)
    except ImportError:
        pass
    for k, v in updates.items():
        os.environ[k] = v


def _cfg(key: str, default: str = "") -> str:
    val = os.environ.get(key)
    if val is not None and str(val).strip() != "":
        return str(val).strip()
    return str(_load_saved_settings().get(key) or default).strip()


def _sync_trading_env() -> None:
    saved = _load_saved_settings()
    for k in _TRADING_KEYS:
        if k not in os.environ and saved.get(k):
            os.environ[k] = saved[k]


def _ensure_linux_timer_enabled() -> None:
    if sys.platform != "linux":
        return
    try:
        subprocess.run(
            ["systemctl", "--user", "enable", "--now", "el-grande-outreach-send.timer"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def _safe_float(raw: Any, default: float, lo: float, hi: float) -> str:
    try:
        v = float(str(raw if raw not in (None, "") else default).strip())
    except (ValueError, TypeError):
        v = default
    return f"{max(lo, min(hi, v)):.2f}"


def _safe_int(raw: Any, default: int, lo: int, hi: int) -> str:
    try:
        v = int(float(str(raw if raw not in (None, "") else default).strip()))
    except (ValueError, TypeError):
        v = default
    return str(max(lo, min(hi, v)))


def _sig_badge(sig: str) -> str:
    s = str(sig or "HOLD").upper()
    if s == "BUY":
        return '<span style="padding:3px 9px;border-radius:6px;background:#0c7c59;color:#fff;font-weight:900;font-size:11px">BUY</span>'
    if s == "SELL":
        return '<span style="padding:3px 9px;border-radius:6px;background:#c9031e;color:#fff;font-weight:900;font-size:11px">SELL</span>'
    return '<span style="padding:3px 9px;border-radius:6px;background:#1f2937;color:#fff;font-weight:800;font-size:11px">HOLD</span>'


def _render_trading_page() -> str:
    _sync_trading_env()
    rules = engine.active_rules()
    mode = rules["mode"]
    enabled = rules["enabled"]
    conn = trading_store.connect()
    try:
        acct = broker.get_account(conn, mode=mode)
        positions = broker.list_positions(conn, mode=mode) if acct.get("connected") else []
        watchlist = trading_store.list_watchlist(conn)
        orders = trading_store.list_orders(conn, limit=25)
        runs = trading_store.recent_runs(conn, limit=8)
        orders_today = trading_store.orders_today_count(conn, mode=mode)
    finally:
        conn.close()

    mkt_open = broker.is_market_open(mode)
    mkt_badge = (
        '<span style="padding:4px 10px;border-radius:6px;background:#0c7c59;color:#fff;font-weight:800;font-size:12px">US MARKET OPEN</span>'
        if mkt_open else
        '<span style="padding:4px 10px;border-radius:6px;background:#374151;color:#fff;font-weight:800;font-size:12px">US MARKET CLOSED</span>'
    )
    if mode == "live":
        mode_badge = '<span style="padding:4px 10px;border-radius:6px;background:#c9031e;color:#fff;font-weight:900;font-size:12px">ALPACA LIVE MONEY</span>'
    elif mode == "paper":
        mode_badge = '<span style="padding:4px 10px;border-radius:6px;background:#0369a1;color:#fff;font-weight:900;font-size:12px">ALPACA PAPER</span>'
    else:
        mode_badge = '<span style="padding:4px 10px;border-radius:6px;background:#007a76;color:#fff;font-weight:900;font-size:12px">BUILT-IN SIMULATOR ($25K PAPER)</span>'

    auto_badge = (
        '<span id="tr-badge" style="padding:4px 11px;border-radius:6px;background:#0c7c59;color:#fff;font-weight:900;font-size:12px">TRADING AUTOPILOT ON</span>'
        if enabled else
        '<span id="tr-badge" style="padding:4px 11px;border-radius:6px;background:#c9031e;color:#fff;font-weight:900;font-size:12px">TRADING PAUSED</span>'
    )

    err_banner = ""
    if not acct.get("connected"):
        err_banner = (
            f'<div style="margin-bottom:14px;padding:12px 14px;border-radius:8px;background:#5c0814;border:1px solid #ff7b8a;color:#fff">'
            f'<strong>Brokerage Connection Notice:</strong> {html.escape(str(acct.get("error") or "Configure Alpaca API keys below or use Built-In Simulator."))}'
            f'</div>'
        )

    # Open positions rows
    pos_rows = ""
    for p in positions:
        pl = float(p["unrealized_pl"])
        pl_col = "#7bf5c7" if pl >= 0 else "#ffb3bc"
        sym_esc = html.escape(p["symbol"])
        pos_rows += (
            f"<tr>"
            f"<td><strong>{sym_esc}</strong></td>"
            f"<td>{p['qty']:.4f}</td>"
            f"<td>${p['avg_entry_price']:,.2f}</td>"
            f"<td>${p['current_price']:,.2f}</td>"
            f"<td><strong>${p['market_value']:,.2f}</strong></td>"
            f"<td style='color:{pl_col};font-weight:800'>${pl:+,.2f} ({p['unrealized_plpc']:+.2f}%)</td>"
            f"<td><button type='button' onclick=\"placeOrder('{sym_esc}','sell')\" style='padding:5px 10px;font-size:12px;background:#c9031e'>Close</button></td>"
            f"</tr>"
        )
    if not pos_rows:
        pos_rows = "<tr><td colspan='7' class='muted'>No open equity/ETF positions yet. Click <strong>Scan Market Now</strong> and test a guarded BUY or turn Autopilot ON.</td></tr>"

    # Watchlist rows
    wl_rows = ""
    for w in watchlist:
        sym = html.escape(w["symbol"])
        px = f"${w['last_price']:,.2f}" if w["last_price"] > 0 else "—"
        chg_v = float(w["change_pct"] or 0.0)
        chg_col = "#7bf5c7" if chg_v >= 0 else "#ffb3bc"
        chg_str = f"{chg_v:+.2f}%" if w["last_price"] > 0 else "—"
        s20 = f"${w['sma20']:,.2f}" if w["sma20"] > 0 else "—"
        s50 = f"${w['sma50']:,.2f}" if w["sma50"] > 0 else "—"
        r14 = f"{w['rsi14']:.1f}" if w["last_price"] > 0 else "—"
        wl_rows += (
            f"<tr>"
            f"<td><strong>{sym}</strong><div style='font-size:11px;opacity:.85'>{html.escape(w['label'] or '')}</div></td>"
            f"<td><strong>{px}</strong><div style='font-size:11px;color:{chg_col};font-weight:700'>{chg_str}</div></td>"
            f"<td>{s20} / {s50}</td>"
            f"<td>{r14}</td>"
            f"<td>{_sig_badge(w['last_signal'])}<div style='font-size:11px;opacity:.9;margin-top:3px'>{html.escape(w['signal_reason'] or 'Click Scan Market Now')}</div></td>"
            f"<td><div style='display:flex;gap:5px;flex-wrap:wrap'>"
            f"<button type='button' onclick=\"placeOrder('{sym}','buy')\" style='padding:5px 9px;font-size:12px;background:#0c7c59'>Buy ${int(rules['max_order_usd'])}</button>"
            f"<button type='button' onclick=\"removeTicker('{sym}')\" style='padding:5px 8px;font-size:12px;background:#374151'>✕</button>"
            f"</div></td>"
            f"</tr>"
        )

    # Order audit rows
    ord_rows = ""
    for o in orders:
        side_col = "#0c7c59" if o["side"] == "buy" else "#c9031e"
        ord_rows += (
            f"<tr>"
            f"<td style='font-size:12px'>{html.escape(str(o['created_at'])[5:16])}</td>"
            f"<td><span style='padding:2px 7px;border-radius:4px;background:{side_col};color:#fff;font-size:11px;font-weight:800'>{html.escape(o['side'].upper())}</span></td>"
            f"<td><strong>{html.escape(o['symbol'])}</strong></td>"
            f"<td>${float(o['notional_usd']):,.2f} <span style='font-size:11px;opacity:.8'>@ ${float(o['fill_price']):,.2f}</span></td>"
            f"<td style='font-size:12px'>{html.escape(o['mode'].upper())} · {html.escape(o['status'])}</td>"
            f"<td style='font-size:12px'>{html.escape(o['reason'] or '')}</td>"
            f"</tr>"
        )
    if not ord_rows:
        ord_rows = "<tr><td colspan='6' class='muted'>No orders recorded yet. Every trade and guardrail block is logged here automatically.</td></tr>"

    # Recent runs
    run_rows = ""
    for r in runs:
        run_rows += (
            f"<tr>"
            f"<td style='font-size:12px'>{html.escape(str(r['started_at'])[5:16])}</td>"
            f"<td>{html.escape(r['kind'])} ({html.escape(r['mode'])})</td>"
            f"<td>{r['scanned_count']} scanned · {r['orders_count']} orders · {r['blocked_count']} guarded</td>"
            f"<td style='font-size:12px'>{html.escape(r['outcome'])}: {html.escape(r['detail'] or '')}</td>"
            f"</tr>"
        )
    if not run_rows:
        run_rows = "<tr><td colspan='4' class='muted'>No trading scans run yet.</td></tr>"

    def _sel(cond: bool) -> str:
        return " selected" if cond else ""

    has_alpaca = broker.alpaca_configured()
    alpaca_hint = "Configured (leave blank to keep existing keys)" if has_alpaca else "Optional — leave blank for Built-In Simulator"
    sim_reset_btn = (
        '<button type="button" onclick="resetSim()" style="background:#374151">Reset $25k Simulator</button>'
        if mode == "sim" else ""
    )

    day_pl = float(acct.get("day_pl") or 0.0)
    day_pl_col = "#7bf5c7" if day_pl >= 0 else "#ffb3bc"

    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>El Grande — Stock Trader &amp; Holding Treasury</title>"
        f"<style>{EL_GRANDE_CSS}"
        ".tr-kpi{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:10px;margin:14px 0}"
        ".tr-box{background:rgba(0,0,0,.42);border:1px solid rgba(255,255,255,.38);border-radius:10px;padding:12px}"
        ".tr-box strong{display:block;font-size:21px;color:#fff;margin-top:4px}"
        ".tr-table{width:100%;border-collapse:collapse;margin-top:8px}"
        ".tr-table th,.tr-table td{padding:9px 8px;border-bottom:1px solid rgba(255,255,255,.28);text-align:left;font-size:13px;vertical-align:top}"
        ".tr-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:10px}"
        "</style></head><body>"
        + shell_open(
            "trading",
            "Stock Trader — Guarded Equities & ETF Engine",
            f"Long-only cash-backed stock &amp; ETF automation for Tomey General Company LLC · {mode_badge} · {mkt_badge} · {auto_badge}",
        )
        + err_banner
        + f"""
<div class="card">
  <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">
    <button type="button" onclick="toggleTrading(true)" style="background:#0c7c59">Start Trading Autopilot</button>
    <button type="button" onclick="toggleTrading(false)" style="background:#c9031e">KILL SWITCH — Pause Trading</button>
    <button type="button" onclick="runTrAction('/api/trading/scan','Scanning live quotes &amp; computing SMA/RSI signals…')">Scan Market Now</button>
    <button type="button" onclick="runTrAction('/api/trading/tick','Running one guarded strategy cycle…')" style="background:#007a76">Run Guarded Cycle Now</button>
    {sim_reset_btn}
  </div>
  <div id="tr-status" class="status-bar" style="margin-top:10px">
    Account: {html.escape(str(acct.get('account_label') or mode.upper()))} · Strategy: <strong>{html.escape(rules['strategy'])}</strong> · Hard Caps: Max ${rules['max_order_usd']:,.0f}/trade, Reserve Floor ${rules['min_cash_reserve_usd']:,.0f}, Stop-Loss -{rules['stop_loss_pct']:.1f}%, Daily Breaker -{rules['daily_loss_limit_pct']:.1f}%.
  </div>

  <div class="tr-kpi">
    <div class="tr-box"><span style="font-size:12px;opacity:.85">Portfolio Equity</span><strong>${float(acct.get('equity') or 0):,.2f}</strong></div>
    <div class="tr-box"><span style="font-size:12px;opacity:.85">Cash (No Margin)</span><strong>${float(acct.get('cash') or 0):,.2f}</strong></div>
    <div class="tr-box"><span style="font-size:12px;opacity:.85">Day P&amp;L</span><strong style="color:{day_pl_col}">${day_pl:+,.2f} ({float(acct.get('day_pl_pct') or 0):+.2f}%)</strong></div>
    <div class="tr-box"><span style="font-size:12px;opacity:.85">Open Positions</span><strong>{len(positions)} / {rules['max_positions']}</strong></div>
    <div class="tr-box"><span style="font-size:12px;opacity:.85">Orders Today</span><strong>{orders_today} / {rules['max_daily_orders']}</strong></div>
  </div>
</div>

<div class="card">
  <h2>Open Positions</h2>
  <div style="overflow-x:auto">
    <table class="tr-table">
      <thead><tr><th>Ticker</th><th>Shares</th><th>Avg Entry</th><th>Last</th><th>Market Value</th><th>Unrealized P&amp;L</th><th>Action</th></tr></thead>
      <tbody>{pos_rows}</tbody>
    </table>
  </div>
</div>

<div class="card">
  <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px">
    <h2 style="margin:0">Watchlist &amp; Live Deterministic Signals</h2>
    <form onsubmit="addTicker(event)" style="display:flex;gap:6px;flex-wrap:wrap;align-items:center">
      <input name="symbol" placeholder="Ticker (e.g. VTI)" required style="width:130px;padding:7px">
      <input name="label" placeholder="Note (optional)" style="width:170px;padding:7px">
      <button type="submit" style="padding:7px 12px;background:#0c7c59">+ Add Ticker</button>
    </form>
  </div>
  <div style="overflow-x:auto">
    <table class="tr-table">
      <thead><tr><th>Ticker</th><th>Price / 1D</th><th>SMA 20 / 50</th><th>RSI 14</th><th>Signal &amp; Rule</th><th>Quick Trade</th></tr></thead>
      <tbody>{wl_rows}</tbody>
    </table>
  </div>
</div>

<div class="card">
  <h2>Strategy, Brokerage &amp; Hard Risk Guardrails</h2>
  <p class="muted">Long-only, cash-backed shares only — no margin, no shorting, no options. Every automated and manual buy is verified against these hard limits before submission.</p>
  <form onsubmit="saveTradingSettings(event)">
    <div class="tr-grid">
      <label>Execution Mode
        <select name="mode">
          <option value="sim"{_sel(mode == 'sim')}>Built-In $25k Simulator (Zero API Key)</option>
          <option value="paper"{_sel(mode == 'paper')}>Alpaca Paper Trading (Free Practice)</option>
          <option value="live"{_sel(mode == 'live')}>Alpaca LIVE Money (Real Brokerage)</option>
        </select>
      </label>
      <label>Deterministic Strategy
        <select name="strategy">
          <option value="momentum_sma"{_sel(rules['strategy'] == 'momentum_sma')}>Trend Momentum (SMA 20/50 + RSI)</option>
          <option value="mean_reversion_rsi"{_sel(rules['strategy'] == 'mean_reversion_rsi')}>Oversold Bounce (RSI &lt;= 36 in Uptrend)</option>
          <option value="dividend_dca"{_sel(rules['strategy'] == 'dividend_dca')}>Holding Cash-Sweep DCA (Steady Index/Dividend)</option>
        </select>
      </label>
      <label>Max Order Size ($ USD)
        <input name="max_order_usd" value="{rules['max_order_usd']:.0f}">
      </label>
      <label>Protected Cash Reserve Floor ($ USD)
        <input name="min_cash_reserve_usd" value="{rules['min_cash_reserve_usd']:.0f}">
      </label>
      <label>Max Open Positions
        <input name="max_positions" value="{rules['max_positions']}">
      </label>
      <label>Max Daily Orders
        <input name="max_daily_orders" value="{rules['max_daily_orders']}">
      </label>
      <label>Daily Loss Circuit Breaker (%)
        <input name="daily_loss_limit_pct" value="{rules['daily_loss_limit_pct']:.1f}">
      </label>
      <label>Auto Stop-Loss (%)
        <input name="stop_loss_pct" value="{rules['stop_loss_pct']:.1f}">
      </label>
      <label>Auto Take-Profit (%)
        <input name="take_profit_pct" value="{rules['take_profit_pct']:.1f}">
      </label>
      <label>Alpaca API Key ID
        <input name="alpaca_api_key" type="password" autocomplete="off" placeholder="{html.escape(alpaca_hint)}">
      </label>
      <label>Alpaca API Secret Key
        <input name="alpaca_api_secret" type="password" autocomplete="off" placeholder="{html.escape(alpaca_hint)}">
      </label>
    </div>
    <div style="margin-top:12px;display:flex;gap:10px;align-items:center;flex-wrap:wrap">
      <button type="submit" style="background:#0c7c59">Save Trading Settings</button>
      <span id="tr-save-msg" class="muted"></span>
    </div>
  </form>
</div>

<div class="card">
  <h2>Order Audit Ledger</h2>
  <div style="overflow-x:auto">
    <table class="tr-table">
      <thead><tr><th>Time</th><th>Side</th><th>Ticker</th><th>Amount / Price</th><th>Mode / Status</th><th>Rule / Reason</th></tr></thead>
      <tbody>{ord_rows}</tbody>
    </table>
  </div>
</div>

<div class="card">
  <h2>Recent Automated Runs</h2>
  <div style="overflow-x:auto">
    <table class="tr-table">
      <thead><tr><th>Time</th><th>Job</th><th>Counts</th><th>Outcome</th></tr></thead>
      <tbody>{run_rows}</tbody>
    </table>
  </div>
</div>

<script>
async function toggleTrading(enable) {{
  const st = document.getElementById('tr-status');
  const badge = document.getElementById('tr-badge');
  st.textContent = enable ? 'Enabling guarded Stock Trading Autopilot…' : 'Activating KILL SWITCH — pausing Stock Trader…';
  try {{
    const r = await fetch('/api/trading/autopilot', {{
      method: 'POST', headers: {{'Content-Type': 'application/json'}}, body: JSON.stringify({{enabled: !!enable}})
    }});
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || 'Could not toggle trading autopilot.');
    badge.textContent = d.enabled ? 'TRADING AUTOPILOT ON' : 'TRADING PAUSED';
    badge.style.background = d.enabled ? '#0c7c59' : '#c9031e';
    st.textContent = d.message || 'Updated.';
  }} catch (e) {{ st.textContent = 'Error: ' + e.message; }}
}}
async function runTrAction(url, label) {{
  const st = document.getElementById('tr-status');
  st.textContent = label;
  try {{
    const r = await fetch(url, {{method: 'POST'}});
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || 'Action failed.');
    st.textContent = d.message || 'Done — refreshing…';
    setTimeout(() => location.reload(), 800);
  }} catch (e) {{ st.textContent = 'Error: ' + e.message; }}
}}
async function placeOrder(symbol, side) {{
  const st = document.getElementById('tr-status');
  st.textContent = 'Submitting guarded ' + side.toUpperCase() + ' order for ' + symbol + '…';
  try {{
    const r = await fetch('/api/trading/order', {{
      method: 'POST', headers: {{'Content-Type': 'application/json'}}, body: JSON.stringify({{symbol, side}})
    }});
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || 'Order blocked.');
    st.textContent = d.message || 'Order submitted — refreshing…';
    setTimeout(() => location.reload(), 700);
  }} catch (e) {{ st.textContent = 'Blocked / Error: ' + e.message; }}
}}
async function addTicker(ev) {{
  ev.preventDefault();
  const payload = Object.fromEntries(new FormData(ev.target).entries());
  const r = await fetch('/api/trading/watchlist', {{
    method: 'POST', headers: {{'Content-Type': 'application/json'}}, body: JSON.stringify(payload)
  }});
  if (r.ok) location.reload();
}}
async function removeTicker(symbol) {{
  const r = await fetch('/api/trading/watchlist/' + encodeURIComponent(symbol) + '/delete', {{method: 'POST'}});
  if (r.ok) location.reload();
}}
async function saveTradingSettings(ev) {{
  ev.preventDefault();
  const msg = document.getElementById('tr-save-msg');
  msg.textContent = 'Saving trading rules & guardrails…';
  const payload = Object.fromEntries(new FormData(ev.target).entries());
  try {{
    const r = await fetch('/api/trading/settings', {{
      method: 'POST', headers: {{'Content-Type': 'application/json'}}, body: JSON.stringify(payload)
    }});
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || 'Save failed.');
    msg.textContent = d.message || 'Saved!';
    setTimeout(() => location.reload(), 650);
  }} catch (e) {{ msg.textContent = 'Error: ' + e.message; }}
}}
async function resetSim() {{
  const r = await fetch('/api/trading/sim/reset', {{method: 'POST'}});
  if (r.ok) location.reload();
}}
</script>
"""
        + shell_close()
        + "</body></html>"
    )


@bp.route("/trading")
def trading_page():
    return Response(_render_trading_page(), mimetype="text/html")


@bp.route("/api/trading/summary")
def trading_summary_api():
    _sync_trading_env()
    conn = trading_store.connect()
    try:
        snap = engine.companion_snapshot(conn)
        rules = engine.active_rules()
    finally:
        conn.close()
    return jsonify({"ok": True, "summary": snap, "rules": rules})


@bp.route("/api/trading/autopilot", methods=["POST"])
def trading_toggle_autopilot():
    _sync_trading_env()
    data = request.get_json(silent=True) or {}
    want_on = bool(data.get("enabled"))
    _save_desk_settings({"TRADING_AUTOPILOT_ENABLED": "1" if want_on else "0"})
    if want_on:
        _ensure_linux_timer_enabled()
    mode = broker.active_mode().upper()
    msg = (
        f"Guarded Stock Trading Autopilot ENABLED ({mode} mode — checks every 15 minutes during US market hours)."
        if want_on else
        "KILL SWITCH activated — Stock Trading Autopilot is PAUSED."
    )
    return jsonify({"ok": True, "enabled": want_on, "mode": mode, "message": msg})


@bp.route("/api/trading/scan", methods=["POST"])
def trading_scan_api():
    _sync_trading_env()
    conn = trading_store.connect()
    try:
        res = engine.scan_watchlist(conn)
    finally:
        conn.close()
    return jsonify({
        "ok": True,
        **res,
        "message": f"Scanned {res['scanned']} symbol(s): {res['buys']} BUY signal(s), {res['sells']} SELL signal(s).",
    })


@bp.route("/api/trading/tick", methods=["POST"])
def trading_tick_api():
    _sync_trading_env()
    conn = trading_store.connect()
    try:
        res = engine.run_tick(conn, force=True)
    finally:
        conn.close()
    msg = (
        f"Cycle complete ({res.get('mode', 'sim').upper()}): {res.get('orders', 0)} order(s) placed, {res.get('blocked', 0)} guarded."
        if res.get("market_open", True) else
        "US equity market is currently closed — live quotes & signals refreshed, zero orders placed."
    )
    return jsonify({"ok": True, **res, "message": msg})


@bp.route("/api/trading/order", methods=["POST"])
def trading_manual_order_api():
    _sync_trading_env()
    data = request.get_json(silent=True) or {}
    sym = str(data.get("symbol") or "").strip()
    side = str(data.get("side") or "").strip().lower()
    notional = None
    if data.get("notional_usd") not in (None, ""):
        try:
            notional = float(str(data.get("notional_usd")))
        except ValueError:
            return jsonify({"ok": False, "error": "Invalid order dollar amount"}), 400
    conn = trading_store.connect()
    try:
        res = engine.execute_manual_order(conn, sym, side, notional_usd=notional)
    finally:
        conn.close()
    return jsonify(res), (200 if res.get("ok") else 400)


@bp.route("/api/trading/watchlist", methods=["GET", "POST"])
def trading_watchlist_api():
    _sync_trading_env()
    conn = trading_store.connect()
    try:
        if request.method == "POST":
            data = request.get_json(silent=True) or {}
            sym = trading_store.upsert_watchlist_symbol(conn, str(data.get("symbol") or ""), str(data.get("label") or ""))
            return jsonify({"ok": True, "symbol": sym})
        return jsonify({"ok": True, "watchlist": trading_store.list_watchlist(conn)})
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    finally:
        conn.close()


@bp.route("/api/trading/watchlist/<symbol>/delete", methods=["POST"])
def trading_watchlist_delete_api(symbol: str):
    conn = trading_store.connect()
    try:
        trading_store.remove_watchlist_symbol(conn, symbol)
    finally:
        conn.close()
    return jsonify({"ok": True})


@bp.route("/api/trading/settings", methods=["POST"])
def trading_save_settings_api():
    data = request.get_json(silent=True) or {}
    mode = str(data.get("mode") or "sim").strip().lower()
    if mode not in ("sim", "paper", "live"):
        mode = "sim"
    strategy = str(data.get("strategy") or "momentum_sma").strip().lower()
    if strategy not in ("momentum_sma", "mean_reversion_rsi", "dividend_dca"):
        strategy = "momentum_sma"

    updates = {
        "TRADING_MODE": mode,
        "TRADING_STRATEGY": strategy,
        "TRADING_MAX_ORDER_USD": _safe_float(data.get("max_order_usd"), 250.0, 10.0, 50000.0),
        "TRADING_MIN_CASH_RESERVE_USD": _safe_float(data.get("min_cash_reserve_usd"), 500.0, 0.0, 1_000_000.0),
        "TRADING_MAX_POSITIONS": _safe_int(data.get("max_positions"), 6, 1, 30),
        "TRADING_MAX_DAILY_ORDERS": _safe_int(data.get("max_daily_orders"), 4, 1, 25),
        "TRADING_DAILY_LOSS_LIMIT_PCT": _safe_float(data.get("daily_loss_limit_pct"), 2.0, 0.25, 25.0),
        "TRADING_STOP_LOSS_PCT": _safe_float(data.get("stop_loss_pct"), 5.0, 0.5, 40.0),
        "TRADING_TAKE_PROFIT_PCT": _safe_float(data.get("take_profit_pct"), 12.0, 1.0, 200.0),
    }

    for env_key, field in (("ALPACA_API_KEY", "alpaca_api_key"), ("ALPACA_API_SECRET", "alpaca_api_secret")):
        val = str(data.get(field) or "").strip()
        if val:
            for ch in ("\r", "\n", "'", '"', "\\", "%"):
                val = val.replace(ch, "")
            updates[env_key] = val

    try:
        _save_desk_settings(updates)
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True, "message": f"Saved trading rules ({mode.upper()} mode, {strategy})."})


@bp.route("/api/trading/sim/reset", methods=["POST"])
def trading_sim_reset_api():
    conn = trading_store.connect()
    try:
        trading_store.sim_reset(conn, 25000.0)
    finally:
        conn.close()
    return jsonify({"ok": True, "message": "Simulator reset to $25,000 cash."})
