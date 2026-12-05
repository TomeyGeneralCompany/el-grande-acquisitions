"""One-click Letter of Intent (LOI) & Buyer Profile PDF generator for Tomey General Company LLC."""

from __future__ import annotations

from datetime import datetime
import io
import os
from pathlib import Path
import re
from typing import Any

from acquisitions import underwriter
from config import EXPORTS_DIR, OUTREACH_IDENTITY


def _buyer_identity() -> dict[str, str]:
    return {
        "name": os.environ.get("OUTREACH_FROM_NAME", "").strip() or OUTREACH_IDENTITY.get("from_name") or "Isaiah Tomey",
        "title": os.environ.get("OUTREACH_TITLE", "").strip() or OUTREACH_IDENTITY.get("title") or "Owner / Managing Member",
        "company": os.environ.get("OUTREACH_BUSINESS_NAME", "").strip() or OUTREACH_IDENTITY.get("business_name") or "Tomey General Company LLC",
        "phone": os.environ.get("OUTREACH_PHONE", "").strip() or OUTREACH_IDENTITY.get("phone") or "",
        "email": os.environ.get("OUTREACH_CONTACT_EMAIL", "").strip() or os.environ.get("SMTP_EMAIL", "").strip() or OUTREACH_IDENTITY.get("email") or "",
        "website": os.environ.get("OUTREACH_WEBSITE", "").strip() or OUTREACH_IDENTITY.get("website") or "",
        "regions": os.environ.get("ACQ_REGIONS", "Michigan, Midwest").strip() or "Michigan, Midwest",
    }


def _money(val: int | float | None) -> str:
    if not val:
        return "To Be Confirmed"
    return f"${int(round(val)):,}"


def _pdf_safe(text: str) -> str:
    """Sanitize scraped titles/notes so ReportLab Helvetica never renders boxes on emojis or non-WinAnsi glyphs."""
    s = str(text or "")
    for a, b in (("—", " - "), ("–", "-"), ("‘", "'"), ("’", "'"), ("“", '"'), ("”", '"'), ("…", "..."), ("•", "*")):
        s = s.replace(a, b)
    return s.encode("latin-1", errors="ignore").decode("latin-1")


def _wrap_lines(text: str, max_chars: int = 88) -> list[str]:
    out: list[str] = []
    for para in _pdf_safe(text).splitlines():
        words = para.split()
        if not words:
            out.append("")
            continue
        cur = words[0]
        for w in words[1:]:
            if len(cur) + 1 + len(w) <= max_chars:
                cur += " " + w
            else:
                out.append(cur)
                cur = w
        out.append(cur)
    return out


