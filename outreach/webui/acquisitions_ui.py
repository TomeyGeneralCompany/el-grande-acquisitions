"""24/7 Zero-Down Seller-Financing Acquisitions, Underwriting, LOI PDFs & Holding-Company UI (/acquisitions)."""

from __future__ import annotations

from datetime import datetime
import html
import os
import re
import subprocess
import threading
from typing import Any

from flask import Blueprint, Response, jsonify, request

from acquisitions import autopilot as acq_autopilot
from acquisitions import browser_scraper as acq_browser
from acquisitions import documents as acq_docs
from acquisitions import multichannel as acq_multi
from acquisitions import notifier as acq_notifier
from acquisitions import pursuer as acq_pursuer
from acquisitions import scanner as acq_scanner
from acquisitions import store as acq_store
from acquisitions import underwriter as acq_uw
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


def _verdict_badge(verdict: str, dscr: float) -> str:
    if verdict == "CASH_FLOW_POSITIVE":
        return f'<span style="display:inline-block;padding:2px 7px;border-radius:5px;font-size:11px;font-weight:800;background:#0c7c59;color:#fff">CASH-FLOW+ ({dscr:.2f}x DSCR)</span>'
    if verdict == "MARGINAL":
        return f'<span style="display:inline-block;padding:2px 7px;border-radius:5px;font-size:11px;font-weight:800;background:#b45309;color:#fff">MARGINAL ({dscr:.2f}x DSCR)</span>'
    if verdict == "OVERPRICED":
        return f'<span style="display:inline-block;padding:2px 7px;border-radius:5px;font-size:11px;font-weight:800;background:#c9031e;color:#fff">OVERPRICED ({dscr:.2f}x DSCR)</span>'
    return '<span style="display:inline-block;padding:2px 7px;border-radius:5px;font-size:11px;background:rgba(0,0,0,.35);color:#fff">Needs Financials</span>'


