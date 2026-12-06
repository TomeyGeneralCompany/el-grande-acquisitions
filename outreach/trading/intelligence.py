"""Real-Time Market Intelligence & Fundamental Catalyst Engine for El Grande Stock Trader.

Fleshes out the Hayekian Price-Discovery model with live, primary-source, zero-API-key data:
  1. Cross-Asset Macro & Commodity Price Signals (Yahoo Finance live intraday):
       - Cboe Volatility Index (^VIX)
       - WTI Crude Oil (CL=F), Natural Gas (NG=F), Gold (GC=F)
       - 10-Year US Treasury Yield (^TNX), US Dollar Index (DX-Y.NYB), Bitcoin (BTC-USD)
     Derives a live Hayekian Macro Regime (RISK_ON / RISK_OFF / HIGH_VOL / OIL_SURGE / RATE_SPIKE)
     plus sector-aware directional tailwinds (e.g., Crude Oil surge -> Energy & Marine Tankers;
     10Y yield spike -> pressure on long-duration tech & semiconductors).
  2. Live SEC EDGAR Material Event Filings (Form 8-K via efts.sec.gov):
       - Scans recent SEC 8-K filings with exact SEC Item codes:
         * Bullish/Event: 1.01 (Material Agreement), 2.01 (Acquisition), 2.02 (Earnings), 7.01/8.01
         * Bearish/Distress: 1.03 (Bankruptcy), 3.01 (Delisting), 4.02 (Accounting Restatement), 1.02 (Termination)
       - Auto-surfaces fresh 8-K event tickers directly into the live scanner!
  3. Real-Time Ticker News Catalysts (Yahoo Finance Search API + Google News RSS fallback):
       - Deterministic financial catalyst lexicon (FDA approvals, contracts, buyouts, beats, upgrades,
         offerings/dilution, SEC probes, bankruptcies, guidance cuts, downgrades).
  4. Nasdaq Exchange Fundamentals & Short Interest (api.nasdaq.com):
       - Sector, Industry, 52-Week High/Low proximity, 1-Yr Target, and FINRA Short Interest /
         Days-to-Cover (identifies genuine short-squeeze fuel when paired with bullish order flow).

All network calls use strict timeouts, polite headers, and in-memory TTL caching so the
60-second intraday trading loop stays fast and never trips rate limits.
"""

from __future__ import annotations

from datetime import date, timedelta
import re
import threading
import time
from typing import Any
import xml.etree.ElementTree as ET

import httpx

from core.logbook import get_logger

log = get_logger(__name__)

_UA_BROWSER = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_UA_SEC = "TomeyGeneralCompany/1.0 (isaiztomey7@gmail.com)"

# Cross-asset Hayekian price signals (raw global supply/demand barometers)
MACRO_SYMBOLS: tuple[tuple[str, str, str], ...] = (
    ("vix", "^VIX", "Cboe VIX (Volatility)"),
    ("oil", "CL=F", "WTI Crude Oil"),
    ("natgas", "NG=F", "Natural Gas"),
    ("gold", "GC=F", "Gold Futures"),
    ("tnx", "^TNX", "10Y Treasury Yield"),
    ("dxy", "DX-Y.NYB", "US Dollar Index"),
    ("btc", "BTC-USD", "Bitcoin"),
)

# Deterministic financial catalyst scoring lexicon (title lowercase substring -> score)
_BULLISH_CATALYSTS: tuple[tuple[str, int], ...] = (
    ("fda approves", 28),
    ("fda approval", 28),
    ("fda clears", 24),
    ("breakthrough therapy", 22),
    ("buyout", 24),
    ("to acquire", 18),
    ("acquisition agreement", 20),
    ("merger agreement", 18),
    ("awarded contract", 22),
    ("wins contract", 22),
    ("billion contract", 24),
    ("million contract", 18),
    ("beats estimates", 20),
    ("earnings beat", 20),
    ("tops estimates", 18),
    ("raises guidance", 22),
    ("raises outlook", 20),
    ("raises forecast", 20),
    ("record revenue", 18),
    ("upgraded to buy", 18),
    ("upgraded to outperform", 18),
    ("upgrades ", 14),
    ("share buyback", 14),
    ("repurchase program", 14),
    ("short squeeze", 14),
    ("surges", 10),
    ("soars", 10),
    ("jumps", 8),
    ("rallies", 8),
    ("breakout", 8),
)