def _render_pdf_bytes(title: str, subtitle: str, sections: list[tuple[str, list[str]]], footer_note: str) -> bytes:
    """Render an executive-grade black/teal/white PDF using ReportLab."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import letter
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=letter)
    w, h = letter

    def _draw_header() -> float:
        c.setFillColorRGB(0, 0, 0)
        c.rect(0, h - 84, w, 84, stroke=0, fill=1)
        c.setFillColorRGB(0, 0.77, 0.75)  # #00c4bf teal accent bar
        c.rect(0, h - 89, w, 5, stroke=0, fill=1)
        c.setFillColor(colors.white)
        c.setFont("Helvetica-Bold", 17)
        c.drawString(48, h - 42, _pdf_safe(title))
        c.setFont("Helvetica", 10)
        c.drawString(48, h - 62, _pdf_safe(subtitle))
        return h - 114

    y = _draw_header()
    c.setFillColor(colors.black)

    for heading, body_lines in sections:
        if y < 120:
            c.showPage()
            y = _draw_header()
        c.setFillColorRGB(0, 0.52, 0.50)
        c.setFont("Helvetica-Bold", 11)
        c.drawString(48, y, _pdf_safe(heading))
        y -= 5
        c.setStrokeColorRGB(0, 0.77, 0.75)
        c.setLineWidth(0.8)
        c.line(48, y, w - 48, y)
        y -= 15
        c.setFillColor(colors.black)
        c.setFont("Helvetica", 9.6)
        for raw_line in body_lines:
            for line in _wrap_lines(raw_line, max_chars=92):
                if y < 74:
                    c.showPage()
                    y = _draw_header()
                    c.setFillColor(colors.black)
                    c.setFont("Helvetica", 9.6)
                if line == "":
                    y -= 6
                else:
                    c.drawString(52, y, line)
                    y -= 13
        y -= 10

    # Footer
    c.setFillColorRGB(0.35, 0.35, 0.35)
    c.setFont("Helvetica", 8)
    c.drawString(48, 36, footer_note)
    c.drawRightString(w - 48, 36, f"Generated {datetime.now().strftime('%Y-%m-%d')} — El Grande Acquisitions")
    c.save()
    return buf.getvalue()


def generate_loi_pdf(
    deal: dict[str, Any],
    *,
    down_pct: float = 0.0,
    rate_pct: float | None = None,
    term_years: int | None = None,
    due_diligence_days: int = 30,
    closing_days: int = 45,
    save_copy: bool = True,
) -> tuple[bytes, str, Path | None]:
    """Generate a ready-to-sign Non-Binding Letter of Intent (LOI) PDF for a zero-down seller-financed acquisition."""
    buyer = _buyer_identity()
    uw = underwriter.underwrite_deal(deal, annual_rate_pct=rate_pct, term_years=term_years, down_pct=down_pct)
    today = datetime.now().strftime("%B %d, %Y")
    deal_title = str(deal.get("title") or "Target Business / Property").strip()
    location = str(deal.get("location") or "United States").strip()
    asset_label = "Commercial / Investment Real Estate" if deal.get("asset_type") == "real_estate" else "Operating Business & Assets"
    price_str = _money(uw["asking_price_num"]) if uw["asking_price_num"] else (str(deal.get("asking_price") or "Mutually Agreed Price"))
    down_amt = int(round((uw["asking_price_num"] or 0) * (down_pct / 100.0)))
    note_amt = max(0, (uw["asking_price_num"] or 0) - down_amt)
    pmt_str = _money(uw["monthly_payment"]) if uw["monthly_payment"] else "Amortized per final note"

    sections = [
        ("1. PARTIES & TARGET ACQUISITION", [
            f"Date: {today}",
            f"Buyer: {buyer['company']} (or its designated acquisition subsidiary LLC), represented by {buyer['name']}, {buyer['title']}",
            f"Seller / Broker Contact: {deal.get('broker_name') or 'Listing Broker / Seller'} | {deal.get('broker_email') or '—'} | {deal.get('broker_phone') or '—'}",
            f"Target Opportunity: {deal_title}",
            f"Asset Category & Location: {asset_label} — {location}",
            f"Listing Reference: {deal.get('listing_url') or 'Direct Broker / Off-Market Submission'}",
        ]),
        ("2. PROPOSED PURCHASE PRICE & ZERO-DOWN SELLER FINANCING STRUCTURE", [
            f"Proposed Purchase Price: {price_str} (subject to verification of P&L, tax returns, rent roll, and asset schedule).",
            f"Cash Down Payment at Closing: {_money(down_amt) if down_amt > 0 else '$0 (0% Down — 100% Seller-Financed Acquisition)'}.",
            f"Seller-Carry Promissory Note: {_money(note_amt) if note_amt else price_str} amortized over {uw['term_years']} years at {uw['rate_pct']:.2f}% fixed annual interest.",
            f"Estimated Monthly Seller-Note Payment: {pmt_str}/month (paid directly to Seller; no prepayment penalty).",
            "Collateral & Security: Promissory note secured strictly by the acquired business assets / property (non-recourse to Buyer's unrelated parent or sibling entities).",
        ]),
        ("3. DUE DILIGENCE, TRANSITION & CLOSING TIMELINE", [
            f"Due Diligence Period: {int(due_diligence_days)} calendar days following execution of this LOI and delivery of requested financials (2–3 years tax returns/P&L, trailing 12-month statements, leases/rent roll, equipment list, and active customer/vendor agreements).",
            f"Target Closing Date: Within {int(closing_days)} calendar days of LOI execution, or earlier upon mutual agreement.",
            "Seller Transition Support: Seller agrees to provide up to 30 days of reasonable transition and training assistance post-closing at no additional cost to ensure smooth handoff of operations and customer relationships.",
            "Exclusivity & Confidentiality: Upon signing, Seller agrees not to shop or accept competing offers during the Due Diligence Period, and Buyer agrees to maintain strict confidentiality over all non-public records.",
        ]),
        ("4. NON-BINDING NATURE", [
            "Except for the Confidentiality and Exclusivity provisions above, this Letter of Intent is a non-binding expression of mutual interest intended to serve as the basis for a definitive Asset Purchase Agreement (or Real Estate Purchase & Land Contract / Promissory Note) drafted by closing counsel.",
        ]),
        ("5. ACKNOWLEDGED & AGREED", [
            f"BUYER: {buyer['company']}                                   SELLER / AUTHORIZED REPRESENTATIVE:",
            "",
            "Signature: ____________________________________        Signature: ____________________________________",
            f"Name/Title: {buyer['name']}, {buyer['title']}              Name/Title: ___________________________________",
            f"Contact: {buyer['phone']} | {buyer['email']}               Date: _________________________________________",
        ]),
    ]

    pdf_bytes = _render_pdf_bytes(
        "LETTER OF INTENT — SELLER-FINANCED ACQUISITION",
        f"{buyer['company']}  |  Zero-Down / Owner-Carry Acquisition Proposal",
        sections,
        "Non-binding Letter of Intent template — review final terms with licensed closing counsel prior to binding closing.",
    )

    slug = re.sub(r"[^a-z0-9]+", "-", deal_title.lower()).strip("-")[:42] or "opportunity"
    filename = f"LOI-{deal.get('id', 'draft')}-{slug}.pdf"
    saved_path: Path | None = None
    if save_copy:
        out_dir = EXPORTS_DIR / "acquisitions"
        out_dir.mkdir(parents=True, exist_ok=True)
        saved_path = out_dir / filename
        saved_path.write_bytes(pdf_bytes)
    return pdf_bytes, filename, saved_path


def generate_buyer_profile_pdf(*, save_copy: bool = True) -> tuple[bytes, str, Path | None]:
    """Generate a clean Tomey General Company LLC Buyer Profile & Acquisition Criteria PDF."""
    buyer = _buyer_identity()
    max_price = os.environ.get("ACQ_MAX_PRICE", "").strip()
    max_price_str = _money(underwriter.parse_money(max_price)) if max_price else "Flexible (evaluated by DSCR & cash flow)"
    focus = os.environ.get("ACQ_ASSET_FOCUS", "both").strip().lower()
    focus_label = {
        "business": "Established Cash-Flowing Small & Mid-Size Operating Businesses",
        "real_estate": "Commercial, Multifamily, Self-Storage & Income-Producing Real Estate",
    }.get(focus, "Cash-Flowing Operating Businesses & Income-Producing Real Estate")

    sections = [
        ("BUYER ENTITY & PRINCIPAL", [
            f"Acquiring Holding Company: {buyer['company']}",
            f"Principal / Managing Member: {buyer['name']} ({buyer['title']})",
            f"Direct Phone: {buyer['phone'] or 'Provided upon request'}",
            f"Direct Email: {buyer['email'] or '—'}",
            f"Website: {buyer['website'] or '—'}",
        ]),
        ("TARGET ACQUISITION CRITERIA", [
            f"Target Asset Classes: {focus_label}",
            f"Preferred Geography: {buyer['regions']}",
            f"Target Asking Price Range: Up to {max_price_str}",
            "Preferred Transaction Structure: Zero-down / 100% seller financing, owner carryback promissory notes, land contracts, assumable financing, or creative seller-carry structures that provide the seller dependable monthly income and potential tax deferral benefits.",
        ]),
        ("WHY SELLERS & BROKERS WORK WITH US", [
            "- Direct decision-maker: no outside investment committees or multi-month bank underwriting delays.",
            "- Long-term holding company mindset: we preserve local jobs, business reputation, and customer continuity.",
            "- Straightforward communication: fast NDA turnaround, clear yes/no decisions, and clean closing execution.",
        ]),
    ]

    pdf_bytes = _render_pdf_bytes(
        f"BUYER PROFILE — {buyer['company'].upper()}",
        "Direct Principal Buyer  |  Seller-Financed Business & Real Estate Acquisitions",
        sections,
        f"{buyer['company']} — Confidential Buyer Profile & Acquisition Criteria",
    )
    filename = "Tomey-General-Company-Buyer-Profile.pdf"
    saved_path: Path | None = None
    if save_copy:
        out_dir = EXPORTS_DIR / "acquisitions"
        out_dir.mkdir(parents=True, exist_ok=True)
        saved_path = out_dir / filename
        saved_path.write_bytes(pdf_bytes)
    return pdf_bytes, filename, saved_path