def _render_acquisitions_page(stage_filter: str = "", filter_mode: str = "") -> str:
    conn = acq_store.connect()
    try:
        stats = acq_store.summary_stats(conn)
        subs = acq_store.list_subsidiaries(conn)
        sub_sum = acq_store.subsidiary_summary(conn)
        deals = acq_store.list_deals(
            conn,
            stage=stage_filter or None,
            zero_down_only=(filter_mode == "zero_down"),
            cash_flow_positive_only=(filter_mode == "cashflow"),
            limit=250,
        )
        runs = acq_store.recent_runs(conn, limit=12)
    finally:
        conn.close()

    enabled = _cfg("ACQ_AUTOPILOT_ENABLED", "0") == "1"
    regions = _cfg("ACQ_REGIONS", "Michigan, Midwest")
    asset_focus = _cfg("ACQ_ASSET_FOCUS", "both")
    zero_down_only = _cfg("ACQ_ZERO_DOWN_ONLY", "0") == "1"
    skip_overpriced = _cfg("ACQ_SKIP_OVERPRICED", "0") == "1"
    note_rate = _cfg("ACQ_NOTE_RATE_PCT", "7.0")
    note_years = _cfg("ACQ_NOTE_YEARS", "10")
    browser_enabled = _cfg("ACQ_BROWSER_SCRAPE_ENABLED", "0") == "1"
    sms_enabled = _cfg("ACQ_SMS_ENABLED", "0") == "1"
    form_enabled = _cfg("ACQ_FORM_SUBMIT_ENABLED", "0") == "1"
    auto_screen = _cfg("ACQ_AUTO_SCREEN_REPLY", "0") == "1"
    digest_enabled = _cfg("ACQ_DIGEST_ENABLED", "1") != "0"
    digest_hour = _cfg("ACQ_DIGEST_HOUR", "8")
    max_price = _cfg("ACQ_MAX_PRICE", "")
    daily_cap = _cfg("ACQ_DAILY_SEND_CAP", "15")
    scan_hours = _cfg("ACQ_SCAN_INTERVAL_HOURS", "6")
    brokerage_urls = _cfg("ACQ_BROKERAGE_URLS", "").replace("; ", "\n")
    custom_queries = _cfg("ACQ_CUSTOM_QUERIES", "").replace("; ", "\n")
    alert_email = _cfg("ACQ_ALERT_EMAIL", "") or _cfg("ABD_OWNER_REPORT_TO", "") or _cfg("SMTP_EMAIL", "") or SMTP.get("email", "")
    push_url = _cfg("ACQ_PUSH_URL", "")
    offer_template = acq_pursuer.load_template()
    smtp_ready = bool((_cfg("SMTP_EMAIL", "") or SMTP.get("email", "")) and (_cfg("SMTP_APP_PASSWORD", "") or SMTP.get("password", "")))
    browser_ok = acq_browser.browser_available()

    badge_bg = "#0c7c59" if enabled else "#c9031e"
    badge_txt = "24/7 AUTOPILOT RUNNING" if enabled else "PAUSED"
    smtp_note = (
        "Connected email & IMAP inbox active — scanning brokerages, underwriting 0%-down cash flow, pursuing via email/SMS/forms, auto-answering screening bios, and alerting you immediately on YES/NO."
        if smtp_ready
        else "Save your Gmail/SMTP email & App Password in Settings first so El Grande can send seller-financing inquiries and watch your inbox for YES/NO replies."
    )

    tabs = [
        ("", "", f"All ({stats['total']})"),
        ("", "zero_down", f"★ Zero-Down Priority ({stats['zero_down']})"),
        ("", "cashflow", f"$ Cash-Flow+ ({stats['cash_flow_positive']})"),
        ("interested", "", f"Ready for Paperwork ({stats['interested']})"),
        ("info_requested", "", f"Info / NDA ({stats['info_requested']})"),
        ("under_contract", "", f"Under Contract ({stats['under_contract']})"),
        ("pursuing", "", f"Pursuing ({stats['pursuing']})"),
        ("queued", "", f"Queued ({stats['queued']})"),
        ("declined", "", f"Declined / No ({stats['declined']})"),
    ]
    filter_parts = []
    for st_key, fm_key, label in tabs:
        is_active = (filter_mode == fm_key and stage_filter == st_key)
        if fm_key:
            href = f"/acquisitions?filter={fm_key}"
        elif st_key:
            href = f"/acquisitions?stage={st_key}"
        else:
            href = "/acquisitions"
        extra = "background:#000;border:2px solid #fff;" if is_active else ("background:#000;border:1px solid #00c4bf;" if fm_key else "")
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
        pmt = int(d.get("monthly_payment") or 0)
        mnet = int(d.get("monthly_net") or 0)
        dscr = float(d.get("dscr") or 0.0)
        verdict = str(d.get("underwrite_verdict") or "NEEDS_FINANCIALS")

        struct = acq_uw.analyze_structure(d, subs)
        pros_li = "".join(f"<li>{html.escape(x)}</li>" for x in (struct["fold_pros"] if struct["recommendation"] == "FOLD_INTO_SUBSIDIARY" else struct["standalone_pros"]))
        cons_li = "".join(f"<li>{html.escape(x)}</li>" for x in (struct["fold_cons"] if struct["recommendation"] == "FOLD_INTO_SUBSIDIARY" else struct["standalone_cons"]))
        struct_html = (
            f'<details style="margin-top:6px;font-size:12px">'
            f'<summary style="cursor:pointer;font-weight:700;color:#fff">Structure: {html.escape(struct["headline"])}</summary>'
            f'<div style="background:rgba(0,0,0,.45);padding:8px;border-radius:6px;margin-top:4px">'
            f'<strong>Pros:</strong><ul style="margin:3px 0 6px 16px;padding:0">{pros_li}</ul>'
            f'<strong>Trade-offs:</strong><ul style="margin:3px 0 0 16px;padding:0">{cons_li}</ul>'
            f'</div></details>'
        )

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
        if d.get("contact_form_url"):
            contact_bits.append('<span style="font-size:11px;opacity:.9">Broker Form Detected</span>')
        contact_cell = "<br>".join(contact_bits) or '<span class="muted">No direct contact yet</span>'

        channels = []
        if step_sent:
            channels.append(f"Email {step_sent}/3")
        if d.get("sms_sent_at"):
            channels.append("SMS ✓")
        if d.get("form_submitted_at"):
            channels.append("Form ✓")
        if d.get("auto_replied_at"):
            channels.append("Auto-Bio ✓")
        chan_html = f'<div style="font-size:11px;opacity:.92;margin-top:4px">{" · ".join(channels)}</div>' if channels else ""

        reply_cell = (
            f'<div style="font-size:12px;background:rgba(0,0,0,.35);padding:6px 8px;border-radius:6px;margin-top:4px">{reply_snip}</div>'
            + ('<div style="font-size:11px;color:#d1fae5;margin-top:3px">✓ Owner alerted</div>' if alerted else "")
            if reply_snip
            else (chan_html or '<span class="muted">Waiting in queue</span>')
        )
        if reply_snip and chan_html:
            reply_cell += chan_html

        zd_badge = '<span style="display:inline-block;margin-left:6px;padding:3px 8px;border-radius:6px;font-size:11px;font-weight:900;background:#000000;color:#00c4bf;border:1px solid #00c4bf">★ ZERO-DOWN PRIORITY</span>' if d.get("zero_down") else ""
        cf_html = f'<div style="font-size:12px">CF/NOI: {cf}</div>' if cf else ""
        pmt_html = f'<div style="font-size:12px">0%-Down Note: <strong>${pmt:,}/mo</strong></div>' if pmt else ""
        net_sign = "+" if mnet >= 0 else "-"
        net_html = f'<div style="font-size:12px">Est. Net: <strong>{net_sign}${abs(mnet):,}/mo</strong></div>' if (pmt and d.get("cash_flow_num")) else ""
        sig_html = f'<div style="font-size:11px;opacity:.9;margin-top:3px">{signals}</div>' if signals else ""
        loc_html = f" · {loc}" if loc else ""
        row_highlight = "background:rgba(12,124,89,.32);" if stage == "interested" else (
            "background:rgba(21,101,192,.28);" if stage == "under_contract" else ""
        )
        rows_html += (
            f'<tr style="{row_highlight}">'
            f'<td><span style="display:inline-block;padding:3px 8px;border-radius:6px;font-size:11px;font-weight:800;background:{b_color};color:#fff;border:1px solid rgba(255,255,255,.5)">{html.escape(b_label)}</span>{zd_badge}'
            f'<div style="margin-top:6px">{title_link}</div>'
            f'<div style="font-size:12px;opacity:.9">{asset_lbl} · {platform}{loc_html}</div>'
            f'{struct_html}</td>'
            f'<td><strong>{price}</strong>{cf_html}{pmt_html}{net_html}'
            f'<div style="margin-top:5px">{_verdict_badge(verdict, dscr)}</div>'
            f'<div style="font-size:12px;margin-top:4px">Score: <strong>{score}/100</strong></div>'
            f'{sig_html}</td>'
            f'<td>{contact_cell}</td>'
            f'<td>{reply_cell}</td>'
            f'<td><div style="display:flex;flex-wrap:wrap;gap:5px">'
            f'<a class="btn" href="/acquisitions/deal/{did}/loi.pdf" style="padding:5px 8px;font-size:11px;background:#000;border:1px solid #00c4bf;color:#00c4bf">LOI PDF</a>'
            f"<button type='button' onclick=\"setStage({did},'under_contract')\" style='padding:5px 8px;font-size:11px;background:#1565c0'>Contract</button>"
            f"<button type='button' onclick=\"setStage({did},'interested')\" style='padding:5px 8px;font-size:11px;background:#0c7c59'>YES</button>"
            f"<button type='button' onclick=\"setStage({did},'declined')\" style='padding:5px 8px;font-size:11px;background:#c9031e'>NO</button>"
            f"<button type='button' onclick=\"setStage({did},'queued')\" style='padding:5px 8px;font-size:11px;background:#007a76'>Queue</button>"
            f'</div></td>'
            f"</tr>"
        )

    if not rows_html:
        rows_html = '<tr><td colspan="5" class="muted">No seller-financing opportunities in this view yet. Click <strong>Scan Brokerages &amp; Real Estate Now</strong> or paste listing URLs below.</td></tr>'

    sub_rows = ""
    for s in subs:
        sid = int(s["id"])
        net_s = int(s["monthly_net"])
        net_col = "#d1fae5" if net_s >= 0 else "#fecaca"
        sub_rows += (
            f"<tr>"
            f"<td><strong>{html.escape(s['name'])}</strong><div style='font-size:12px;opacity:.9'>{html.escape(s['industry'] or 'Operating Entity')} · {html.escape(s['status'].upper())}</div></td>"
            f"<td>${int(s['monthly_revenue']):,}/mo</td>"
            f"<td>${int(s['monthly_expenses']):,}/mo</td>"
            f"<td style='font-weight:800;color:{net_col}'>{'+' if net_s >= 0 else '-'}${abs(net_s):,}/mo ({s['margin_pct']:.1f}%)</td>"
            f"<td>${int(s['cash_reserve']):,}</td>"
            f"<td><strong>{int(s['autonomy_score'])}/10</strong><div style='font-size:11px'>{html.escape(s['manager_name'] or 'Owner-managed')}</div></td>"
            f"<td><button type='button' onclick='deleteSub({sid})' style='padding:4px 8px;font-size:11px;background:#c9031e'>Remove</button></td>"
            f"</tr>"
        )
    if not sub_rows:
        sub_rows = '<tr><td colspan="7" class="muted">No subsidiaries logged yet. Add your existing operating businesses below so El Grande tracks total holding-company cash flow and recommends whether new targets should fold in or run standalone.</td></tr>'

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

    def _sel(cond: bool) -> str:
        return " selected" if cond else ""

    browser_status = "Playwright/Chromium detected" if browser_ok else "HTTPX mode (install playwright+chromium for JS walls)"

    body = (
        f"<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        f"<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>24/7 Zero-Down Acquisitions &amp; Holding Suite — El Grande</title>"
        f"<style>{EL_GRANDE_CSS}"
        f".acq-grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:14px}}"
        f".acq-field{{display:flex;flex-direction:column;gap:5px}}"
        f".acq-field label{{font-size:12px;font-weight:800;letter-spacing:.04em;text-transform:uppercase}}"
        f".acq-field input,.acq-field select,.acq-field textarea{{width:100%}}"
        f".acq-actions{{display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin-top:12px}}"
        f".acq-table{{width:100%;border-collapse:collapse}}"
        f".acq-table th,.acq-table td{{padding:10px;border-bottom:1px solid rgba(255,255,255,.32);text-align:left;vertical-align:top;font-size:13px}}"
        f"</style></head><body>"
        + shell_open(
            "acquisitions",
            "24/7 Zero-Down Acquisitions & Holding Suite",
            "Hunts zero-down &amp; seller-financed businesses/real estate 24/7, underwrites Day-1 cash flow (DSCR), generates 1-click LOI PDFs, pursues via Email + SMS + Broker Forms, auto-answers buyer-bio screening, and tracks Tomey General Company subsidiaries.",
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
    <button type="button" onclick="runAction('/api/acquisitions/scan','Scanning business brokerages & real estate platforms…')">Scan Brokerages Now</button>
    <button type="button" class="secondary" onclick="runAction('/api/acquisitions/check-replies','Checking inbox for YES/NO replies, auto-bio screening & alerts…')">Check Replies &amp; Alert Me</button>
    <button type="button" class="secondary" onclick="runAction('/api/acquisitions/pursue','Sending prioritized zero-down & seller-financing emails…')">Send Queued Emails</button>
    <button type="button" class="secondary" onclick="runAction('/api/acquisitions/multichannel','Running Twilio SMS & broker contact-form outreach…')">Run SMS &amp; Forms</button>
    <button type="button" class="secondary" onclick="runAction('/api/acquisitions/digest','Sending Daily Executive Brief…')">Send Daily Brief Now</button>
    <a class="btn secondary" href="/acquisitions/buyer-profile.pdf" style="background:#000;border:1px solid #00c4bf;color:#00c4bf">Download Buyer Profile PDF</a>
  </div>
</section>

<div class="cards">
  <div class="card" style="background:#000000;border:2px solid #00c4bf"><strong>{stats['zero_down']}</strong>★ Zero-Down Priority</div>
  <div class="card" style="background:#0c7c59"><strong>{stats['interested']}</strong>Ready for Paperwork (YES)</div>
  <div class="card" style="background:#005f5c"><strong>{stats['cash_flow_positive']}</strong>Day-1 Cash-Flow+</div>
  <div class="card"><strong>{stats['pursuing']}</strong>Pursuing</div>
  <div class="card"><strong>{stats['queued']}</strong>Queued</div>
  <div class="card"><strong>{stats['sent_today']}</strong>Emails Today</div>
  <div class="card" style="background:#000000;border:1px solid #fff"><strong>${sub_sum['monthly_net']:,}/mo</strong>Subsidiaries Net ({sub_sum['count']})</div>
</div>

<section>
  <h2>Opportunities, Zero-Down Underwriting &amp; LOI Packets</h2>
  <div style="display:flex;flex-wrap:wrap;gap:8px;margin-bottom:14px">{filter_html}</div>
  <div style="overflow-x:auto">
    <table class="acq-table">
      <thead><tr><th>Opportunity &amp; Structure Advisor</th><th>0%-Down Underwriting &amp; Score</th><th>Broker Contact</th><th>Replies &amp; Channels</th><th>Actions</th></tr></thead>
      <tbody>{rows_html}</tbody>
    </table>
  </div>
</section>

<section>
  <h2>Tomey General Company LLC — Subsidiaries &amp; Holding Health</h2>
  <p class="hint">Track every operating company under Tomey General Company LLC. El Grande uses this ledger to calculate combined holding-company cash flow and recommend whether each new acquisition should <strong>fold into a matching subsidiary</strong> or <strong>run as a standalone ring-fenced LLC</strong>.</p>
  <div class="cards" style="margin:10px 0 14px">
    <div class="card"><strong>{sub_sum['count']}</strong>Active Subsidiaries</div>
    <div class="card"><strong>${sub_sum['monthly_revenue']:,}</strong>Combined Revenue / mo</div>
    <div class="card" style="background:#0c7c59"><strong>${sub_sum['monthly_net']:,}</strong>Combined Net / mo</div>
    <div class="card"><strong>${sub_sum['cash_reserve']:,}</strong>Cash Reserves</div>
    <div class="card"><strong>{sub_sum['avg_autonomy']}/10</strong>Avg Autonomy</div>
  </div>
  <div style="overflow-x:auto;margin-bottom:14px">
    <table class="acq-table">
      <thead><tr><th>Subsidiary</th><th>Revenue</th><th>Expenses</th><th>Net Profit</th><th>Cash Reserve</th><th>Autonomy / Manager</th><th></th></tr></thead>
      <tbody>{sub_rows}</tbody>
    </table>
  </div>
  <form id="sub-form" onsubmit="saveSub(event)">
    <div class="acq-grid">
      <div class="acq-field"><label>Subsidiary Name</label><input name="name" required placeholder="All By DeVoll LLC"></div>
      <div class="acq-field"><label>Industry / Trade</label><input name="industry" placeholder="Mobile Mechanic, Hauling, Storage"></div>
      <div class="acq-field"><label>Monthly Revenue ($)</label><input name="monthly_revenue" placeholder="12000"></div>
      <div class="acq-field"><label>Monthly Expenses ($)</label><input name="monthly_expenses" placeholder="6500"></div>
      <div class="acq-field"><label>Cash Reserve ($)</label><input name="cash_reserve" placeholder="15000"></div>
      <div class="acq-field"><label>Manager / Operator</label><input name="manager_name" placeholder="GM Name or Owner"></div>
      <div class="acq-field"><label>Autonomy Score (1-10)</label><input name="autonomy_score" type="number" min="1" max="10" value="7"></div>
    </div>
    <div class="acq-actions">
      <button type="submit">Add / Update Subsidiary</button>
      <span id="sub-msg" class="hint"></span>
    </div>
  </form>
</section>

<section>
  <h2>Target Criteria, Underwriting, Multi-Channel &amp; Daily Brief Settings</h2>
  <form id="acq-settings-form" onsubmit="saveSettings(event)">
    <div class="acq-grid">
      <div class="acq-field">
        <label for="acq-regions">Target Regions / States</label>
        <input id="acq-regions" name="regions" value="{html.escape(regions)}" placeholder="Michigan, Midwest">
      </div>
      <div class="acq-field">
        <label for="acq-focus">Asset Focus</label>
        <select id="acq-focus" name="asset_focus">
          <option value="both"{_sel(asset_focus == "both")}>Businesses + Real Estate</option>
          <option value="business"{_sel(asset_focus == "business")}>Businesses Only</option>
          <option value="real_estate"{_sel(asset_focus == "real_estate")}>Real Estate Only</option>
        </select>
      </div>
      <div class="acq-field">
        <label for="acq-zd-mode">Financing Priority Filter</label>
        <select id="acq-zd-mode" name="zero_down_only">
          <option value="0"{_sel(not zero_down_only)}>Zero-Down Priority First, Then Seller Financing</option>
          <option value="1"{_sel(zero_down_only)}>Strict Zero-Down / 100% Seller Financing ONLY</option>
        </select>
      </div>
      <div class="acq-field">
        <label for="acq-skip-over">Underwriting Trap Filter</label>
        <select id="acq-skip-over" name="skip_overpriced">
          <option value="0"{_sel(not skip_overpriced)}>Flag Overpriced Deals (Still Allow Pursuit)</option>
          <option value="1"{_sel(skip_overpriced)}>Auto-Skip Overpriced Deals (DSCR &lt; 1.0)</option>
        </select>
      </div>
      <div class="acq-field">
        <label for="acq-rate">0%-Down Note Rate (%)</label>
        <input id="acq-rate" name="note_rate" value="{html.escape(note_rate)}" placeholder="7.0">
      </div>
      <div class="acq-field">
        <label for="acq-years">0%-Down Note Term (Years)</label>
        <input id="acq-years" name="note_years" type="number" min="1" max="30" value="{html.escape(note_years)}">
      </div>
      <div class="acq-field">
        <label for="acq-max-price">Max Asking Price (USD)</label>
        <input id="acq-max-price" name="max_price" value="{html.escape(max_price)}" placeholder="750000">
      </div>
      <div class="acq-field">
        <label for="acq-cap">Daily Email Cap</label>
        <input id="acq-cap" name="daily_cap" type="number" min="1" max="100" value="{html.escape(daily_cap)}">
      </div>
      <div class="acq-field">
        <label for="acq-interval">Auto-Scan Every (Hours)</label>
        <input id="acq-interval" name="scan_hours" type="number" min="1" max="72" value="{html.escape(scan_hours)}">
      </div>
      <div class="acq-field">
        <label for="acq-browser">Browser Scraper ({html.escape(browser_status)})</label>
        <select id="acq-browser" name="browser_scrape">
          <option value="0"{_sel(not browser_enabled)}>Fast HTTPX + Auto-Fallback</option>
          <option value="1"{_sel(browser_enabled)}>Prefer Headless Chromium / Playwright</option>
        </select>
      </div>
      <div class="acq-field">
        <label for="acq-sms">Twilio SMS Follow-Ups</label>
        <select id="acq-sms" name="sms_enabled">
          <option value="0"{_sel(not sms_enabled)}>Off (Email Only)</option>
          <option value="1"{_sel(sms_enabled)}>Enabled (Uses Settings Twilio)</option>
        </select>
      </div>
      <div class="acq-field">
        <label for="acq-forms">Auto Broker Contact Forms</label>
        <select id="acq-forms" name="form_submit">
          <option value="0"{_sel(not form_enabled)}>Off</option>
          <option value="1"{_sel(form_enabled)}>Enabled (Non-CAPTCHA Forms Only)</option>
        </select>
      </div>
      <div class="acq-field">
        <label for="acq-autoscreen">Auto-Answer Buyer-Bio Screening</label>
        <select id="acq-autoscreen" name="auto_screen">
          <option value="0"{_sel(not auto_screen)}>Off (Alert Only)</option>
          <option value="1"{_sel(auto_screen)}>Enabled (Auto-Send Buyer Bio + Alert)</option>
        </select>
      </div>
      <div class="acq-field">
        <label for="acq-digest">Daily Executive Owner Brief</label>
        <select id="acq-digest" name="digest_enabled">
          <option value="1"{_sel(digest_enabled)}>Enabled (Once Daily)</option>
          <option value="0"{_sel(not digest_enabled)}>Off</option>
        </select>
      </div>
      <div class="acq-field">
        <label for="acq-digest-hour">Daily Brief Hour (0-23 Local)</label>
        <input id="acq-digest-hour" name="digest_hour" type="number" min="0" max="23" value="{html.escape(digest_hour)}">
      </div>
      <div class="acq-field">
        <label for="acq-alert-email">Instant YES/NO &amp; Brief Email</label>
        <input id="acq-alert-email" name="alert_email" type="email" value="{html.escape(alert_email)}" placeholder="your@email.com">
      </div>
      <div class="acq-field">
        <label for="acq-push-url">Optional Phone Push URL (ntfy.sh)</label>
        <input id="acq-push-url" name="push_url" value="{html.escape(push_url)}" placeholder="https://ntfy.sh/tomey-acquisitions">
      </div>
    </div>
    <div class="acq-grid" style="margin-top:12px">
      <div class="acq-field">
        <label for="acq-brokerages">Extra Brokerage / Listing Pages (1 URL per line)</label>
        <textarea id="acq-brokerages" name="brokerage_urls" rows="3">{html.escape(brokerage_urls)}</textarea>
      </div>
      <div class="acq-field">
        <label for="acq-queries">Custom Search Queries (1 per line)</label>
        <textarea id="acq-queries" name="custom_queries" rows="3">{html.escape(custom_queries)}</textarea>
      </div>
    </div>
    <div class="acq-field" style="margin-top:12px">
      <label for="acq-template">Zero-Down / Seller-Financing Inquiry Email Template</label>
      <textarea id="acq-template" name="offer_template" rows="7">{html.escape(offer_template)}</textarea>
    </div>
    <div class="acq-actions">
      <button type="submit">Save All Acquisition Settings &amp; Re-Underwrite Deals</button>
      <span id="acq-save-msg" class="hint"></span>
    </div>
  </form>
</section>

<section>
  <h2>Paste Listing URLs or CSV to Pursue Immediately</h2>
  <p class="hint">Paste BizBuySell, BizQuest, LoopNet, Crexi, or broker URLs (one per line) or CSV rows with <code>title,asking_price,cash_flow,broker_email,broker_phone,listing_url,location,terms</code>.</p>
  <textarea id="acq-import-text" rows="4" style="width:100%" placeholder="https://www.bizbuysell.com/Business-Opportunity/..."></textarea>
  <div class="acq-actions">
    <button type="button" onclick="importDeals()">Import, Underwrite &amp; Queue</button>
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
      method: 'POST', headers: {{'Content-Type': 'application/json'}}, body: JSON.stringify({{enabled: !!enable}})
    }});
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || 'Could not update autopilot.');
    badge.textContent = d.enabled ? '24/7 AUTOPILOT RUNNING' : 'PAUSED';
    badge.style.background = d.enabled ? '#0c7c59' : '#c9031e';
    st.textContent = d.message || (d.enabled ? '24/7 Acquisitions running.' : '24/7 Acquisitions paused.');
  }} catch (e) {{ st.textContent = 'Error: ' + e.message; }}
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
  }} catch (e) {{ st.textContent = 'Error: ' + e.message; }}
}}