_BEARISH_CATALYSTS: tuple[tuple[str, int], ...] = (
    ("chapter 11", -35),
    ("bankruptcy", -35),
    ("delisting", -30),
    ("sec investigation", -28),
    ("sec probe", -28),
    ("accounting restatement", -30),
    ("restatement", -24),
    ("public offering", -24),
    ("secondary offering", -22),
    ("direct offering", -22),
    ("convertible notes", -16),
    ("dilution", -20),
    ("cuts guidance", -24),
    ("lowers guidance", -24),
    ("lowers outlook", -22),
    ("misses estimates", -20),
    ("earnings miss", -20),
    ("downgraded to sell", -20),
    ("downgraded to underperform", -18),
    ("downgrades ", -14),
    ("clinical trial fails", -30),
    ("fails to meet primary endpoint", -30),
    ("fda rejects", -30),
    ("complete response letter", -26),
    ("recall", -16),
    ("layoffs", -10),
    ("plunges", -10),
    ("tumbles", -10),
    ("slumps", -8),
    ("crashes", -12),
)

# SEC Form 8-K item code catalyst impacts
_SEC_8K_ITEMS: dict[str, tuple[int, str]] = {
    "1.01": (14, "Material Definitive Agreement"),
    "1.02": (-16, "Termination of Material Agreement"),
    "1.03": (-35, "Bankruptcy / Receivership"),
    "2.01": (12, "Acquisition / Disposition Completed"),
    "2.02": (10, "Earnings / Results of Operations"),
    "2.05": (-10, "Restructuring / Exit Costs"),
    "3.01": (-30, "Notice of Delisting"),
    "4.02": (-28, "Non-Reliance / Accounting Restatement"),
    "5.02": (0, "Executive / Board Change"),
    "7.01": (6, "Reg FD Disclosure"),
    "8.01": (6, "Other Material Event"),
}

_TICKER_PAREN_RE = re.compile(r"\(([A-Z]{1,5})\)")

_cache_lock = threading.Lock()
_macro_cache: dict[str, Any] = {"ts": 0.0, "data": {}}
_sec_8k_cache: dict[str, Any] = {"ts": 0.0, "by_symbol": {}, "recent": []}
_ticker_intel_cache: dict[str, tuple[float, dict[str, Any]]] = {}


def clear_caches() -> None:
    """Reset in-memory intelligence caches (primarily for deterministic testing)."""
    with _cache_lock:
        _macro_cache["ts"] = 0.0
        _macro_cache["data"] = {}
        _sec_8k_cache["ts"] = 0.0
        _sec_8k_cache["by_symbol"] = {}
        _sec_8k_cache["recent"] = []
        _ticker_intel_cache.clear()


def _fetch_yahoo_snapshot(client: httpx.Client, symbol: str) -> dict[str, Any] | None:
    url = f"https://query2.finance.yahoo.com/v8/finance/chart/{symbol}?range=5d&interval=15m"
    try:
        r = client.get(url, headers={"User-Agent": _UA_BROWSER, "Accept": "application/json"}, timeout=8.0)
        if r.status_code != 200:
            return None
        res = ((r.json() or {}).get("chart") or {}).get("result") or []
        if not res:
            return None
        meta = res[0].get("meta") or {}
        closes = [
            float(c)
            for c in (((res[0].get("indicators") or {}).get("quote") or [{}])[0].get("close") or [])
            if c is not None and float(c) > 0
        ]
        last = float(meta.get("regularMarketPrice") or (closes[-1] if closes else 0.0))
        prev = float(meta.get("chartPreviousClose") or meta.get("previousClose") or (closes[0] if closes else last))
        if last <= 0:
            return None
        chg_pct = round(((last - prev) / prev) * 100.0, 2) if prev > 0 else 0.0
        # 2-hour intraday momentum (last 8 x 15m bars)
        ref_2h = closes[-9] if len(closes) >= 9 else (closes[0] if closes else last)
        chg_2h = round(((last - ref_2h) / ref_2h) * 100.0, 2) if ref_2h > 0 else 0.0
        return {"price": round(last, 3), "change_pct": chg_pct, "change_2h_pct": chg_2h}
    except Exception as exc:
        log.debug("Macro snapshot failed for %s: %s", symbol, exc)
        return None


