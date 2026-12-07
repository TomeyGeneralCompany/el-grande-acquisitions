"""Read-only funding discovery and deterministic, local deal screening."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
import math
import re

import httpx

PURPOSES = {
    "acquire": "Buy an operating business", "property": "Owner-occupied commercial real estate",
    "equipment": "Equipment", "working": "Working capital", "storefront": "Storefront improvements",
    "energy": "Energy efficiency / renewable energy", "research": "Research and development",
}
TOPICS = {
    "business": "small business", "rural": "rural business", "storefront": "economic development",
    "energy": "energy efficiency", "research": "small business innovation research",
    "agriculture": "value added agriculture",
}
FIELDS = {
    "price": ("Purchase price / total project cost", 1000000000),
    "valuation": ("Estimated business value", 1000000000),
    "cash": ("Cash down / available project cash", 1000000000),
    "seller": ("Seller financing (not counted as cash equity)", 1000000000),
    "collateral": ("Estimated collateral equity after liens", 1000000000),
    "revenue": ("Annual gross revenue", 1000000000),
    "months": ("Months operating", 1200),
    "credit": ("Estimated personal credit score", 850),
    "min_credit": ("Lender's quoted minimum credit score", 850),
    "min_cash_pct": ("Lender's quoted cash-down minimum (%)", 100),
    "min_collateral": ("Lender's quoted minimum collateral equity", 1000000000),
}
MONEY = {"price", "valuation", "cash", "seller", "collateral", "revenue", "min_collateral"}
DEAL_DOCS = "Purchase agreement or LOI, buyer and target financials, debt schedule, sources and uses, and proposed seller-note terms."
LENDER_DOCS = "Business and personal financials, use of funds, and collateral and existing liens, as requested by the lender."


def program(name, kind, url, purposes, notes, docs, *, state=None, county=None, cap=None, rural=False):
    return dict(name=name, kind=kind, url=url, purposes=purposes.split(), notes=notes,
                docs=docs, state=state, county=county, cap=cap, rural=rural)


PROGRAMS = [
    program("SBA 7(a)", "loan", "https://www.sba.gov/loans/7a-loans/",
            "acquire property equipment working", "Permits changes of ownership. Ask the lender about required equity, any allowed treatment of a seller note, credit, and repayment capacity.", DEAL_DOCS, cap=5000000),
    program("SBA 504", "loan", "https://www.sba.gov/loans/504-loans/",
            "property equipment", "For eligible major fixed assets, not goodwill, working capital, or inventory. Confirm the asset and occupancy requirements with a Certified Development Company.", LENDER_DOCS),
    program("SBA Microloan", "loan", "https://www.sba.gov/loans/microloans/",
            "working equipment", "The intermediary sets credit requirements. Not for purchasing real estate or paying existing debt.", LENDER_DOCS, cap=50000),
    program("USDA Business & Industry Loan Guarantees", "loan",
            "https://www.rd.usda.gov/programs-services/business-programs/business-and-industry-guaranteed-loan",
            "acquire property equipment working", "Participating lenders finance eligible rural projects; acquisitions are subject to program requirements including rural employment impact.",
            DEAL_DOCS + " Verify the project address on USDA's eligibility map and document jobs created or retained.", rural=True),
    program("MEDC Access to Capital / SSBCI", "loan", "https://www.michiganbusiness.org/services/access-capital/",
            "property equipment working", "Credit support through participating lenders, not a cash grant. Confirm the eligible use and program-specific restrictions; do not assume it can finance goodwill or be stacked with another guarantee.",
            LENDER_DOCS + " Identify the participating lender and its proposed financing structure.", state="MI"),
    program("Manistee County Revolving Loan Fund", "loan", "https://www.venturenorthfunding.org/s/Manistee-DDA-Fund-2025.pdf",
            "", "Local gap-financing lead. Confirm current availability, eligible use, project location, amount, and whether acquisitions are allowed with the fund manager.",
            LENDER_DOCS + " Identify the primary financing and the remaining funding gap.", state="MI", county="manistee"),
    program("MEDC Match on Main / Manistee DDA", "grant", "https://manisteedowntown.com/loans-incentives-grants/",
            "storefront", "Reimbursement for approved project costs, not upfront purchase money. A local organization applies; confirm district boundaries, current application window, and eligible costs.",
            "Local application, project budget and bids, proof of funds to pay costs before reimbursement, and documented eligible spending.", state="MI", county="manistee"),
    program("MEDC Match on Main (Michigan)", "grant", "https://www.miplace.org/small-business/match-on-main/",
            "storefront", "Reimbursement program via participating communities. Confirm application window and eligible expenses before committing to costs.",
            "Local business worksheet, site and budget, project quotes, proof of funds, and eligible expense documentation.", state="MI"),
    program("MEDC MiGROW", "grant", "https://www.michiganbusiness.org/services/migrow/",
            "", "Performance-based economic development lead, not a general acquisition grant. Verify project type and job or investment requirements with MEDC.",
            "Project location, investment, timeline, jobs and wages, and why the incentive affects the project.", state="MI"),
]


def inputs(form):
    purpose = form.get("purpose", "acquire")
    topic = form.get("topic", "business")
    kind = form.get("kind", "all")
    rural = form.get("rural", "")
    if purpose not in PURPOSES or topic not in TOPICS or kind not in {"all", "loan", "grant"} or rural not in {"", "yes", "no"}:
        raise ValueError("Choose valid search filters.")
    state = form.get("state", "MI").strip().upper()
    county = form.get("county", "Manistee").strip().removesuffix(" County")
    if state and not re.fullmatch("[A-Z]{2}", state):
        raise ValueError("Use the two-letter project state code.")
    if county and not re.fullmatch(r"[A-Za-z .'-]{1,55}", county):
        raise ValueError("Enter a county name, not a street address.")
    p = dict(purpose=purpose, topic=topic, kind=kind, rural=rural, state=state, county=county)
    for key, (label, limit) in FIELDS.items():
        raw = form.get(key, "").strip()
        p[key] = None
        if not raw:
            continue
        try:
            v = Decimal(raw)
            if not re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,2})?", raw):
                raise ValueError()
            if not 0 <= v <= limit or (key in {"credit", "min_credit"} and v < 300):
                raise ValueError()
            if key not in MONEY | {"min_cash_pct"} and v != v.to_integral_value():
                raise ValueError()
            p[key] = v
        except (InvalidOperation, ValueError):
            raise ValueError(f"Enter a valid number for {label}.") from None
    if p["price"] == 0:
        raise ValueError("Project cost must be greater than zero when provided.")
    if p["price"] is not None and (p["cash"] or 0) + (p["seller"] or 0) > p["price"]:
        raise ValueError("Cash down and seller financing cannot exceed the project cost.")
    return p


def deal(p):
    price, cash, seller = p["price"], p["cash"], p["seller"]
    pct = cash / price * 100 if price is not None and cash is not None else None
    gap = price - cash - (seller or 0) if price is not None and cash is not None else None
    value = p["valuation"]
    return dict(gap=gap, cash_pct=pct, value_gap=(price - value if price is not None and value is not None else None))


def quoted_checks(p):
    d = deal(p)
    items = []
    for label, actual, minimum in (
        ("Credit", p["credit"], p["min_credit"]),
        ("Cash down", d["cash_pct"], p["min_cash_pct"]),
        ("Collateral equity", p["collateral"], p["min_collateral"]),
    ):
        if minimum is not None:
            outcome = "missing input" if actual is None else "meets entered minimum" if actual >= minimum else "below entered minimum"
            items.append(f"{label}: {outcome}")
    return items


def catalog(p):
    rows = []
    gap = deal(p)["gap"]
    for entry in PROGRAMS:
        if p["kind"] not in {"all", entry["kind"]}:
            continue
        if entry["state"] and p["state"] and p["state"] != entry["state"]:
            continue
        if entry["county"] and p["county"] and p["county"].casefold() != entry["county"]:
            continue
        reasons = []
        if entry["purposes"] and p["purpose"] not in entry["purposes"]:
            fit = "Outside stated use"
            reasons.append("Use this only for a separate eligible project, not for the selected use.")
        else:
            fit = "Potential fit" if entry["purposes"] else "Confirm eligible use"
        if entry["rural"] and p["rural"] != "yes":
            fit = "Outside stated area" if p["rural"] == "no" else "Verify geography"
            reasons.append("An eligible rural project address is required.")
        if (entry["state"] and not p["state"]) or (entry["county"] and not p["county"]):
            reasons.append("Verify project location.")
            if fit == "Potential fit":
                fit = "Verify geography"
        if entry["cap"] and gap is not None and gap > entry["cap"]:
            reasons.append(f"The remaining gap exceeds the published ${entry['cap']:,} program limit; this cannot cover it alone.")
        rows.append(dict(entry, fit=fit, reasons=reasons, status="Program guide; verify availability"))
    order = {"Potential fit": 0, "Confirm eligible use": 1, "Verify geography": 2}
    return sorted(rows, key=lambda row: order.get(row["fit"], 3))


class PlainText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)


def plain(value, limit=1400):
    parser = PlainText()
    parser.feed(str(value or "")[:limit * 3])
    return " ".join(" ".join(parser.parts).split())[:limit]


API = "https://api.grants.gov/v1/api/"
PAGE_SIZE = 12


def api_call(client, endpoint, payload):
    with client.stream("POST", API + endpoint, json=payload) as response:
        response.raise_for_status()
        raw = bytearray()
        for chunk in response.iter_bytes(chunk_size=16384):
            raw.extend(chunk)
            if len(raw) > 4 * 1024 * 1024:
                raise ValueError("Oversized Grants.gov response")
    import json
    body = json.loads(raw)
    if not isinstance(body, dict) or body.get("errorcode") != 0 or not isinstance(body.get("data"), dict):
        raise ValueError("Unexpected Grants.gov response")
    return body["data"]


def detail(client, hit):
    oid = int(hit["id"])
    row = dict(name=plain(hit.get("title"), 260), kind="grant", fit="Review announcement",
               url=f"https://www.grants.gov/search-results-detail/{oid}", deadline=plain(hit.get("closeDate"), 100),
               agency=plain(hit.get("agencyName"), 180), status=plain(hit.get("oppStatus"), 40),
               notes="", docs="Read the full announcement for eligible activities, application documents and registrations.")
    try:
        data = api_call(client, "fetchOpportunity", {"opportunityId": oid})
        info = data.get("synopsis") or data.get("forecast") or {}
        types = [plain(item.get("description"), 140) for item in (info.get("applicantTypes") or []) if isinstance(item, dict)]
        restriction = plain(info.get("applicantEligibilityDesc") or info.get("additionalEligibilityInfo"), 900)
        row.update(notes=plain(info.get("synopsisDesc") or info.get("forecastDesc")),
                   eligibility="; ".join(filter(None, [", ".join(types), restriction])),
                   match=("Required" if info.get("costSharing") is True else
                          "Not marked required in synopsis" if info.get("costSharing") is False else "Not published in synopsis"),
                   award=plain(info.get("awardCeilingFormatted") or info.get("awardCeiling"), 80))
    except (httpx.HTTPError, ValueError, TypeError, AttributeError):
        row["notes"] = "Live detail unavailable; open the official announcement for requirements."
    return row


def federal(topic, page=1):
    # Send only a fixed public topic and public result pagination, never the local profile.
    with httpx.Client(timeout=5.0, follow_redirects=False) as client:
        data = api_call(client, "search2", dict(keyword=TOPICS[topic], rows=PAGE_SIZE,
                        startRecordNum=(page - 1) * PAGE_SIZE, eligibilities="22|23|99",
                        oppStatuses="posted|forecasted", fundingInstruments="G"))
        hits = data.get("oppHits")
        if not isinstance(hits, list):
            raise ValueError("Missing Grants.gov result list")
        hits = [hit for hit in hits[:PAGE_SIZE] if isinstance(hit, dict) and re.fullmatch(r"[0-9]{1,12}", str(hit.get("id")))]
        total = int(data.get("hitCount") or 0)
        with ThreadPoolExecutor(max_workers=6) as pool:
            rows = list(pool.map(lambda hit: detail(client, hit), hits))
    return dict(rows=rows, pages=min(100, math.ceil(total / PAGE_SIZE)), total=total,
                checked=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"))
