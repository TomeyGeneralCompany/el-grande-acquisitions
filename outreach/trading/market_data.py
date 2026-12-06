"""3-tier live equity/ETF market data fetcher & deterministic technical indicators.

Sources (tried in order with zero mandatory API keys):
  1. Alpaca Market Data API v2 (when ALPACA_API_KEY + ALPACA_API_SECRET are set)
  2. Yahoo Finance chart API (query2 / query1)
  3. Nasdaq Historical API (stocks & ETFs)
"""

from __future__ import annotations

from datetime import date, timedelta
import os
from typing import Any

import httpx

from core.logbook import get_logger

log = get_logger(__name__)

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def _fetch_alpaca_closes(client: httpx.Client, symbol: str, limit: int = 80) -> list[float]:
    key = os.environ.get("ALPACA_API_KEY", "").strip()
    secret = os.environ.get("ALPACA_API_SECRET", "").strip()
    if not (key and secret):
        return []
    start = (date.today() - timedelta(days=140)).isoformat()
    try:
        r = client.get(
            f"https://data.alpaca.markets/v2/stocks/{symbol}/bars",
            params={"timeframe": "1Day", "start": start, "limit": str(limit), "feed": "iex"},
            headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret},
            timeout=10.0,
        )
        if r.status_code != 200:
            return []
        bars = (r.json() or {}).get("bars") or []
        return [float(b["c"]) for b in bars if b.get("c") is not None and float(b["c"]) > 0]
    except Exception as exc:
        log.debug("Alpaca bars fetch skipped for %s: %s", symbol, exc)
        return []


def _fetch_yahoo_closes(client: httpx.Client, symbol: str) -> list[float]:
    for host in ("query2.finance.yahoo.com", "query1.finance.yahoo.com"):
        try:
            r = client.get(
                f"https://{host}/v8/finance/chart/{symbol}",
                params={"range": "4mo", "interval": "1d"},
                headers={"User-Agent": _UA, "Accept": "application/json"},
                timeout=10.0,
            )
            if r.status_code != 200:
                continue
            chart = (r.json() or {}).get("chart", {}).get("result") or []
            if not chart:
                continue
            closes = chart[0].get("indicators", {}).get("quote", [{}])[0].get("close") or []
            vals = [float(c) for c in closes if c is not None and float(c) > 0]
            if len(vals) >= 15:
                return vals
        except Exception as exc:
            log.debug("Yahoo chart fetch failed on %s for %s: %s", host, symbol, exc)
    return []


def _fetch_nasdaq_closes(client: httpx.Client, symbol: str) -> list[float]:
    from_date = (date.today() - timedelta(days=140)).isoformat()
    headers = {
        "User-Agent": _UA,
        "Accept": "application/json, text/plain, */*",
        "Origin": "https://www.nasdaq.com",
        "Referer": "https://www.nasdaq.com/",
    }
    for assetclass in ("stocks", "etf"):
        try:
            r = client.get(
                f"https://api.nasdaq.com/api/quote/{symbol}/historical",
                params={"assetclass": assetclass, "fromdate": from_date, "limit": "90"},
                headers=headers,
                timeout=10.0,
            )
            if r.status_code != 200:
                continue
            rows = ((r.json() or {}).get("data") or {}).get("tradesTable", {}).get("rows") or []
            if not rows:
                continue
            # Nasdaq returns newest-first; reverse to chronological order
            vals: list[float] = []
            for row in reversed(rows):
                raw = str(row.get("close") or "").replace("$", "").replace(",", "").strip()
                try:
                    v = float(raw)
                    if v > 0:
                        vals.append(v)
                except ValueError:
                    pass
            if len(vals) >= 15:
                return vals
        except Exception as exc:
            log.debug("Nasdaq fetch failed (%s) for %s: %s", assetclass, symbol, exc)
    return []


