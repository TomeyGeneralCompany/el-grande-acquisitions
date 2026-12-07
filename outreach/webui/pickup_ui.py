"""The Acquisitions pickup lead queue."""
from decimal import Decimal
from hashlib import sha256
import re

from flask import Blueprint, abort, redirect, render_template_string, request, url_for

from acquisitions import pickups
from webui.theme import EL_GRANDE_CSS, shell_close, shell_open

bp = Blueprint("pickup", __name__)

PAGE = """
<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Scrap &amp; Cleanout Scanner · El Grande</title><style>{{ css|safe }}
.pick-grid {display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:10px}
.pick-grid label {display:flex;flex-direction:column;gap:4px}
.pick-queue {display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,365px),1fr));gap:12px}
.pick-queue article {padding:14px;border:1px solid #888;border-radius:8px;overflow-wrap:anywhere}
.pick-row {display:flex;flex-wrap:wrap;gap:12px;align-items:center}
</style></head><body>{{ shell|safe }}
<section><a href="/acquisitions">← Acquisitions</a>
<h2>Alert scanner: {{ 'On' if enabled else 'Off' }}</h2>
<p>{{ status or 'No alerts have been checked.' }} {% if checked %}Last successful scan: {{ checked }}.{% endif %}</p>
<form method="post" class="pick-row">
{% if enabled %}<button name="action" value="pause">Pause</button><button name="action" value="scan">Scan now</button>
{% else %}<button name="action" value="enable">Enable read-only scanning</button>{% endif %}
</form>
<details {% if not enabled %}open{% endif %}><summary>One-time alert setup</summary>
<ol><li>In Craigslist, use the following prefilled Manistee-area searches. Save the ones you want and turn on email alerts.
<a href="https://nwmi.craigslist.org/search/zip?postal=49660&amp;search_distance=45" target="_blank" rel="noreferrer">Free items</a> ·
<a href="https://nwmi.craigslist.org/search/sss?postal=49660&amp;search_distance=45&amp;query=scrap" target="_blank" rel="noreferrer">Scrap</a> ·
<a href="https://nwmi.craigslist.org/search/ggg?postal=49660&amp;search_distance=45&amp;query=cleanout" target="_blank" rel="noreferrer">Cleanout gigs</a>.</li>
<li>In the mailbox already configured in El Grande, create a label or folder named <code>ElGrande-Scrap</code>.
Use a mail filter for the confirmed alert sender/searches to route just those alerts there. On Gmail, make sure the label is visible to IMAP.</li>
<li>Click Enable. While El Grande is running, it checks only that folder every five minutes. The first scan checks up to 40 recent alerts.</li></ol>
<p>Facebook Marketplace: paste a direct item link, or drop a direct item link into an email in the same folder. The scanner does not sign into Marketplace or fetch listing pages. It does not claim jobs, send messages, or store alert bodies.</p></details></section>
{% if error %}<section><p role="alert">{{ error }}</p></section>{% endif %}
<section><h2>Add a lead yourself</h2>
<form method="post">
<div class="pick-grid">
<label>Direct Craigslist / Marketplace link, if any <input type="url" name="url" maxlength="1000"></label>
<label>Lead type<select name="kind">{% for k in kinds %}<option>{{ k }}</option>{% endfor %}</select></label>
<label>Pickup notes (required without a link)<input name="notes" maxlength="500" placeholder="Town, item, timing, loading requirements"></label>
</div><button name="action" value="add">Add lead</button>
</form></section>
<section><h2>Pickup queue</h2>
<form method="get" class="pick-row">
<label>Stage <select name="stage"><option value="">All</option>{% for s in states %}<option value="{{ s }}" {% if stage==s %}selected{% endif %}>{{ s|title }}</option>{% endfor %}</select></label>
<label>Type <select name="kind"><option value="">All</option>{% for k in kinds %}<option {% if kind==k %}selected{% endif %}>{{ k }}</option>{% endfor %}</select></label>
<button>Filter</button></form>
<p>{{ counts }} matching leads. Review active listings, location, ownership, loading, and disposal costs before claiming. A cleanout alert doesn’t imply anyone will pay; verify the quote first.</p>
<div class="pick-queue">
{% for r in rows %}<article>
<strong>{{ r.kind }} · {{ r.source }}</strong>
<p>{{ r.stage|title }} · {{ r.added }} UTC{% if r.url %} · <a href="{{ r.url }}" target="_blank" rel="noreferrer">Original listing</a>{% endif %}</p>
{% if r.proceeds is not none and r.costs is not none %}<p><strong>{{ (r.proceeds-r.costs)|pickup_money }} net</strong> ({{ 'logged' if r.stage=='done' else 'estimate' }})</p>{% endif %}
<form method="post">
<input type="hidden" name="key" value="{{ r.key }}">
<label>Notes<textarea name="notes" rows="2" maxlength="500">{{ r.notes }}</textarea></label>
<div class="pick-grid">
<label>Stage<select name="stage">{% for s in states %}<option value="{{ s }}" {% if s==r.stage %}selected{% endif %}>{{ s|title }}</option>{% endfor %}</select></label>
<label>Proceeds ($)<input type="number" min="0" step=".01" name="proceeds" value="{{ (r.proceeds/100) if r.proceeds is not none else '' }}"></label>
<label>Total costs ($)<input type="number" min="0" step=".01" name="costs" value="{{ (r.costs/100) if r.costs is not none else '' }}"></label>
</div><button name="action" value="update">Save</button>
</form></article>{% else %}<p>No leads yet. Add a listing or enable alert scanning above.</p>{% endfor %}</div>
{% if page > 1 %}<a href="{{ url_for('pickup.pickups_page',page=page-1,stage=stage,kind=kind) }}">Previous</a>{% endif %}
{% if (page*40)<counts %}<a href="{{ url_for('pickup.pickups_page',page=page+1,stage=stage,kind=kind) }}">Next</a>{% endif %}
</section>{{ close|safe }}</body></html>
"""


