"""24/7 Seller-Financing Acquisitions web workspace & JSON APIs (mounted at /acquisitions)."""

from __future__ import annotations

import html
import os
import re
import subprocess
import threading
from typing import Any

from flask import Blueprint, Response, jsonify, request

from acquisitions import autopilot as acq_autopilot
from acquisitions import notifier as acq_notifier
from acquisitions import pursuer as acq_pursuer
from acquisitions import scanner as acq_scanner
from acquisitions import store as acq_store
from config import SMTP
from webui.theme import EL_GRANDE_CSS, shell_close, shell_open

bp = Blueprint("acquisitions", __name__)

_bg_lock = threading.Lock()
_bg_state: dict[str, Any] = {"running": False, "task": "", "last_message": ""}


def _load_saved_settings() -> dict[str, str]:
    try:
        import office_settings
        return office_settings.existing()
    except Exception:
        return {}


def _save_desk_settings(updates: dict[str, str]) -> None:
    try:
        import office_settings
        office_settings.save(updates)
    except ImportError:
        pass
    for k, v in updates.items():
        os.environ[k] = v


def _cfg(key: str, default: str = "") -> str:
    saved = _load_saved_settings()
    if key in saved and str(saved.get(key) or "").strip() != "":
        return str(saved[key]).strip()
    return str(os.environ.get(key, default) or default).strip()


def _sanitize_env_line(raw: str, *, sep: str = "; ") -> str:
    """Convert multi-line input into a safe single-line desk.env value."""
    items = [p.strip() for p in re.split(r"[\r\n;]+", str(raw or "")) if p.strip()]
    cleaned = sep.join(items)
    for bad in ("\r", "\n", "'", '"', "\\", "%"):
        cleaned = cleaned.replace(bad, "")
    return cleaned[:780]