async function saveSettings(ev) {{
  ev.preventDefault();
  const msg = document.getElementById('acq-save-msg');
  msg.textContent = 'Saving settings & re-underwriting deals…';
  const payload = Object.fromEntries(new FormData(ev.target).entries());
  try {{
    const r = await fetch('/api/acquisitions/settings', {{
      method: 'POST', headers: {{'Content-Type': 'application/json'}}, body: JSON.stringify(payload)
    }});
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || 'Save failed.');
    msg.textContent = d.message || 'Saved!';
    setTimeout(() => location.reload(), 700);
  }} catch (e) {{ msg.textContent = 'Error: ' + e.message; }}
}}

async function saveSub(ev) {{
  ev.preventDefault();
  const msg = document.getElementById('sub-msg');
  msg.textContent = 'Saving subsidiary…';
  const payload = Object.fromEntries(new FormData(ev.target).entries());
  try {{
    const r = await fetch('/api/acquisitions/subsidiaries', {{
      method: 'POST', headers: {{'Content-Type': 'application/json'}}, body: JSON.stringify(payload)
    }});
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || 'Save failed.');
    msg.textContent = 'Subsidiary saved!';
    setTimeout(() => location.reload(), 500);
  }} catch (e) {{ msg.textContent = 'Error: ' + e.message; }}
}}

