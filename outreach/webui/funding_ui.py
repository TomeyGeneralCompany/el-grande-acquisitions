"""Financing screen for the personal Acquisitions edition."""
from flask import Blueprint, abort, render_template_string, request
import httpx

from acquisitions import funding
from webui.theme import EL_GRANDE_CSS, shell_open, shell_close

bp = Blueprint("funding", __name__)

PAGE = """
{% macro card(item) -%}
<article><strong><a href="{{ item.url }}" rel="noreferrer" target="_blank">{{ item.name }}</a></strong>
<p>{{ item.kind|title }} · {{ item.fit }} · {{ item.status }}</p>
{% if item.agency %}<p>{{ item.agency }}</p>{% endif %}
{% if item.deadline %}<p>Listed close date: {{ item.deadline }}</p>{% endif %}
{% if item.eligibility %}<p><strong>Published applicant rules:</strong> {{ item.eligibility }}</p>{% endif %}
{% if item.match %}<p><strong>Cost sharing:</strong> {{ item.match }}</p>{% endif %}
{% if item.award %}<p><strong>Listed award ceiling:</strong> {{ item.award }}</p>{% endif %}
{% if item.notes %}<p>{{ item.notes }}</p>{% endif %}
{% if item.docs %}<p><strong>What to prepare or verify:</strong> {{ item.docs }}</p>{% endif %}
{% if item.reasons %}<ul>{% for reason in item.reasons %}<li>{{ reason }}</li>{% endfor %}</ul>{% endif %}
</article>{%- endmacro %}
<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Grants &amp; Loans · El Grande</title><style>{{ css|safe }}
.fund-grid {display:grid;grid-template-columns:repeat(auto-fit,minmax(205px,1fr));gap:12px}
.fund-grid label {display:flex;flex-direction:column;gap:4px}
.fund-results {display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,320px),1fr));gap:10px}
.fund-results article {padding:14px;border:1px solid #888;border-radius:8px;overflow-wrap:anywhere}
.fund-results article p {margin:8px 0}
.fund-actions {display:flex;gap:10px;flex-wrap:wrap;margin-top:12px}
</style></head><body>{{ shell|safe }}
<section>
<a href="/acquisitions">← Acquisitions</a>
<p>Screen a deal locally. Only the selected public topic and page number go to Grants.gov.
These inputs are not saved. No lender is contacted, no credit check is run, and nothing is submitted.</p>
{% if error %}<p role="alert"><strong>{{ error }}</strong></p>{% endif %}
<form method="post" autocomplete="off">
<div class="fund-grid">
<label>Funding type<select name="kind">
{% for key,label in [('all','Grants and loans'),('grant','Grants only'),('loan','Loans only')] %}
<option value="{{ key }}" {% if values.kind == key %}selected{% endif %}>{{ label }}</option>{% endfor %}
</select></label>
<label>Use of funds<select name="purpose">{% for key,label in purposes.items() %}
<option value="{{ key }}" {% if values.purpose == key %}selected{% endif %}>{{ label }}</option>{% endfor %}</select></label>
<label>Project state<input name="state" value="{{ values.state }}" maxlength="2" placeholder="MI"></label>
<label>Project county<input name="county" value="{{ values.county }}" maxlength="55"></label>
<label>USDA rural address<select name="rural">
{% for key,label in [('','Not verified'),('yes','Verified eligible'),('no','Not eligible')] %}
<option value="{{ key }}" {% if values.rural == key %}selected{% endif %}>{{ label }}</option>{% endfor %}
</select></label>
<label>Federal grant topic<select name="topic">{% for key,label in topics.items() %}
<option value="{{ key }}" {% if values.topic == key %}selected{% endif %}>{{ label|title }}</option>{% endfor %}
</select></label>
</div>
<h3>Deal and borrower information <small>(optional)</small></h3>
<div class="fund-grid">{% for key,(label,limit) in fields.items() if not key.startswith('min_') %}
<label>{{ label }}{% if key in money %} ($){% endif %}
<input type="number" name="{{ key }}" min="{{ 300 if key == 'credit' else 0 }}" max="{{ limit }}"
 step="{{ '0.01' if key in money else '1' }}" value="{{ values.get(key,'') }}"></label>
{% endfor %}</div>
<details {% if checks %}open{% endif %}><summary>Lender quote filters (optional)</summary>
<p>Enter only requirements a lender actually gave you. They are not treated as universal program rules.</p>
<div class="fund-grid">{% for key,(label,limit) in fields.items() if key.startswith('min_') %}
<label>{{ label }}{% if key in money %} ($){% endif %}
<input type="number" name="{{ key }}" min="{{ 300 if key == 'min_credit' else 0 }}" max="{{ limit }}"
 step="{{ '1' if key == 'min_credit' else '0.01' }}" value="{{ values.get(key,'') }}"></label>
{% endfor %}</div></details>
<div class="fund-actions">
<button name="action" value="local">Screen local programs</button>
{% if page > 1 %}<button name="action" value="federal:{{ page-1 }}">Previous grants</button>{% endif %}
<button name="action" value="federal:1">Search live federal grants</button>
{% if live and page < live.pages %}<button name="action" value="federal:{{ page+1 }}">Next grants</button>{% endif %}
<a class="btn secondary" href="/acquisitions/funding">Clear</a>
</div></form>
</section>
{% if deal or checks %}<section><h2>Deal screen</h2>
{% if deal.gap is not none %}<p>Remaining funding after cash and stated seller financing: <strong>{{ deal.gap|usd }}</strong>.
Seller financing reduces the funding gap but is not counted as cash down.</p>{% endif %}
{% if deal.cash_pct is not none %}<p>Cash down: <strong>{{ "%.2f"|format(deal.cash_pct) }}%</strong> of stated cost.</p>{% endif %}
{% if deal.value_gap is not none %}<p>Price minus estimated value: <strong>{{ deal.value_gap|usd }}</strong> (not a lender appraisal).</p>{% endif %}
{% if credit or collateral is not none or revenue is not none or months is not none %}
<p>Credit, equity, revenue and operating history can matter to lender underwriting. No automatic denial or approval is inferred.</p>{% endif %}
{% if checks %}<ul>{% for item in checks %}<li>{{ item }}</li>{% endfor %}</ul>{% endif %}</section>{% endif %}
{% if live or live_error %}<section id="live-grants"><h2>Live federal grants</h2>
{% if live_error %}<p role="alert">{{ live_error }}</p>{% endif %}
{% if live %}
<p>{{ live.total }} results reported by Grants.gov. Page {{ page }} of {{ live.pages or 1 }}. Checked {{ live.checked }}.
A grant appearing here does not mean it funds a business purchase. Confirm applicant type, permitted expenses and deadline.</p>
<div class="fund-results">{% for item in live.rows %}{{ card(item) }}{% else %}<p>No grants found for this topic.</p>{% endfor %}</div>
{% endif %}</section>{% endif %}
<section><h2>Program directory</h2><p>Local filters screen published program uses, not final eligibility.
The directory includes loans and state/local grants. Check the official source for current availability and terms.</p>
<div class="fund-results">{% for item in programs if not item.fit.startswith('Outside') %}{{ card(item) }}
{% else %}<p>No directory programs matched the selected filters.</p>{% endfor %}</div>
{% if programs|selectattr('fit','in',['Outside stated use','Outside stated area'])|list %}
<details><summary>Programs outside the selected use or area</summary><div class="fund-results">
{% for item in programs if item.fit.startswith('Outside') %}{{ card(item) }}{% endfor %}</div></details>
{% endif %}</section>
{{ close|safe }}</body></html>
"""

