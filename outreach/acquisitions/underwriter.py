"""Zero-down seller-financing cash-flow underwriter & Subsidiary Fold-In vs. Standalone advisor."""

from __future__ import annotations

import os
import re
from typing import Any


def parse_money(raw: Any) -> int | None:
    """Parse dollar amounts like '$450,000', '$125k', '$1.4M', or numeric values into USD integer."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        val = int(round(raw))
        return val if val > 0 else None
    s = str(raw).strip().lower().replace("$", "").replace(",", "").strip()
    if not s:
        return None
    m = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*([mk])?\b", s)
    if not m:
        return None
    num = float(m.group(1))
    suffix = m.group(2) or ""
    if suffix == "m":
        num *= 1_000_000
    elif suffix == "k":
        num *= 1_000
    val = int(round(num))
    return val if val > 0 else None


def monthly_amortized_payment(principal: float, annual_rate_pct: float, term_years: int) -> float:
    """Standard fixed-rate monthly debt service payment."""
    if principal <= 0 or term_years <= 0:
        return 0.0
    n = int(term_years) * 12
    r = (float(annual_rate_pct) / 100.0) / 12.0
    if r <= 0:
        return principal / n
    factor = (1.0 + r) ** n
    return principal * (r * factor) / (factor - 1.0)


def underwrite_deal(
    deal: dict[str, Any],
    *,
    annual_rate_pct: float | None = None,
    term_years: int | None = None,
    down_pct: float = 0.0,
) -> dict[str, Any]:
    """Underwrite a listing assuming zero-down (or custom down %) seller financing.

    Returns asking_price_num, cash_flow_num (annual), monthly_payment, monthly_cash_flow,
    monthly_net, dscr, cash_flow_positive, verdict, and 5/7/10-year payment schedule.
    """
    rate = float(annual_rate_pct if annual_rate_pct is not None else (os.environ.get("ACQ_NOTE_RATE_PCT", "7.0") or "7.0"))
    years = int(term_years if term_years is not None else (os.environ.get("ACQ_NOTE_YEARS", "10") or "10"))
    rate = max(0.0, min(25.0, rate))
    years = max(1, min(30, years))

    price = deal.get("asking_price_num") or parse_money(deal.get("asking_price"))
    cf_annual = deal.get("cash_flow_num") or parse_money(deal.get("cash_flow"))
    # If cash flow looks like a monthly figure (explicit /mo or < $8,000 on a >$100k deal), annualize
    cf_raw_str = str(deal.get("cash_flow") or "").lower()
    if cf_annual and ("/mo" in cf_raw_str or "month" in cf_raw_str):
        cf_annual *= 12

    if not price:
        return {
            "asking_price_num": None,
            "cash_flow_num": cf_annual,
            "financed_amount": 0,
            "rate_pct": rate,
            "term_years": years,
            "monthly_payment": 0,
            "monthly_cash_flow": int(round(cf_annual / 12.0)) if cf_annual else 0,
            "monthly_net": 0,
            "dscr": 0.0,
            "cash_flow_positive": False,
            "verdict": "NEEDS_FINANCIALS",
            "schedules": {},
        }

    financed = max(0.0, float(price) * (1.0 - max(0.0, min(0.95, float(down_pct))) / 100.0))
    pmt = monthly_amortized_payment(financed, rate, years)
    schedules = {
        f"{yr}yr": int(round(monthly_amortized_payment(financed, rate, yr)))
        for yr in (5, 7, 10)
    }

    if not cf_annual:
        return {
            "asking_price_num": int(price),
            "cash_flow_num": None,
            "financed_amount": int(round(financed)),
            "rate_pct": rate,
            "term_years": years,
            "monthly_payment": int(round(pmt)),
            "monthly_cash_flow": 0,
            "monthly_net": 0,
            "dscr": 0.0,
            "cash_flow_positive": False,
            "verdict": "NEEDS_FINANCIALS",
            "schedules": schedules,
        }

    monthly_cf = cf_annual / 12.0
    monthly_net = monthly_cf - pmt
    annual_debt = pmt * 12.0
    dscr = round(cf_annual / annual_debt, 2) if annual_debt > 0 else 0.0

    if dscr >= 1.25 and monthly_net > 0:
        verdict = "CASH_FLOW_POSITIVE"
        positive = True
    elif dscr >= 1.0 and monthly_net >= 0:
        verdict = "MARGINAL"
        positive = False
    else:
        verdict = "OVERPRICED"
        positive = False

    return {
        "asking_price_num": int(price),
        "cash_flow_num": int(cf_annual),
        "financed_amount": int(round(financed)),
        "rate_pct": rate,
        "term_years": years,
        "monthly_payment": int(round(pmt)),
        "monthly_cash_flow": int(round(monthly_cf)),
        "monthly_net": int(round(monthly_net)),
        "dscr": dscr,
        "cash_flow_positive": positive,
        "verdict": verdict,
        "schedules": schedules,
    }


def _tokenize_industry(text: str) -> set[str]:
    stop = {"the", "and", "for", "with", "sale", "business", "llc", "inc", "company", "services", "service", "seller", "financing"}
    words = re.findall(r"[a-z]{3,}", str(text or "").lower())
    return {w for w in words if w not in stop}


def analyze_structure(deal: dict[str, Any], subsidiaries: list[dict[str, Any]]) -> dict[str, Any]:
    """Compare folding a target acquisition into an existing subsidiary vs. running it as a standalone LLC."""
    deal_blob = " ".join(
        str(deal.get(k) or "") for k in ("title", "asset_type", "terms_note", "excerpt")
    )
    deal_tokens = _tokenize_industry(deal_blob)
    is_real_estate = str(deal.get("asset_type") or "") == "real_estate"
    price = deal.get("asking_price_num") or parse_money(deal.get("asking_price")) or 0

    best_match = None
    best_overlap = 0
    for sub in subsidiaries:
        if str(sub.get("status") or "active").lower() != "active":
            continue
        sub_tokens = _tokenize_industry(f"{sub.get('name', '')} {sub.get('industry', '')} {sub.get('notes', '')}")
        overlap = len(deal_tokens & sub_tokens)
        if overlap > best_overlap:
            best_overlap = overlap
            best_match = sub

    # Real estate or high-liability / >$350k deals generally benefit from standalone LLC ring-fencing
    if is_real_estate:
        recommendation = "RUN_STANDALONE"
        headline = "Run as Standalone Property LLC (Hold under Tomey General Company)"
        matched_name = best_match["name"] if best_match else ""
    elif best_match and best_overlap >= 1 and (price == 0 or price <= 500_000):
        sub_net = int(best_match.get("monthly_revenue") or 0) - int(best_match.get("monthly_expenses") or 0)
        sub_auto = int(best_match.get("autonomy_score") or 5)
        if sub_net >= 0 and sub_auto >= 6:
            recommendation = "FOLD_INTO_SUBSIDIARY"
            headline = f"Fold into {best_match['name']} (Synergy Match)"
            matched_name = best_match["name"]
        else:
            recommendation = "RUN_STANDALONE"
            headline = f"Keep Standalone until {best_match['name']} hits higher autonomy/profit"
            matched_name = best_match["name"]
    else:
        recommendation = "RUN_STANDALONE"
        headline = "Run as Standalone Operating Subsidiary LLC"
        matched_name = best_match["name"] if best_match else ""

    fold_pros = [
        f"Share existing crew, equipment, insurance & back-office with {matched_name or 'an operating subsidiary'} immediately.",
        "Faster cross-selling to existing customers and lower duplicate overhead/accounting fees.",
        "Existing subsidiary manager can absorb day-to-day ops so you stay hands-off.",
    ]
    fold_cons = [
        "Exposes the existing subsidiary's cash reserves and assets to the new deal's liabilities and seller note.",
        "Harder to spin off or sell the acquired business cleanly later without untangling books.",
    ]
    standalone_pros = [
        "Strict liability ring-fencing: seller note & lawsuits stay isolated from Tomey General Company and sibling LLCs.",
        "Clean standalone P&L makes future refinancing, SBA buyout, or resale effortless.",
        "Easy to install an independent general manager paid on store-level profit share.",
    ]
    standalone_cons = [
        "Requires separate EIN, bank account, bookkeeping ledger, and initial manager/operator setup.",
        "Less immediate cost-sharing on shared vehicles, software, or administrative overhead.",
    ]

    return {
        "recommendation": recommendation,
        "headline": headline,
        "matched_subsidiary": matched_name,
        "fold_pros": fold_pros,
        "fold_cons": fold_cons,
        "standalone_pros": standalone_pros,
        "standalone_cons": standalone_cons,
    }