async function deleteSub(id) {{
  const r = await fetch('/api/acquisitions/subsidiaries/' + id + '/delete', {{method: 'POST'}});
  if (r.ok) location.reload();
}}

async function importDeals() {{
  const box = document.getElementById('acq-import-text');
  const msg = document.getElementById('acq-import-msg');
  if (!box.value.trim()) {{ msg.textContent = 'Paste at least one URL or CSV row first.'; return; }}
  msg.textContent = 'Inspecting, underwriting & queuing…';
  try {{
    const r = await fetch('/api/acquisitions/import', {{
      method: 'POST', headers: {{'Content-Type': 'application/json'}}, body: JSON.stringify({{text: box.value}})
    }});
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || 'Import failed.');
    msg.textContent = d.message || 'Imported!';
    box.value = '';
    setTimeout(() => location.reload(), 900);
  }} catch (e) {{ msg.textContent = 'Error: ' + e.message; }}
}}

async function setStage(dealId, stage) {{
  const r = await fetch('/api/acquisitions/deal/' + dealId + '/stage', {{
    method: 'POST', headers: {{'Content-Type': 'application/json'}}, body: JSON.stringify({{stage}})
  }});
  if (r.ok) location.reload();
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
    fmode = (request.args.get("filter") or "").strip().lower()
    return Response(_render_acquisitions_page(stage_filter=stage, filter_mode=fmode), mimetype="text/html")


@bp.route("/acquisitions/deal/<int:deal_id>/loi.pdf")
def acquisitions_loi_pdf(deal_id: int):
    conn = acq_store.connect()
    try:
        deal = acq_store.get_deal(conn, deal_id)
    finally:
        conn.close()
    if not deal:
        return jsonify({"ok": False, "error": "Deal not found"}), 404
    pdf_bytes, filename, _ = acq_docs.generate_loi_pdf(deal)
    return Response(
        pdf_bytes,
        mimetype="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@bp.route("/acquisitions/buyer-profile.pdf")
def acquisitions_buyer_profile_pdf():
    pdf_bytes, filename, _ = acq_docs.generate_buyer_profile_pdf()
    return Response(
        pdf_bytes,
        mimetype="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@bp.route("/api/acquisitions/summary")
def acquisitions_summary():
    conn = acq_store.connect()
    try:
        stats = acq_store.summary_stats(conn)
    finally:
        conn.close()
    return jsonify({"ok": True, "enabled": _cfg("ACQ_AUTOPILOT_ENABLED", "0") == "1", "stats": stats})


@bp.route("/api/acquisitions/companion")
def acquisitions_companion_feed():
    """Ultra-lightweight read-only status feed for KaiOS / mobile companion viewers."""
    conn = acq_store.connect()
    try:
        stats = acq_store.summary_stats(conn)
        subs = acq_store.subsidiary_summary(conn)
        ready = acq_store.list_deals(conn, stage="interested", limit=8)
        runs = acq_store.recent_runs(conn, limit=6)
    finally:
        conn.close()
    return jsonify({
        "ok": True,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "autopilot_running": _cfg("ACQ_AUTOPILOT_ENABLED", "0") == "1",
        "stats": {
            "ready_yes": stats["interested"],
            "zero_down": stats["zero_down"],
            "cash_flow_positive": stats["cash_flow_positive"],
            "pursuing": stats["pursuing"],
            "queued": stats["queued"],
            "declined": stats["declined"],
            "sent_today": stats["sent_today"],
            "sms_sent": stats["sms_sent"],
            "forms_submitted": stats["forms_submitted"],
        },
        "subsidiaries": subs,
        "ready_deals": [
            {
                "id": d["id"],
                "title": d["title"][:60],
                "price": d["asking_price"],
                "dscr": d["dscr"],
                "zero_down": bool(d["zero_down"]),
                "phone": d["broker_phone"],
                "email": d["broker_email"],
                "reply": d["reply_snippet"][:140],
            }
            for d in ready
        ],
        "recent_activity": [
            {
                "time": str(r["started_at"])[5:16],
                "kind": r["kind"],
                "new": r["new_count"],
                "sent": r["sent_count"],
                "replies": r["replies_count"],
            }
            for r in runs
        ],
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
            "message": "24/7 Acquisition Autopilot is ACTIVE — scanning brokerages, underwriting zero-down cash flow, pursuing deals, and watching your inbox every 15 minutes.",
        })
    return jsonify({"ok": True, "enabled": False, "message": "24/7 Acquisition Autopilot paused. Existing deals and replies remain saved."})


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
    try:
        note_rate = f"{max(0.0, min(25.0, float(str(data.get('note_rate', '7.0') or '7.0')))):.2f}"
    except ValueError:
        note_rate = "7.00"
    note_years = str(max(1, min(30, int(str(data.get("note_years", "10") or "10")))))
    digest_hour = str(max(0, min(23, int(str(data.get("digest_hour", "8") or "8")))))
    brokerage_urls = _sanitize_env_line(data.get("brokerage_urls", ""), sep="; ")
    custom_queries = _sanitize_env_line(data.get("custom_queries", ""), sep="; ")
    alert_email = str(data.get("alert_email", "") or "").strip()
    push_url = str(data.get("push_url", "") or "").strip()
    if push_url and not push_url.startswith(("http://", "https://")):
        return jsonify({"ok": False, "error": "Push URL must start with https:// or http://"}), 400
    for ch in ("\r", "\n", "'", '"', "\\", "%"):
        alert_email = alert_email.replace(ch, "")
        push_url = push_url.replace(ch, "")

    def _flag(key: str, default: str = "0") -> str:
        raw = str(data.get(key, default)).strip().lower()
        return "1" if raw in ("1", "true", "yes", "on") else "0"

    updates = {
        "ACQ_REGIONS": regions or "Michigan, Midwest",
        "ACQ_ASSET_FOCUS": asset_focus,
        "ACQ_ZERO_DOWN_ONLY": _flag("zero_down_only", "0"),
        "ACQ_SKIP_OVERPRICED": _flag("skip_overpriced", "0"),
        "ACQ_NOTE_RATE_PCT": note_rate,
        "ACQ_NOTE_YEARS": note_years,
        "ACQ_BROWSER_SCRAPE_ENABLED": _flag("browser_scrape", "0"),
        "ACQ_SMS_ENABLED": _flag("sms_enabled", "0"),
        "ACQ_FORM_SUBMIT_ENABLED": _flag("form_submit", "0"),
        "ACQ_AUTO_SCREEN_REPLY": _flag("auto_screen", "0"),
        "ACQ_DIGEST_ENABLED": _flag("digest_enabled", "1"),
        "ACQ_DIGEST_HOUR": digest_hour,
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
        conn = acq_store.connect()
        try:
            re_count = acq_store.reunderwrite_all(conn)
        finally:
            conn.close()
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True, "message": f"Settings saved & re-underwrote {re_count} opportunity(ies)!"})


@bp.route("/api/acquisitions/subsidiaries", methods=["GET", "POST"])
def acquisitions_subsidiaries():
    conn = acq_store.connect()
    try:
        if request.method == "POST":
            data = request.get_json(silent=True) or {}
            sid = acq_store.upsert_subsidiary(conn, data)
            return jsonify({"ok": True, "id": sid, "summary": acq_store.subsidiary_summary(conn)})
        return jsonify({"ok": True, "subsidiaries": acq_store.list_subsidiaries(conn), "summary": acq_store.subsidiary_summary(conn)})
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    finally:
        conn.close()


@bp.route("/api/acquisitions/subsidiaries/<int:sub_id>/delete", methods=["POST"])
def acquisitions_subsidiary_delete(sub_id: int):
    conn = acq_store.connect()
    try:
        acq_store.delete_subsidiary(conn, sub_id)
    finally:
        conn.close()
    return jsonify({"ok": True})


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


@bp.route("/api/acquisitions/multichannel", methods=["POST"])
def acquisitions_multichannel_now():
    conn = acq_store.connect()
    try:
        sms = acq_multi.pursue_sms_deals(conn)
        forms = acq_multi.pursue_contact_forms(conn)
    finally:
        conn.close()
    return jsonify({
        "ok": True,
        "sms": sms,
        "forms": forms,
        "message": f"Multi-channel pass: {sms.get('sent', 0)} SMS sent, {forms.get('submitted', 0)} broker contact form(s) submitted.",
    })


@bp.route("/api/acquisitions/digest", methods=["POST"])
def acquisitions_digest_now():
    conn = acq_store.connect()
    try:
        res = acq_notifier.send_daily_digest(conn)
    finally:
        conn.close()
    return jsonify({
        "ok": True,
        **res,
        "message": "Daily Executive Owner Brief sent!" if res.get("sent") else "Daily Brief logged (configure SMTP email or Push URL in Settings to deliver).",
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
        "message": f"Imported & underwrote {res.get('imported', 0)} listing(s) ({res.get('new', 0)} new).",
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