@bp.app_template_filter("usd")
def usd(value):
    return f"${value:,.2f}"


@bp.route("/acquisitions/funding", methods=["GET", "POST"])
def funding_page():
    # This screen is intentionally unavailable through non-local hosts.
    if request.host.split(":", 1)[0] not in {"127.0.0.1", "localhost"}:
        abort(403)
    values = dict(state="MI", county="Manistee", kind="all", purpose="acquire", rural="", topic="business")
    profile = funding.inputs(values)
    live = live_error = error = None
    page = 1
    if request.method == "POST":
        origin = request.headers.get("Origin")
        if request.headers.get("Sec-Fetch-Site") not in {None, "none", "same-origin"} or (origin and origin != request.host_url.rstrip("/")):
            abort(403)
        if request.content_length and request.content_length > 16384:
            abort(413)
        form = request.form
        for key in {*funding.FIELDS, *values}:
            if key in form:
                values[key] = form.get(key, "")[:100]
        try:
            profile = funding.inputs(values)
            action = form.get("action", "local")
            if action.startswith("federal:") and profile["kind"] != "loan":
                page = int(action.partition(":")[2])
                if not 1 <= page <= 100:
                    raise ValueError("Invalid federal results page.")
                try:
                    live = funding.federal(profile["topic"], page)
                except (httpx.HTTPError, ValueError, TypeError, ImportError):
                    live_error = "Grants.gov did not return results. Retry later; local program screening still works."
            elif action.startswith("federal:"):
                live_error = "To search Grants.gov, select Grants only or Grants and loans."
        except ValueError as exc:
            error = str(exc)
    checks = funding.quoted_checks(profile)
    deal = funding.deal(profile)
    return render_template_string(
        PAGE, css=EL_GRANDE_CSS, shell=shell_open("acquisitions", "Grants & Loans", "Funding for purchases and projects."),
        close=shell_close(), values=values, purposes=funding.PURPOSES, topics=funding.TOPICS,
        fields=funding.FIELDS, money=funding.MONEY, programs=[] if error else funding.catalog(profile),
        deal=deal if any(v is not None for v in deal.values()) or checks else None,
        checks=checks, page=page, live=live, live_error=live_error, error=error, **{key: profile[key] for key in ("credit", "collateral", "revenue", "months")}
    ), 400 if error else 200, {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