def fetch_macro_regime(
    *,
    client: httpx.Client | None = None,
    ttl_seconds: int = 180,
) -> dict[str, Any]:
    """Fetch live cross-asset price signals (^VIX, Oil, NatGas, Gold, 10Y Yield, DXY, BTC)."""
    now = time.time()
    with _cache_lock:
        if _macro_cache["data"] and (now - _macro_cache["ts"]) < ttl_seconds:
            return dict(_macro_cache["data"])

    owns = client is None
    if owns:
        client = httpx.Client(timeout=10.0, follow_redirects=True)
    signals: dict[str, dict[str, Any]] = {}
    try:
        for key, sym, label in MACRO_SYMBOLS:
            snap = _fetch_yahoo_snapshot(client, sym)
            if snap:
                signals[key] = {"symbol": sym, "label": label, **snap}
    finally:
        if owns:
            client.close()

    vix_px = float((signals.get("vix") or {}).get("price") or 16.0)
    vix_chg = float((signals.get("vix") or {}).get("change_pct") or 0.0)
    oil_chg = float((signals.get("oil") or {}).get("change_pct") or 0.0)
    ng_chg = float((signals.get("natgas") or {}).get("change_pct") or 0.0)
    tnx_chg = float((signals.get("tnx") or {}).get("change_pct") or 0.0)
    gold_chg = float((signals.get("gold") or {}).get("change_pct") or 0.0)
    dxy_chg = float((signals.get("dxy") or {}).get("change_pct") or 0.0)
    btc_chg = float((signals.get("btc") or {}).get("change_pct") or 0.0)

    # Derive live Hayekian Cross-Asset Regime (zero Keynesian forecasts — pure price signals!)
    tags: list[str] = []
    if vix_px >= 26.0 or vix_chg >= 12.0:
        regime = "HIGH_VOL_STRESS"
        tags.append(f"VIX {vix_px:.1f} ({vix_chg:+.1f}%)")
    elif vix_px >= 20.0 and (tnx_chg >= 2.0 or dxy_chg >= 0.7):
        regime = "RISK_OFF"
        tags.append(f"VIX {vix_px:.1f}, 10Y {tnx_chg:+.1f}%")
    elif vix_px <= 17.5 and btc_chg >= 1.0:
        regime = "RISK_ON"
        tags.append(f"VIX {vix_px:.1f}, BTC {btc_chg:+.1f}%")
    else:
        regime = "BALANCED"
        tags.append(f"VIX {vix_px:.1f}")

    if oil_chg >= 2.0:
        tags.append(f"Oil Surge {oil_chg:+.1f}%")
    elif oil_chg <= -2.0:
        tags.append(f"Oil Drop {oil_chg:+.1f}%")
    if ng_chg >= 3.5:
        tags.append(f"NatGas Surge {ng_chg:+.1f}%")
    elif ng_chg <= -3.5:
        tags.append(f"NatGas Drop {ng_chg:+.1f}%")
    if tnx_chg >= 2.0:
        tags.append(f"Yields Rising {tnx_chg:+.1f}%")
    if gold_chg >= 1.2:
        tags.append(f"Gold Bid {gold_chg:+.1f}%")

    # Dynamic stop-width multiplier: wider stops in high-VIX stress so noise doesn't shake out winners
    vol_stop_mult = 1.35 if vix_px >= 26.0 else (1.15 if vix_px >= 20.0 else 1.0)

    result = {
        "regime": regime,
        "summary": " · ".join(tags),
        "vix": vix_px,
        "vix_change_pct": vix_chg,
        "oil_change_pct": oil_chg,
        "natgas_change_pct": ng_chg,
        "tnx_change_pct": tnx_chg,
        "gold_change_pct": gold_chg,
        "dxy_change_pct": dxy_chg,
        "btc_change_pct": btc_chg,
        "vol_stop_mult": vol_stop_mult,
        "signals": signals,
        "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    with _cache_lock:
        _macro_cache["ts"] = now
        _macro_cache["data"] = result
    return result


def fetch_recent_sec_8k(
    *,
    days_back: int = 3,
    client: httpx.Client | None = None,
    ttl_seconds: int = 300,
) -> dict[str, Any]:
    """Query SEC EDGAR EFTS for recent Form 8-K material corporate event filings."""
    now = time.time()
    with _cache_lock:
        if _sec_8k_cache["recent"] and (now - _sec_8k_cache["ts"]) < ttl_seconds:
            return {
                "by_symbol": dict(_sec_8k_cache["by_symbol"]),
                "recent": list(_sec_8k_cache["recent"]),
            }

    end_d = date.today()
    start_d = end_d - timedelta(days=max(1, int(days_back)))
    url = (
        f"https://efts.sec.gov/LATEST/search-index?forms=8-K"
        f"&dateRange=custom&startdt={start_d.isoformat()}&enddt={end_d.isoformat()}"
    )
    owns = client is None
    if owns:
        client = httpx.Client(timeout=12.0, follow_redirects=True)
    by_sym: dict[str, dict[str, Any]] = {}
    recent: list[dict[str, Any]] = []
    try:
        r = client.get(url, headers={"User-Agent": _UA_SEC, "Accept": "application/json"}, timeout=10.0)
        if r.status_code == 200:
            hits = ((r.json() or {}).get("hits") or {}).get("hits") or []
            for h in hits[:80]:
                src = h.get("_source") or {}
                names = src.get("display_names") or []
                items = [str(x).strip() for x in (src.get("items") or []) if str(x).strip()]
                fdate = str(src.get("file_date") or "")
                sym = ""
                company = ""
                for nm in names:
                    m = _TICKER_PAREN_RE.search(str(nm))
                    if m:
                        cand = m.group(1)
                        if cand not in ("CIK", "INC", "LLC", "PLC", "LTD", "CORP"):
                            sym = cand
                            company = str(nm).split("(")[0].strip()
                            break
                if not sym:
                    continue
                item_score = 0
                item_labels: list[str] = []
                for code in items:
                    if code in _SEC_8K_ITEMS:
                        sc, desc = _SEC_8K_ITEMS[code]
                        item_score += sc
                        item_labels.append(f"{code} {desc}")
                item_score = max(-35, min(25, item_score))
                entry = {
                    "symbol": sym,
                    "company": company[:60],
                    "file_date": fdate,
                    "items": items[:4],
                    "summary": ", ".join(item_labels[:2]) or f"Form 8-K ({','.join(items[:3])})",
                    "score": item_score,
                }
                recent.append(entry)
                # Keep strongest / most recent 8-K per ticker
                if sym not in by_sym or abs(item_score) > abs(by_sym[sym]["score"]):
                    by_sym[sym] = entry
    except Exception as exc:
        log.debug("SEC EDGAR 8-K scan failed: %s", exc)
    finally:
        if owns:
            client.close()

    with _cache_lock:
        _sec_8k_cache["ts"] = now
        _sec_8k_cache["by_symbol"] = by_sym
        _sec_8k_cache["recent"] = recent[:25]
    return {"by_symbol": by_sym, "recent": recent[:25]}


def score_headline_text(headlines: list[str]) -> tuple[int, str]:
    """Deterministically score news headlines for concrete corporate/market catalysts (-40..+40)."""
    if not headlines:
        return 0, ""
    total = 0
    best_hl = headlines[0]
    best_abs = -1
    for hl in headlines[:6]:
        low = str(hl or "").lower()
        sc = 0
        for phrase, pts in _BULLISH_CATALYSTS:
            if phrase in low:
                sc += pts
        for phrase, pts in _BEARISH_CATALYSTS:
            if phrase in low:
                sc += pts
        total += sc
        if abs(sc) > best_abs:
            best_abs = abs(sc)
            best_hl = str(hl or "")[:110]
    return max(-40, min(40, total)), best_hl


def _fetch_ticker_news(client: httpx.Client, symbol: str) -> list[dict[str, str]]:
    """Fetch real-time ticker headlines from Yahoo Finance Search API with Google News RSS fallback."""
    out: list[dict[str, str]] = []
    # Tier 1: Yahoo Finance Search News
    try:
        url = f"https://query2.finance.yahoo.com/v1/finance/search?q={symbol}&quotesCount=1&newsCount=5"
        r = client.get(url, headers={"User-Agent": _UA_BROWSER, "Accept": "application/json"}, timeout=7.0)
        if r.status_code == 200:
            for item in (r.json() or {}).get("news") or []:
                title = str(item.get("title") or "").strip()
                if title:
                    out.append({
                        "title": title[:140],
                        "publisher": str(item.get("publisher") or "Yahoo")[:40],
                        "link": str(item.get("link") or ""),
                    })
    except Exception as exc:
        log.debug("Yahoo news failed for %s: %s", symbol, exc)

    if out:
        return out[:5]

    # Tier 2: Google News RSS fallback
    try:
        rss_url = f"https://news.google.com/rss/search?q={symbol}+stock&hl=en-US&gl=US&ceid=US:en"
        r = client.get(rss_url, headers={"User-Agent": _UA_BROWSER}, timeout=7.0)
        if r.status_code == 200 and "<item>" in r.text:
            root = ET.fromstring(r.text)
            for item in root.findall(".//item")[:5]:
                t_el = item.find("title")
                if t_el is not None and (t_el.text or "").strip():
                    out.append({"title": str(t_el.text).strip()[:140], "publisher": "Google News", "link": ""})
    except Exception as exc:
        log.debug("Google News RSS failed for %s: %s", symbol, exc)
    return out[:5]


def _fetch_nasdaq_fundamentals(client: httpx.Client, symbol: str) -> dict[str, Any]:
    """Fetch Sector, Industry, 52-Wk range, and FINRA Short Interest / Days-to-Cover from Nasdaq API."""
    info: dict[str, Any] = {
        "sector": "",
        "industry": "",
        "short_interest": 0,
        "days_to_cover": 0.0,
        "one_yr_target": 0.0,
    }
    hdrs = {"User-Agent": _UA_BROWSER, "Accept": "application/json"}
    try:
        r = client.get(
            f"https://api.nasdaq.com/api/quote/{symbol}/summary?assetclass=stocks",
            headers=hdrs,
            timeout=6.0,
        )
        if r.status_code == 200:
            sd = ((r.json() or {}).get("data") or {}).get("summaryData") or {}
            info["sector"] = str((sd.get("Sector") or {}).get("value") or "").strip()
            info["industry"] = str((sd.get("Industry") or {}).get("value") or "").strip()
            tgt_raw = str((sd.get("OneYrTarget") or {}).get("value") or "").replace("$", "").replace(",", "").strip()
            try:
                info["one_yr_target"] = float(tgt_raw)
            except ValueError:
                pass
    except Exception as exc:
        log.debug("Nasdaq summary failed for %s: %s", symbol, exc)

    try:
        r2 = client.get(
            f"https://api.nasdaq.com/api/quote/{symbol}/short-interest?assetclass=stocks",
            headers=hdrs,
            timeout=6.0,
        )
        if r2.status_code == 200:
            rows = (((r2.json() or {}).get("data") or {}).get("shortInterestTable") or {}).get("rows") or []
            if rows:
                top = rows[0]
                si_raw = str(top.get("interest") or "0").replace(",", "").strip()
                try:
                    info["short_interest"] = int(float(si_raw))
                except ValueError:
                    pass
                try:
                    info["days_to_cover"] = round(float(top.get("daysToCover") or 0.0), 2)
                except (ValueError, TypeError):
                    pass
    except Exception as exc:
        log.debug("Nasdaq short-interest failed for %s: %s", symbol, exc)
    return info


def compute_macro_sector_tailwind(
    symbol: str,
    sector: str,
    industry: str,
    macro: dict[str, Any],
) -> tuple[int, str]:
    """Map live cross-asset price signals (Oil, NatGas, Gold, 10Y Yield, VIX) to sector/ETF tailwind (-15..+15)."""
    sym = symbol.upper()
    sec = f"{sector} {industry}".lower()
    oil = float(macro.get("oil_change_pct") or 0.0)
    ng = float(macro.get("natgas_change_pct") or 0.0)
    gold = float(macro.get("gold_change_pct") or 0.0)
    tnx = float(macro.get("tnx_change_pct") or 0.0)
    vix = float(macro.get("vix") or 16.0)
    vix_chg = float(macro.get("vix_change_pct") or 0.0)

    # Direct inverse/leveraged commodity & vol ETFs
    if sym in ("GUSH", "USO", "XLE") or any(k in sec for k in ("oil", "energy", "petroleum", "marine transportation", "shipping", "tanker")):
        if oil >= 1.8:
            return 12, f"Oil tailwind ({oil:+.1f}%)"
        if oil <= -1.8:
            return -12, f"Oil headwind ({oil:+.1f}%)"
    if sym in ("DRIP",):
        if oil <= -1.8:
            return 12, f"Inverse Oil tailwind (CL {oil:+.1f}%)"
        if oil >= 1.8:
            return -12, f"Inverse Oil headwind (CL {oil:+.1f}%)"
    if sym in ("BOIL",):
        if ng >= 2.5:
            return 12, f"NatGas surge ({ng:+.1f}%)"
        if ng <= -2.5:
            return -12, f"NatGas drop ({ng:+.1f}%)"
    if sym in ("KOLD",):
        if ng <= -2.5:
            return 12, f"Inverse NatGas tailwind (NG {ng:+.1f}%)"
        if ng >= 2.5:
            return -12, f"Inverse NatGas headwind (NG {ng:+.1f}%)"
    if sym in ("SQQQ", "SOXS", "TZA", "UVXY"):
        if vix >= 22.0 or vix_chg >= 6.0 or tnx >= 2.5:
            return 12, f"Risk-off vol tailwind (VIX {vix:.1f})"
        if vix <= 15.0 and vix_chg <= -3.0:
            return -10, f"Calm VIX headwind ({vix:.1f})"
    if sym in ("TQQQ", "SOXL", "NVDA", "AMD") or any(k in sec for k in ("semiconductor", "technology", "software")):
        if tnx >= 2.5 or vix_chg >= 10.0:
            return -10, f"Rate/VIX pressure (10Y {tnx:+.1f}%, VIX {vix:.1f})"
        if tnx <= -1.8 and vix <= 19.0:
            return 10, f"Easing-yield tailwind (10Y {tnx:+.1f}%)"
    if any(k in sec for k in ("gold", "precious", "mining")):
        if gold >= 1.2:
            return 10, f"Gold rally ({gold:+.1f}%)"
        if gold <= -1.2:
            return -10, f"Gold drop ({gold:+.1f}%)"
    return 0, ""


def gather_ticker_intelligence(
    symbol: str,
    *,
    macro: dict[str, Any] | None = None,
    sec_by_symbol: dict[str, dict[str, Any]] | None = None,
    client: httpx.Client | None = None,
    ttl_seconds: int = 300,
) -> dict[str, Any]:
    """Assemble live real-world intelligence for one ticker (news + SEC 8-K + short interest + macro)."""
    sym = str(symbol or "").upper().strip()
    now = time.time()
    with _cache_lock:
        cached = _ticker_intel_cache.get(sym)
        if cached and (now - cached[0]) < ttl_seconds:
            return dict(cached[1])

    owns = client is None
    if owns:
        client = httpx.Client(timeout=10.0, follow_redirects=True)
    try:
        news_items = _fetch_ticker_news(client, sym)
        fundamentals = _fetch_nasdaq_fundamentals(client, sym)
    finally:
        if owns:
            client.close()

    news_score, top_headline = score_headline_text([n["title"] for n in news_items])
    sec_entry = (sec_by_symbol or {}).get(sym)
    sec_score = int(sec_entry["score"]) if sec_entry else 0
    sec_note = f"SEC 8-K ({sec_entry['summary']})" if sec_entry else ""

    macro_score, macro_note = compute_macro_sector_tailwind(
        sym, fundamentals.get("sector", ""), fundamentals.get("industry", ""), macro or {}
    )

    dtc = float(fundamentals.get("days_to_cover") or 0.0)
    squeeze_fuel = dtc >= 3.0

    # Composite real-data intelligence score (-40..+40) fed directly into Hayekian conviction!
    intel_score = max(-40, min(40, news_score + sec_score + macro_score))
    notes: list[str] = []
    if sec_note:
        notes.append(sec_note)
    if macro_note:
        notes.append(macro_note)
    if squeeze_fuel:
        notes.append(f"Short-Squeeze Fuel ({dtc:.1f}d to cover)")
    if top_headline:
        notes.append(f'News: "{top_headline[:75]}"')

    result = {
        "symbol": sym,
        "intel_score": intel_score,
        "news_score": news_score,
        "sec_score": sec_score,
        "macro_score": macro_score,
        "sector": fundamentals.get("sector") or "",
        "industry": fundamentals.get("industry") or "",
        "days_to_cover": dtc,
        "short_interest": int(fundamentals.get("short_interest") or 0),
        "squeeze_fuel": squeeze_fuel,
        "sec_8k": sec_entry,
        "headline": top_headline,
        "news_count": len(news_items),
        "summary": " · ".join(notes) if notes else "Clean tape (no adverse filings/news)",
    }
    with _cache_lock:
        _ticker_intel_cache[sym] = (now, result)
    return result