def _ensure_linux_timer_enabled() -> None:
    try:
        subprocess.run(
            ["systemctl", "--user", "enable", "--now", "el-grande-outreach-send.timer"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def _stage_badge(stage: str) -> tuple[str, str]:
    table = {
        "interested": ("YES — READY FOR PAPERWORK", "#0c7c59"),
        "under_contract": ("UNDER CONTRACT", "#1565c0"),
        "info_requested": ("INFO / NDA REQUESTED", "#b45309"),
        "pursuing": ("PURSUING", "#007a76"),
        "queued": ("QUEUED", "#1f2937"),
        "declined": ("DECLINED (NO)", "#c9031e"),
        "opt_out": ("OPTED OUT", "#6b7280"),
    }
    return table.get(stage, (stage.upper(), "#1f2937"))


def _render_acquisitions_page(stage_filter: str = "", zero_down_filter: bool = False) -> str:
    conn = acq_store.connect()
    try:
        stats = acq_store.summary_stats(conn)
        deals = acq_store.list_deals(conn, stage=stage_filter or None, zero_down_only=zero_down_filter, limit=250)
        runs = acq_store.recent_runs(conn, limit=12)
    finally:
        conn.close()

    enabled = _cfg("ACQ_AUTOPILOT_ENABLED", "0") == "1"
    regions = _cfg("ACQ_REGIONS", "Michigan, Midwest")
    asset_focus = _cfg("ACQ_ASSET_FOCUS", "both")
    zero_down_only = _cfg("ACQ_ZERO_DOWN_ONLY", "0") == "1"
    max_price = _cfg("ACQ_MAX_PRICE", "")
    daily_cap = _cfg("ACQ_DAILY_SEND_CAP", "15")
    scan_hours = _cfg("ACQ_SCAN_INTERVAL_HOURS", "6")
    brokerage_urls = _cfg("ACQ_BROKERAGE_URLS", "").replace("; ", "\n")
    custom_queries = _cfg("ACQ_CUSTOM_QUERIES", "").replace("; ", "\n")
    alert_email = _cfg("ACQ_ALERT_EMAIL", "") or _cfg("ABD_OWNER_REPORT_TO", "") or _cfg("SMTP_EMAIL", "") or SMTP.get("email", "")
    push_url = _cfg("ACQ_PUSH_URL", "")
    offer_template = acq_pursuer.load_template()
    smtp_ready = bool((_cfg("SMTP_EMAIL", "") or SMTP.get("email", "")) and (_cfg("SMTP_APP_PASSWORD", "") or SMTP.get("password", "")))

    badge_bg = "#0c7c59" if enabled else "#c9031e"
    badge_txt = "24/7 AUTOPILOT RUNNING" if enabled else "PAUSED"
    smtp_note = (
        "Connected email & IMAP inbox active — El Grande will automatically discover listings, email brokers, watch for YES/NO replies, and alert you immediately."
        if smtp_ready
        else "Save your Gmail/SMTP email & App Password in Settings first so El Grande can send seller-financing inquiries and watch your inbox for YES/NO replies."
    )

    tabs = [
        ("", False, f"All ({stats['total']})"),
        ("", True, f"★ Zero-Down Priority ({stats.get('zero_down', 0)})"),
        ("interested", False, f"Ready for Paperwork ({stats['interested']})"),
        ("info_requested", False, f"Info / NDA ({stats['info_requested']})"),
        ("under_contract", False, f"Under Contract ({stats['under_contract']})"),
        ("pursuing", False, f"Pursuing ({stats['pursuing']})"),
        ("queued", False, f"Queued ({stats['queued']})"),
        ("declined", False, f"Declined / No ({stats['declined']})"),
    ]
    filter_parts = []
    for key, is_zd_tab, label in tabs:
        is_active = (zero_down_filter and is_zd_tab) or (not zero_down_filter and not is_zd_tab and stage_filter == key)
        href = "/acquisitions?filter=zero_down" if is_zd_tab else ("/acquisitions?stage=" + key if key else "/acquisitions")
        extra = "background:#000;border:2px solid #fff;" if is_active else ("background:#000;border:1px solid #00c4bf;" if is_zd_tab else "")
        filter_parts.append(f'<a class="btn secondary" style="padding:8px 12px;font-size:13px;{extra}" href="{href}">{html.escape(label)}</a>')
    filter_html = "".join(filter_parts)

    rows_html = ""
    for d in deals:
        stage = str(d.get("stage") or "queued")
        b_label, b_color = _stage_badge(stage)
        did = int(d["id"])
        title = html.escape(str(d.get("title") or "Untitled listing"))
        url = str(d.get("listing_url") or "").strip()
        platform = html.escape(str(d.get("platform") or "brokerage"))
        asset_lbl = "Real Estate" if d.get("asset_type") == "real_estate" else "Business"
        price = html.escape(str(d.get("asking_price") or "—"))
        cf = html.escape(str(d.get("cash_flow") or ""))
        loc = html.escape(str(d.get("location") or ""))
        score = int(d.get("financing_score") or 0)
        signals = html.escape(str(d.get("financing_signals") or ""))
        b_email = str(d.get("broker_email") or "").strip()
        b_phone = str(d.get("broker_phone") or "").strip()
        step_sent = int(d.get("step_sent") or 0)
        reply_snip = html.escape(str(d.get("reply_snippet") or "")[:240])
        alerted = bool(d.get("alerted_at"))

        title_link = (
            f'<a href="{html.escape(url)}" target="_blank" rel="noopener" style="color:#fff;font-weight:800;text-decoration:underline">{title}</a>'
            if url.startswith(("http://", "https://"))
            else f"<strong>{title}</strong>"
        )
        contact_bits = []
        if b_email:
            contact_bits.append(f'<a href="mailto:{html.escape(b_email)}" style="color:#fff">{html.escape(b_email)}</a>')
        if b_phone:
            contact_bits.append(f'<a href="tel:{html.escape(b_phone)}" style="color:#fff;font-weight:700">{html.escape(b_phone)}</a>')
        contact_cell = "<br>".join(contact_bits) or '<span class="muted">No direct email yet</span>'

        reply_cell = (
            f'<div style="font-size:12px;background:rgba(0,0,0,.35);padding:6px 8px;border-radius:6px;margin-top:4px">{reply_snip}</div>'
            + ('<div style="font-size:11px;color:#d1fae5;margin-top:3px">✓ Owner alerted</div>' if alerted else "")
            if reply_snip
            else (f'<span class="muted">Step {step_sent}/3 sent</span>' if step_sent else '<span class="muted">Waiting to send</span>')
        )

        row_highlight = "background:rgba(12,124,89,.32);" if stage == "interested" else (
            "background:rgba(21,101,192,.28);" if stage == "under_contract" else ""
        )
        zd_badge = '<span style="display:inline-block;margin-left:6px;padding:3px 8px;border-radius:6px;font-size:11px;font-weight:900;background:#000000;color:#00c4bf;border:1px solid #00c4bf">★ ZERO-DOWN PRIORITY</span>' if d.get("zero_down") else ""
        cf_html = f'<div style="font-size:12px">CF/NOI: {cf}</div>' if cf else ""
        sig_html = f'<div style="font-size:11px;opacity:.9">{signals}</div>' if signals else ""
        loc_html = f" · {loc}" if loc else ""
        rows_html += (
            f'<tr style="{row_highlight}">'
            f'<td><span style="display:inline-block;padding:3px 8px;border-radius:6px;font-size:11px;font-weight:800;background:{b_color};color:#fff;border:1px solid rgba(255,255,255,.5)">{html.escape(b_label)}</span>{zd_badge}'
            f'<div style="margin-top:6px">{title_link}</div>'
            f'<div style="font-size:12px;opacity:.9">{asset_lbl} · {platform}{loc_html}</div></td>'
            f'<td><strong>{price}</strong>{cf_html}'
            f'<div style="font-size:12px;margin-top:4px">Score: <strong>{score}/100</strong></div>'
            f'{sig_html}</td>'
            f'<td>{contact_cell}</td>'
            f'<td>{reply_cell}</td>'
            f'<td><div style="display:flex;flex-wrap:wrap;gap:5px">'
            f"<button type='button' onclick=\"setStage({did},'under_contract')\" style='padding:5px 8px;font-size:11px;background:#1565c0'>Contract</button>"
            f"<button type='button' onclick=\"setStage({did},'interested')\" style='padding:5px 8px;font-size:11px;background:#0c7c59'>YES</button>"
            f"<button type='button' onclick=\"setStage({did},'declined')\" style='padding:5px 8px;font-size:11px;background:#c9031e'>NO</button>"
            f"<button type='button' onclick=\"setStage({did},'queued')\" style='padding:5px 8px;font-size:11px;background:#007a76'>Queue</button>"
            f'</div></td>'
            f"</tr>"
        )

    if not rows_html:
        rows_html = '<tr><td colspan="5" class="muted">No seller-financing opportunities in this view yet. Click <strong>Scan Brokerages &amp; Real Estate Now</strong> or paste listing URLs below.</td></tr>'

    run_rows = ""
    for r in runs:
        run_rows += (
            f"<tr><td>{html.escape(str(r.get('started_at') or ''))}</td>"
            f"<td><strong>{html.escape(str(r.get('kind') or '').upper())}</strong></td>"
            f"<td>{int(r.get('new_count') or 0)} new / {int(r.get('sent_count') or 0)} sent / {int(r.get('replies_count') or 0)} replies / {int(r.get('alerts_count') or 0)} alerts</td>"
            f"<td>{html.escape(str(r.get('outcome') or ''))}{(' — ' + html.escape(str(r.get('detail') or '')[:120])) if r.get('detail') else ''}</td></tr>"
        )
    if not run_rows:
        run_rows = '<tr><td colspan="4" class="muted">No acquisition runs logged yet.</td></tr>'

    opt_both = " selected" if asset_focus == "both" else ""
    opt_biz = " selected" if asset_focus == "business" else ""
    opt_re = " selected" if asset_focus == "real_estate" else ""
    opt_zd_prio = " selected" if not zero_down_only else ""
    opt_zd_only = " selected" if zero_down_only else ""

    body = (
        f"<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        f"<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>24/7 Seller-Financing Acquisitions — El Grande</title>"
        f"<style>{EL_GRANDE_CSS}"
        f".acq-grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:14px}}"
        f".acq-field{{display:flex;flex-direction:column;gap:5px}}"
        f".acq-field label{{font-size:12px;font-weight:800;letter-spacing:.04em;text-transform:uppercase}}"
        f".acq-field input,.acq-field select,.acq-field textarea{{width:100%}}"
        f".acq-actions{{display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin-top:12px}}"
        f".acq-table{{width:100%;border-collapse:collapse}}"
        f".acq-table th,.acq-table td{{padding:10px;border-bottom:1px solid rgba(255,255,255,.32);text-align:left;vertical-align:top;font-size:13px}}"
        f"</style></head><body>"
        + shell_open(
            "acquisitions",
            "24/7 Seller-Financing Acquisitions",
            "Continuously scans business brokerages &amp; real estate platforms, pursues seller-financing deals automatically, monitors broker YES/NO replies, and notifies you the moment a deal is ready for paperwork.",
        )
        + f"""
<section>
  <div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:12px">
    <div>
      <h2 style="margin:0 0 6px">24/7 Acquisition Autopilot</h2>
      <span id="acq-badge" style="display:inline-block;padding:5px 12px;border-radius:8px;font-weight:800;font-size:12px;letter-spacing:.05em;background:{badge_bg};color:#fff;border:1px solid rgba(255,255,255,.7)">{badge_txt}</span>
    </div>
    <div style="display:flex;flex-wrap:wrap;gap:10px">
      <button type="button" id="btn-acq-start" onclick="toggleAutopilot(true)" style="background:#0c7c59;border:2px solid #fff;font-weight:800">Start 24/7 Acquisitions</button>
      <button type="button" id="btn-acq-stop" onclick="toggleAutopilot(false)" style="background:#c9031e;border:2px solid #fff;font-weight:800">Pause Acquisitions</button>
    </div>
  </div>
  <p id="acq-status" class="hint" style="margin-top:10px">{html.escape(smtp_note)}</p>
  <div class="acq-actions">
    <button type="button" onclick="runAction('/api/acquisitions/scan','Scanning business brokerages & real estate platforms for seller-financing deals…')">Scan Brokerages &amp; Real Estate Now</button>
    <button type="button" class="secondary" onclick="runAction('/api/acquisitions/check-replies','Checking inbox for YES/NO broker replies & sending alerts…')">Check Inbox Replies &amp; Alert Me</button>
    <button type="button" class="secondary" onclick="runAction('/api/acquisitions/pursue','Sending queued seller-financing inquiries…')">Send Queued Inquiries Now</button>
  </div>
</section>

<div class="cards">
  <div class="card" style="background:#000000;border:2px solid #00c4bf"><strong>{stats.get('zero_down', 0)}</strong>★ Zero-Down Priority</div>
  <div class="card" style="background:#0c7c59"><strong>{stats['interested']}</strong>Ready for Paperwork (YES)</div>
  <div class="card"><strong>{stats['info_requested']}</strong>Info / NDA Requested</div>
  <div class="card"><strong>{stats['under_contract']}</strong>Under Contract</div>
  <div class="card"><strong>{stats['pursuing']}</strong>Pursuing</div>
  <div class="card"><strong>{stats['queued']}</strong>Queued</div>
  <div class="card"><strong>{stats['declined']}</strong>Declined (NO)</div>
  <div class="card"><strong>{stats['sent_today']}</strong>Sent Today</div>
</div>

<section>
  <h2>Opportunities &amp; Broker Replies</h2>
  <div style="display:flex;flex-wrap:wrap;gap:8px;margin-bottom:14px">{filter_html}</div>
  <div style="overflow-x:auto">
    <table class="acq-table">
      <thead><tr><th>Opportunity</th><th>Price &amp; Seller-Financing Score</th><th>Broker / Seller Contact</th><th>Reply &amp; Status</th><th>Stage</th></tr></thead>
      <tbody>{rows_html}</tbody>
    </table>
  </div>
</section>

<section>
  <h2>Target Criteria, Instant Alerts &amp; Offer Letter</h2>
  <form id="acq-settings-form" onsubmit="saveSettings(event)">
    <div class="acq-grid">
      <div class="acq-field">
        <label for="acq-regions">Target Regions / States (comma-separated)</label>
        <input id="acq-regions" name="regions" value="{html.escape(regions)}" placeholder="Michigan, Midwest, Northern Michigan">
      </div>
      <div class="acq-field">
        <label for="acq-focus">Asset Focus</label>
        <select id="acq-focus" name="asset_focus">
          <option value="both"{opt_both}>Businesses + Commercial / Rental Real Estate</option>
          <option value="business"{opt_biz}>Businesses Only</option>
          <option value="real_estate"{opt_re}>Real Estate Only</option>
        </select>
      </div>
      <div class="acq-field">
        <label for="acq-zd-mode">Financing Priority Filter</label>
        <select id="acq-zd-mode" name="zero_down_only">
          <option value="0"{opt_zd_prio}>Zero-Down Priority First, Then Seller Financing</option>
          <option value="1"{opt_zd_only}>Strict Zero-Down / 100% Seller Financing ONLY</option>
        </select>
      </div>
      <div class="acq-field">
        <label for="acq-max-price">Max Asking Price (USD, blank = any)</label>
        <input id="acq-max-price" name="max_price" value="{html.escape(max_price)}" placeholder="750000">
      </div>
      <div class="acq-field">
        <label for="acq-cap">Daily Outreach Cap</label>
        <input id="acq-cap" name="daily_cap" type="number" min="1" max="100" value="{html.escape(daily_cap)}">
      </div>
      <div class="acq-field">
        <label for="acq-interval">Auto-Scan Every (Hours)</label>
        <input id="acq-interval" name="scan_hours" type="number" min="1" max="72" value="{html.escape(scan_hours)}">
      </div>
      <div class="acq-field">
        <label for="acq-alert-email">Instant YES/NO Alert Email</label>
        <input id="acq-alert-email" name="alert_email" type="email" value="{html.escape(alert_email)}" placeholder="your@email.com">
      </div>
    </div>
    <div class="acq-grid" style="margin-top:12px">
      <div class="acq-field">
        <label for="acq-push-url">Optional Instant Phone Push URL (ntfy.sh / Webhook)</label>
        <input id="acq-push-url" name="push_url" value="{html.escape(push_url)}" placeholder="https://ntfy.sh/tomey-acquisitions-private">
      </div>
      <div class="acq-field">
        <label for="acq-brokerages">Extra Brokerage / Listing Pages to Scan (1 URL per line)</label>
        <textarea id="acq-brokerages" name="brokerage_urls" rows="3" placeholder="https://www.bizbuysell.com/michigan-businesses-for-sale/&#10;https://www.loopnet.com/...">{html.escape(brokerage_urls)}</textarea>
      </div>
    </div>
    <div class="acq-grid" style="margin-top:12px">
      <div class="acq-field">
        <label for="acq-queries">Custom Search Queries (1 per line — optional)</label>
        <textarea id="acq-queries" name="custom_queries" rows="3" placeholder="laundromat for sale seller financing Michigan&#10;self storage owner carry Midwest">{html.escape(custom_queries)}</textarea>
      </div>
      <div class="acq-field">
        <label for="acq-template">Seller-Financing Inquiry Email Template</label>
        <textarea id="acq-template" name="offer_template" rows="7">{html.escape(offer_template)}</textarea>
      </div>
    </div>
    <div class="acq-actions">
      <button type="submit">Save Acquisition Settings &amp; Offer Template</button>
      <span id="acq-save-msg" class="hint"></span>
    </div>
  </form>
</section>

<section>
  <h2>Paste Listing URLs or CSV to Pursue Immediately</h2>
  <p class="hint">Paste BizBuySell, BizQuest, LoopNet, Crexi, or local broker URLs (one per line) or CSV rows with <code>title,asking_price,broker_email,broker_phone,listing_url,location</code>.</p>
  <textarea id="acq-import-text" rows="4" style="width:100%" placeholder="https://www.bizbuysell.com/Business-Opportunity/..."></textarea>
  <div class="acq-actions">
    <button type="button" onclick="importDeals()">Import &amp; Queue Opportunities</button>
    <span id="acq-import-msg" class="hint"></span>
  </div>
</section>

<section>
  <h2>Recent 24/7 Autopilot Activity</h2>
  <div style="overflow-x:auto">
    <table class="acq-table">
      <thead><tr><th>Time</th><th>Pass</th><th>Summary</th><th>Result</th></tr></thead>
      <tbody>{run_rows}</tbody>
    </table>
  </div>
</section>

<script>
async function toggleAutopilot(enable) {{
  const st = document.getElementById('acq-status');
  const badge = document.getElementById('acq-badge');
  st.textContent = enable ? 'Enabling 24/7 Acquisition Autopilot…' : 'Pausing 24/7 Acquisition Autopilot…';
  try {{
    const r = await fetch('/api/acquisitions/autopilot', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify({{enabled: !!enable}})
    }});
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || 'Could not update autopilot.');
    badge.textContent = d.enabled ? '24/7 AUTOPILOT RUNNING' : 'PAUSED';
    badge.style.background = d.enabled ? '#0c7c59' : '#c9031e';
    st.textContent = d.message || (d.enabled ? '24/7 Acquisitions running.' : '24/7 Acquisitions paused.');
  }} catch (e) {{
    st.textContent = 'Error: ' + e.message;
  }}
}}

async function runAction(url, label) {{
  const st = document.getElementById('acq-status');
  st.textContent = label;
  try {{
    const r = await fetch(url, {{method: 'POST'}});
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || 'Action failed.');
    st.textContent = d.message || 'Done — refreshing…';
    setTimeout(() => location.reload(), 900);
  }} catch (e) {{
    st.textContent = 'Error: ' + e.message;
  }}
}}

async function saveSettings(ev) {{
  ev.preventDefault();
  const msg = document.getElementById('acq-save-msg');
  msg.textContent = 'Saving settings…';
  const fd = new FormData(ev.target);
  const payload = Object.fromEntries(fd.entries());
  try {{
    const r = await fetch('/api/acquisitions/settings', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify(payload)
    }});
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || 'Save failed.');
    msg.textContent = d.message || 'Saved!';
  }} catch (e) {{
    msg.textContent = 'Error: ' + e.message;
  }}
}}

async function importDeals() {{
  const box = document.getElementById('acq-import-text');
  const msg = document.getElementById('acq-import-msg');
  if (!box.value.trim()) {{ msg.textContent = 'Paste at least one URL or CSV row first.'; return; }}
  msg.textContent = 'Inspecting listings & queuing opportunities…';
  try {{
    const r = await fetch('/api/acquisitions/import', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify({{text: box.value}})
    }});
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || 'Import failed.');
    msg.textContent = d.message || 'Imported!';
    box.value = '';
    setTimeout(() => location.reload(), 900);
  }} catch (e) {{
    msg.textContent = 'Error: ' + e.message;
  }}
}}

async function setStage(dealId, stage) {{
  try {{
    const r = await fetch('/api/acquisitions/deal/' + dealId + '/stage', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify({{stage}})
    }});
    if (r.ok) location.reload();
  }} catch (e) {{}}
}}
</script>
"""
        + shell_close()
        + "</body></html>"
    )
    return body


@bp.route("/acquisitions")
def acquisitions_page():
    stage = (request.args.get("stage") or "").strip().lower()
    zd_only = (request.args.get("filter") or "").strip().lower() == "zero_down"
    return Response(_render_acquisitions_page(stage_filter=stage, zero_down_filter=zd_only), mimetype="text/html")


@bp.route("/api/acquisitions/summary")
def acquisitions_summary():
    conn = acq_store.connect()
    try:
        stats = acq_store.summary_stats(conn)
    finally:
        conn.close()
    return jsonify({
        "ok": True,
        "enabled": _cfg("ACQ_AUTOPILOT_ENABLED", "0") == "1",
        "stats": stats,
    })


@bp.route("/api/acquisitions/autopilot", methods=["POST"])
def acquisitions_toggle_autopilot():
    data = request.get_json(silent=True) or {}
    enabled = bool(data.get("enabled"))
    if enabled:
        smtp_user = _cfg("SMTP_EMAIL", "") or SMTP.get("email", "")
        smtp_pw = _cfg("SMTP_APP_PASSWORD", "") or SMTP.get("password", "")
        if not smtp_user or not smtp_pw:
            return jsonify({
                "ok": False,
                "error": "Save your Gmail/SMTP email & App Password in Settings first so El Grande can email brokers and watch for YES/NO replies.",
            }), 400
    try:
        _save_desk_settings({"ACQ_AUTOPILOT_ENABLED": "1" if enabled else "0"})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

    if enabled:
        _ensure_linux_timer_enabled()
        # Trigger an immediate non-blocking background pass so the user sees action right away
        def _kick():
            with _bg_lock:
                _bg_state["running"] = True
                _bg_state["task"] = "autopilot"
            try:
                acq_autopilot.run_tick()
            finally:
                with _bg_lock:
                    _bg_state["running"] = False

        threading.Thread(target=_kick, daemon=True, name="acq-kick").start()
        return jsonify({
            "ok": True,
            "enabled": True,
            "message": "24/7 Acquisition Autopilot is ACTIVE — scanning brokerages, pursuing seller-financing deals, and watching your inbox every 15 minutes.",
        })
    return jsonify({
        "ok": True,
        "enabled": False,
        "message": "24/7 Acquisition Autopilot paused. Existing deals and replies remain saved.",
    })


@bp.route("/api/acquisitions/settings", methods=["POST"])
def acquisitions_save_settings():
    data = request.get_json(silent=True) or {}
    regions = _sanitize_env_line(data.get("regions", "Michigan, Midwest"), sep=", ")
    asset_focus = str(data.get("asset_focus", "both") or "both").strip().lower()
    if asset_focus not in ("both", "business", "real_estate"):
        asset_focus = "both"
    max_price = re.sub(r"[^\d]", "", str(data.get("max_price", "") or ""))
    daily_cap = str(max(1, min(100, int(str(data.get("daily_cap", "15") or "15")))))
    scan_hours = str(max(1, min(72, int(str(data.get("scan_hours", "6") or "6")))))
    brokerage_urls = _sanitize_env_line(data.get("brokerage_urls", ""), sep="; ")
    custom_queries = _sanitize_env_line(data.get("custom_queries", ""), sep="; ")
    alert_email = str(data.get("alert_email", "") or "").strip()
    push_url = str(data.get("push_url", "") or "").strip()
    if push_url and not push_url.startswith(("http://", "https://")):
        return jsonify({"ok": False, "error": "Push URL must start with https:// or http://"}), 400
    for ch in ("\r", "\n", "'", '"', "\\", "%"):
        alert_email = alert_email.replace(ch, "")
        push_url = push_url.replace(ch, "")

    updates = {
        "ACQ_REGIONS": regions or "Michigan, Midwest",
        "ACQ_ASSET_FOCUS": asset_focus,
        "ACQ_ZERO_DOWN_ONLY": "1" if str(data.get("zero_down_only", "0")).strip() in ("1", "true", "True") else "0",
        "ACQ_MAX_PRICE": max_price,
        "ACQ_DAILY_SEND_CAP": daily_cap,
        "ACQ_SCAN_INTERVAL_HOURS": scan_hours,
        "ACQ_BROKERAGE_URLS": brokerage_urls,
        "ACQ_CUSTOM_QUERIES": custom_queries,
        "ACQ_ALERT_EMAIL": alert_email,
        "ACQ_PUSH_URL": push_url,
    }
    try:
        _save_desk_settings(updates)
        if "offer_template" in data:
            acq_pursuer.save_template(str(data.get("offer_template") or ""))
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True, "message": "Acquisition criteria, instant alert settings & offer template saved!"})