@bp.app_template_filter("pickup_money")
def pickup_money(cents):
    return f"${cents / 100:,.2f}"


def amount(value):
    value = value.strip()
    if not value:
        return None
    if not re.fullmatch(r"[0-9]{1,7}(?:\.[0-9]{1,2})?", value):
        raise ValueError("Use a nonnegative dollar amount with at most two decimal places.")
    return int(Decimal(value) * 100)


@bp.route("/acquisitions/pickups", methods=["GET","POST"])
def pickups_page():
    if request.host.split(":", 1)[0] not in {"127.0.0.1", "localhost"}:
        abort(403)
    error = None
    if request.method == "POST":
        origin = request.headers.get("Origin")
        if request.headers.get("Sec-Fetch-Site") not in {None,"none","same-origin"} or (origin and origin != request.host_url.rstrip("/")):
            abort(403)
        if request.content_length and request.content_length > 12000:
            abort(413)
        f = request.form
        action = f.get("action")
        try:
            with pickups.connect() as db:
                if action == "enable":
                    pickups.set_meta(db, "enabled", "1")
                elif action == "pause":
                    pickups.set_meta(db, "enabled", "0")
                    pickups.set_meta(db, "status", "Scan paused.")
                elif action == "scan":
                    if pickups.get_meta(db,"enabled") != "1":
                        raise ValueError("Enable the scanner before checking the mailbox.")
                elif action == "add":
                    raw, notes, category = f.get("url","").strip(), f.get("notes","").strip()[:500], f.get("kind","Needs review")
                    if category not in pickups.KINDS:
                        raise ValueError("Choose a valid lead type.")
                    link = pickups.canonical(raw) if raw else None
                    if raw and link is None:
                        raise ValueError("Use the direct Craigslist post or Facebook Marketplace item URL, not a search or share URL.")
                    if not raw and not notes:
                        raise ValueError("Add a link or your own pickup notes.")
                    source, url, key = link or ("Manual","","manual:"+sha256(notes.casefold().encode()).hexdigest())
                    if pickups.add(db,key,source,url,category):
                        db.execute("UPDATE leads SET notes=? WHERE key=?", (notes,key))
                elif action == "update":
                    stage = f.get("stage")
                    if stage not in pickups.STATES:
                        raise ValueError("Choose a valid stage.")
                    db.execute("UPDATE leads SET stage=?,notes=?,proceeds=?,costs=? WHERE key=?",
                               (stage,f.get("notes","").strip()[:500],amount(f.get("proceeds","")),
                                amount(f.get("costs","")),f.get("key","")))
                else:
                    raise ValueError("Unknown action.")
            if action in {"enable","scan"}:
                pickups.start_background()
                pickups.scan_in_background()
            return redirect(url_for("pickup.pickups_page"), code=303)
        except ValueError as exc:
            error = str(exc)
    stage = request.args.get("stage", "")
    kind = request.args.get("kind", "")
    page = max(1,min(500,request.args.get("page", 1, type=int)))
    with pickups.connect() as db:
        enabled = pickups.get_meta(db,"enabled") == "1"
        status = pickups.get_meta(db,"status")
        checked = pickups.get_meta(db,"checked")
        filters = (stage,stage,kind,kind)
        where = " WHERE (?='' OR stage=?) AND (?='' OR kind=?)"
        counts = db.execute("SELECT COUNT(*) FROM leads"+where,filters).fetchone()[0]
        rows = db.execute("""SELECT * FROM leads"""+where+
          """ ORDER BY CASE WHEN stage IN ('new','reviewed') THEN 0 ELSE 1 END,
              CASE WHEN proceeds IS NOT NULL AND costs IS NOT NULL THEN 0 ELSE 1 END,
              (proceeds-costs) DESC, added DESC, key LIMIT 40 OFFSET ?""",
          (*filters,(page-1)*40)).fetchall()
    return render_template_string(PAGE, css=EL_GRANDE_CSS,
        shell=shell_open("acquisitions","Scrap & Cleanout Scanner","A local queue for pickup and cleanout leads."),
        close=shell_close(), enabled=enabled,status=status,checked=checked,error=error,states=pickups.STATES,
        kinds=pickups.KINDS,rows=rows,stage=stage,kind=kind,page=page,counts=counts
        ), 400 if error else 200, {"Cache-Control":"no-store","Referrer-Policy":"no-referrer"}