def fetch_daily_closes(symbol: str, *, client: httpx.Client | None = None) -> tuple[list[float], str]:
    """Fetch chronological daily closing prices using 3-tier fallback (Alpaca -> Yahoo -> Nasdaq)."""
    sym = str(symbol or "").upper().strip()
    if not sym:
        return [], "none"
    owns = client is None
    cli = client or httpx.Client(timeout=12.0)
    try:
        for source_name, fn in (
            ("alpaca", lambda: _fetch_alpaca_closes(cli, sym)),
            ("yahoo", lambda: _fetch_yahoo_closes(cli, sym)),
            ("nasdaq", lambda: _fetch_nasdaq_closes(cli, sym)),
        ):
            closes = fn()
            if closes:
                return closes, source_name
        return [], "unavailable"
    finally:
        if owns:
            cli.close()


# --- Pure-Python Deterministic Technical Indicators ---

def sma(values: list[float], period: int) -> float:
    if not values:
        return 0.0
    window = values[-period:] if len(values) >= period else values
    return round(sum(window) / len(window), 4)


def rsi(values: list[float], period: int = 14) -> float:
    """Wilder-style 14-day Relative Strength Index (0-100)."""
    if len(values) < 2:
        return 50.0
    diffs = [values[i] - values[i - 1] for i in range(1, len(values))]
    window = diffs[-period:] if len(diffs) >= period else diffs
    gains = [d for d in window if d > 0]
    losses = [-d for d in window if d < 0]
    avg_gain = sum(gains) / len(window)
    avg_loss = sum(losses) / len(window)
    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return round(100.0 - (100.0 / (1.0 + rs)), 2)


def evaluate_signal(closes: list[float], *, strategy: str = "momentum_sma") -> dict[str, Any]:
    """Deterministically compute technical indicators & BUY/SELL/HOLD signal for one symbol."""
    if not closes:
        return {
            "last_price": 0.0,
            "change_pct": 0.0,
            "sma20": 0.0,
            "sma50": 0.0,
            "rsi14": 50.0,
            "signal": "HOLD",
            "reason": "No market data available right now.",
        }

    last = float(closes[-1])
    prev = float(closes[-2]) if len(closes) >= 2 else last
    chg = round(((last - prev) / prev) * 100.0, 2) if prev > 0 else 0.0
    s20 = sma(closes, 20)
    s50 = sma(closes, 50)
    r14 = rsi(closes, 14)

    strat = str(strategy or "momentum_sma").strip().lower()
    signal = "HOLD"
    reason = "Waiting for clean setup."

    if strat == "dividend_dca":
        # Holding-company steady cash-sweep accumulator: buys on any non-overbought day (RSI < 72)
        if r14 < 72.0:
            signal = "BUY"
            reason = f"Cash-Sweep DCA active (RSI {r14:.1f} < 72 — steady accumulation)."
        else:
            signal = "HOLD"
            reason = f"Waiting for pullback (RSI {r14:.1f} overbought)."
    elif strat == "mean_reversion_rsi":
        if last >= s50 * 0.96 and r14 <= 36.0:
            signal = "BUY"
            reason = f"Oversold dip in uptrend (RSI {r14:.1f} <= 36 near SMA50 ${s50:.2f})."
        elif r14 >= 68.0:
            signal = "SELL"
            reason = f"Mean-reversion profit target reached (RSI {r14:.1f} >= 68)."
        else:
            reason = f"Neutral RSI {r14:.1f} (buy <= 36, take profit >= 68)."
    else:
        # Default: momentum_sma (SMA 20 > SMA 50 trend-following with RSI overbought guard)
        if last > s20 and s20 > s50 and 38.0 <= r14 <= 68.0:
            signal = "BUY"
            reason = f"Confirmed uptrend: Price ${last:.2f} > SMA20 ${s20:.2f} > SMA50 ${s50:.2f} (RSI {r14:.1f})."
        elif last < s50 and s20 < s50:
            signal = "SELL"
            reason = f"Trend breakdown: Price ${last:.2f} & SMA20 ${s20:.2f} below SMA50 ${s50:.2f}."
        elif r14 > 72.0:
            signal = "HOLD"
            reason = f"Extended / overbought (RSI {r14:.1f} > 72) — avoiding chasing highs."
        else:
            reason = f"Consolidating (Price ${last:.2f}, SMA20 ${s20:.2f}, SMA50 ${s50:.2f}, RSI {r14:.1f})."

    return {
        "last_price": round(last, 4),
        "change_pct": chg,
        "sma20": s20,
        "sma50": s50,
        "rsi14": r14,
        "signal": signal,
        "reason": reason,
    }