@bp.route("/api/acquisitions/scan", methods=["POST"])
def acquisitions_scan_now():
    conn = acq_store.connect()
    try:
        res = acq_scanner.run_brokerage_scan(conn)
    finally:
        conn.close()
    return jsonify({
        "ok": True,
        **res,
        "message": f"Scan complete: {res.get('found', 0)} checked, {res.get('new', 0)} new seller-financing opportunities added.",
    })


@bp.route("/api/acquisitions/check-replies", methods=["POST"])
def acquisitions_check_replies():
    conn = acq_store.connect()
    try:
        res = acq_notifier.check_replies_and_alert(conn)
    finally:
        conn.close()
    return jsonify({
        "ok": True,
        **res,
        "message": f"Checked {res.get('checked', 0)} inbox message(s): {res.get('matched', 0)} broker reply matched, {res.get('alerts', 0)} owner alert(s) sent.",
    })


@bp.route("/api/acquisitions/pursue", methods=["POST"])
def acquisitions_pursue_now():
    conn = acq_store.connect()
    try:
        res = acq_pursuer.pursue_due_deals(conn)
    finally:
        conn.close()
    err_note = f" ({len(res['errors'])} error(s))" if res.get("errors") else ""
    return jsonify({
        "ok": True,
        **res,
        "message": f"Sent {res.get('sent', 0)} seller-financing inquiry email(s){err_note}.",
    })


@bp.route("/api/acquisitions/import", methods=["POST"])
def acquisitions_import():
    data = request.get_json(silent=True) or {}
    raw = str(data.get("text") or "").strip()
    if not raw:
        return jsonify({"ok": False, "error": "Paste at least one listing URL or CSV row."}), 400
    conn = acq_store.connect()
    try:
        res = acq_scanner.import_deals_text(conn, raw)
    finally:
        conn.close()
    return jsonify({
        "ok": True,
        **res,
        "message": f"Imported {res.get('imported', 0)} listing(s) ({res.get('new', 0)} new).",
    })


@bp.route("/api/acquisitions/deal/<int:deal_id>/stage", methods=["POST"])
def acquisitions_set_stage(deal_id: int):
    data = request.get_json(silent=True) or {}
    stage = str(data.get("stage") or "").strip().lower()
    if stage not in ("queued", "pursuing", "interested", "info_requested", "under_contract", "declined", "opt_out"):
        return jsonify({"ok": False, "error": "Invalid stage"}), 400
    conn = acq_store.connect()
    try:
        acq_store.update_deal_stage(conn, deal_id, stage)
    finally:
        conn.close()
    return jsonify({"ok": True, "deal_id": deal_id, "stage": stage})
