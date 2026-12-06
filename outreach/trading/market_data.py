"""Intraday (5m/1m) & Daily live equity/ADR/ETF market data + quantitative indicators.

Data chain (zero mandatory API keys):
  1. Alpaca Market Data API v2 (when ALPACA_API_KEY + ALPACA_API_SECRET are set)
  2. Yahoo Finance chart API (query2 / query1) — supports 5-minute intraday OHLCV & daily
  3. Nasdaq Historical API (daily fallback for stocks & ETFs)
"""

from __future__ import annotations

from datetime import date, timedelta
import math
import os
from typing import Any

import httpx

from core.logbook import get_logger

log = get_logger(__name__)

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

SHORT_TERM_STRATEGIES = frozenset({"hayek_velocity_1m", "hayek_price_discovery", "intraday_scalp_both", "orb_breakout", "vwap_reversion"})
LONG_TERM_STRATEGIES = frozenset({"momentum_sma", "mean_reversion_rsi", "dividend_dca"})


# --- Intraday 5-Min OHLCV Fetchers ---

def _fetch_alpaca_intraday_bars(client: httpx.Client, symbol: str, timeframe: str = "5Min", limit: int = 120) -> list[dict[str, float]]:
    key = os.environ.get("ALPACA_API_KEY", "").strip()
    secret = os.environ.get("ALPACA_API_SECRET", "").strip()
    if not (key and secret):
        return []
    start = (date.today() - timedelta(days=5)).isoformat()
    try:
        r = client.get(
            f"https://data.alpaca.markets/v2/stocks/{symbol}/bars",
            params={"timeframe": timeframe, "start": start, "limit": str(limit), "feed": "iex"},
            headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret},
            timeout=10.0,
        )
        if r.status_code != 200:
            return []
        bars = (r.json() or {}).get("bars") or []
        out: list[dict[str, float]] = []
        for b in bars:
            c = float(b.get("c") or 0.0)
            if c > 0:
                out.append({
                    "o": float(b.get("o") or c),
                    "h": float(b.get("h") or c),
                    "l": float(b.get("l") or c),
                    "c": c,
                    "v": float(b.get("v") or 0.0),
                })
        return out
    except Exception as exc:
        log.debug("Alpaca intraday bars skipped for %s: %s", symbol, exc)
        return []


def _fetch_yahoo_intraday_bars(client: httpx.Client, symbol: str, interval: str = "5m") -> list[dict[str, float]]:
    for host in ("query2.finance.yahoo.com", "query1.finance.yahoo.com"):
        try:
            r = client.get(
                f"https://{host}/v8/finance/chart/{symbol}",
                params={"range": "1d" if interval == "1m" else "5d", "interval": interval},
                headers={"User-Agent": _UA, "Accept": "application/json"},
                timeout=10.0,
            )
            if r.status_code != 200:
                continue
            chart = (r.json() or {}).get("chart", {}).get("result") or []
            if not chart:
                continue
            q = (chart[0].get("indicators", {}).get("quote") or [{}])[0]
            opens = q.get("open") or []
            highs = q.get("high") or []
            lows = q.get("low") or []
            closes = q.get("close") or []
            vols = q.get("volume") or []
            out: list[dict[str, float]] = []
            for o, h, l, c, v in zip(opens, highs, lows, closes, vols):
                if c is None or float(c) <= 0:
                    continue
                cf = float(c)
                out.append({
                    "o": float(o) if o is not None else cf,
                    "h": float(h) if h is not None else cf,
                    "l": float(l) if l is not None else cf,
                    "c": cf,
                    "v": float(v) if v is not None else 0.0,
                })
            if len(out) >= 15:
                return out[-160:]
        except Exception as exc:
            log.debug("Yahoo intraday %s failed on %s for %s: %s", interval, host, symbol, exc)
    return []


def fetch_intraday_bars(
    symbol: str,
    *,
    interval: str = "5m",
    client: httpx.Client | None = None,
) -> tuple[list[dict[str, float]], str]:
    """Fetch chronological intraday OHLCV bars (Alpaca 5Min -> Yahoo 5m -> Daily fallback)."""
    sym = str(symbol or "").upper().strip()
    if not sym:
        return [], "none"
    owns = client is None
    cli = client or httpx.Client(timeout=12.0)
    try:
        tf = "1Min" if interval == "1m" else "5Min"
        bars = _fetch_alpaca_intraday_bars(cli, sym, timeframe=tf)
        if len(bars) >= 15:
            return bars, f"alpaca_{interval}"
        bars = _fetch_yahoo_intraday_bars(cli, sym, interval=interval)
        if len(bars) >= 15:
            return bars, f"yahoo_{interval}"
        closes, src = fetch_daily_closes(sym, client=cli)
        if closes:
            return [{"o": c, "h": c, "l": c, "c": c, "v": 1.0} for c in closes], f"{src}_daily"
        return [], "unavailable"
    finally:
        if owns:
            cli.close()


# --- Daily Closes Fetchers ---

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


# --- Pure-Python Quantitative Indicators ---

def sma(values: list[float], period: int) -> float:
    if not values:
        return 0.0
    window = values[-period:] if len(values) >= period else values
    return round(sum(window) / len(window), 4)


def ema(values: list[float], period: int) -> float:
    if not values:
        return 0.0
    k = 2.0 / (period + 1.0)
    val = float(values[0])
    for v in values[1:]:
        val = (float(v) * k) + (val * (1.0 - k))
    return round(val, 4)


def macd_histogram(values: list[float]) -> float:
    """Fast 12/26/9 MACD histogram measuring momentum acceleration."""
    if len(values) < 26:
        return 0.0
    hist_series: list[float] = []
    # Compute last 12 MACD values to derive 9-bar signal EMA
    start_idx = max(26, len(values) - 18)
    for i in range(start_idx, len(values) + 1):
        sl = values[:i]
        hist_series.append(ema(sl, 12) - ema(sl, 26))
    sig_line = ema(hist_series, 9)
    return round(hist_series[-1] - sig_line, 5)


def rsi(values: list[float], period: int = 14) -> float:
    """Relative Strength Index (0-100)."""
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


def vwap_and_zscore(bars: list[dict[str, float]], session_bars: int = 78) -> tuple[float, float]:
    """Compute intraday VWAP & price z-score (std devs away from VWAP) over the latest session."""
    if not bars:
        return 0.0, 0.0
    sl = bars[-session_bars:]
    pv = 0.0
    tv = 0.0
    tps: list[float] = []
    for b in sl:
        tp = (b["h"] + b["l"] + b["c"]) / 3.0
        vol = max(1.0, float(b.get("v") or 0.0))
        pv += tp * vol
        tv += vol
        tps.append(tp)
    vwap_val = pv / tv if tv > 0 else sl[-1]["c"]
    var = sum((tp - vwap_val) ** 2 for tp in tps) / max(1, len(tps))
    std = math.sqrt(var)
    last_c = sl[-1]["c"]
    z = (last_c - vwap_val) / std if std > 1e-6 else 0.0
    return round(vwap_val, 4), round(z, 2)


def relative_volume(bars: list[dict[str, float]], lookback: int = 24) -> float:
    """Relative Volume (RVOL): latest non-zero bar volume vs rolling average bar volume."""
    vols = [float(b.get("v") or 0.0) for b in bars[-lookback:] if float(b.get("v") or 0.0) > 0]
    if len(vols) < 4:
        return 1.0
    cur = vols[-1]
    avg = sum(vols[:-1]) / len(vols[:-1])
    return round(cur / avg, 2) if avg > 0 else 1.0


def atr_pct(bars: list[dict[str, float]], period: int = 14) -> float:
    """Average True Range as % of latest close (volatility metric)."""
    if len(bars) < 3:
        return 0.0
    trs: list[float] = []
    for i in range(1, len(bars)):
        h, l, pc = bars[i]["h"], bars[i]["l"], bars[i - 1]["c"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    w = trs[-period:]
    avg_tr = sum(w) / len(w)
    last_c = bars[-1]["c"]
    return round((avg_tr / last_c) * 100.0, 2) if last_c > 0 else 0.0


def price_efficiency_ratio(closes: list[float], period: int = 8) -> float:
    """Hayekian signal-to-noise efficiency ratio (0.0 = pure noise/chop, 1.0 = clean price discovery)."""
    if len(closes) < 3:
        return 0.0
    w = closes[-(period + 1):] if len(closes) > period else closes
    net = abs(w[-1] - w[0])
    path = sum(abs(w[i] - w[i - 1]) for i in range(1, len(w)))
    if path <= 1e-9:
        return 0.0
    return round(min(1.0, net / path), 3)


def order_flow_imbalance(bars: list[dict[str, float]], lookback: int = 6) -> float:
    """Volume-weighted close-location order-flow pressure (-1.0 heavy selling .. +1.0 heavy buying)."""
    if not bars:
        return 0.0
    recent = bars[-min(lookback, len(bars)):]
    signed_vol = 0.0
    tot_vol = 0.0
    for b in recent:
        h, l, c = float(b["h"]), float(b["l"]), float(b["c"])
        v = max(float(b.get("v") or 1.0), 1.0)
        rng = max(h - l, 1e-6)
        clv = ((c - l) - (h - c)) / rng  # -1.0 at low .. +1.0 at high
        signed_vol += clv * v
        tot_vol += v
    return round(max(-1.0, min(1.0, signed_vol / tot_vol)), 3) if tot_vol > 0 else 0.0


def volume_acceleration(bars: list[dict[str, float]], fast: int = 3, slow: int = 18) -> float:
    """Ratio of recent volume surge to prior baseline volume (fresh local knowledge entering book)."""
    if len(bars) < fast + 3:
        return 1.0
    recent = [max(float(b.get("v") or 0.0), 0.0) for b in bars[-fast:]]
    prior_slice = bars[-(fast + slow):-fast]
    prior = [max(float(b.get("v") or 0.0), 0.0) for b in prior_slice]
    avg_prior = (sum(prior) / len(prior)) if prior else 0.0
    avg_recent = (sum(recent) / len(recent)) if recent else 0.0
    if avg_prior <= 0:
        return 1.0
    return round(avg_recent / avg_prior, 2)


def is_clean_price_discovery(bars: list[dict[str, float]], lookback: int = 6) -> bool:
    """Reject corrupted single-candle spikes without multi-bar follow-through."""
    if len(bars) < 4:
        return True
    recent = bars[-min(lookback, len(bars)):]
    deltas = [abs(recent[i]["c"] - recent[i - 1]["c"]) for i in range(1, len(recent))]
    total_abs = sum(deltas)
    if total_abs <= 1e-9:
        return False
    max_single = max(deltas)
    # Reject if a single bar accounts for >82% of all movement AND the latest bar reversed direction
    net_dir = recent[-1]["c"] - recent[0]["c"]
    last_bar_dir = recent[-1]["c"] - recent[-2]["c"]
    if (max_single / total_abs) > 0.82 and (net_dir * last_bar_dir <= 0):
        return False
    return True


def benchmark_returns(bars: list[dict[str, float]]) -> tuple[float, float]:
    """Return (short_6bar_ret_pct, session_ret_pct) for market benchmark (e.g. SPY)."""
    if len(bars) < 2:
        return 0.0, 0.0
    closes = [float(b["c"]) for b in bars]
    last = closes[-1]
    s_idx = max(0, len(closes) - min(7, len(closes)))
    sess_idx = max(0, len(closes) - min(78, len(closes)))
    short_ret = ((last - closes[s_idx]) / closes[s_idx] * 100.0) if closes[s_idx] > 0 else 0.0
    sess_ret = ((last - closes[sess_idx]) / closes[sess_idx] * 100.0) if closes[sess_idx] > 0 else 0.0
    return round(short_ret, 3), round(sess_ret, 3)


def evaluate_intraday_signal(
    bars: list[dict[str, float]],
    *,
    strategy: str = "hayek_price_discovery",
    allow_short: bool = True,
    bench_ret_short: float = 0.0,
    bench_ret_session: float = 0.0,
    intel_score: int = 0,
    squeeze_fuel: bool = False,
) -> dict[str, Any]:
    """Multi-factor 2-way intraday quant signal (LONG, SHORT, or HOLD) + Conviction Score (-100..+100)."""
    if not bars:
        return {
            "last_price": 0.0, "change_pct": 0.0, "sma20": 0.0, "sma50": 0.0,
            "vwap": 0.0, "rvol": 1.0, "atr_pct": 0.0, "rsi14": 50.0,
            "conviction": 0, "signal": "HOLD", "reason": "No intraday bars available.",
        }
    closes = [b["c"] for b in bars]
    last = closes[-1]
    # Session change: compare latest close against start of recent 78-bar session (or earliest bar)
    ref_idx = max(0, len(closes) - min(78, len(closes)))
    ref_px = closes[ref_idx]
    chg = round(((last - ref_px) / ref_px) * 100.0, 2) if ref_px > 0 else 0.0

    e9 = ema(closes, 9)
    e21 = ema(closes, 21)
    s20 = sma(closes, 20)
    s50 = sma(closes, 50)
    r7 = rsi(closes, 7)
    r14 = rsi(closes, 14)
    hist = macd_histogram(closes)
    vwap_val, zscore = vwap_and_zscore(bars)
    rvol = relative_volume(bars)
    vol_pct = atr_pct(bars)

    # Opening range (first 6 five-minute bars of current session slice)
    sess = bars[-min(78, len(bars)):]
    orb_slice = sess[:min(6, len(sess))]
    orb_hi = max(b["h"] for b in orb_slice)
    orb_lo = min(b["l"] for b in orb_slice)

    # Deterministic multi-factor conviction score (-100 strong SHORT to +100 strong LONG)
    score = 0
    if last > vwap_val:
        score += 25
    elif last < vwap_val:
        score -= 25
    if e9 > e21:
        score += 25
    elif e9 < e21:
        score -= 25
    if hist > 0:
        score += 20
    elif hist < 0:
        score -= 20
    if last > orb_hi:
        score += 15
    elif last < orb_lo:
        score -= 15
    if rvol >= 1.5:
        score += 15 if score >= 0 else -15
    score = max(-100, min(100, score))

    strat = str(strategy or "hayek_price_discovery").strip().lower()
    signal = "HOLD"
    reason = f"VWAP ${vwap_val:.2f} (z={zscore:+.1f}) · RVOL {rvol:.1f}x · RSI7 {r7:.0f} · Score {score:+d}"

    if strat == "hayek_velocity_1m":
        # High-Velocity 1-Minute Hayekian Sequential Burst Model (Long-Only rapid turnover):
        # Detects immediate 1m benchmark-relative upward price dispersion, persistent
        # directional Efficiency Ratio, buyer-dominated order flow, and volume surge,
        # and emits immediate SELL the moment 1m velocity/flow decays so capital rotates fast.
        c6 = closes[-7] if len(closes) >= 7 else closes[0]
        c3 = closes[-4] if len(closes) >= 4 else closes[0]
        sym_ret_6m = ((last - c6) / c6 * 100.0) if c6 > 0 else 0.0
        sym_ret_3m = ((last - c3) / c3 * 100.0) if c3 > 0 else 0.0
        alpha_short = sym_ret_6m - float(bench_ret_short or 0.0)
        eff = price_efficiency_ratio(closes, 8)
        flow = order_flow_imbalance(bars, 6)
        v_accel = volume_acceleration(bars, 3, 18)
        clean_pd = is_clean_price_discovery(bars, 6)
        vel_pct_min = round(sym_ret_3m / 3.0, 3)
        two_red_fade = len(closes) >= 3 and closes[-1] < closes[-2] and closes[-2] < closes[-3]

        h_score = 0
        if alpha_short >= 0.80:
            h_score += 36
        elif alpha_short >= 0.35:
            h_score += 24
        elif alpha_short >= 0.15:
            h_score += 12
        elif alpha_short <= -0.35:
            h_score -= 30
        elif alpha_short <= -0.15:
            h_score -= 16

        if eff >= 0.50:
            h_score += 22 if alpha_short > 0 else -18
        elif eff >= 0.35:
            h_score += 12 if alpha_short > 0 else -10

        if flow >= 0.30:
            h_score += 24
        elif flow >= 0.14:
            h_score += 15
        elif flow <= -0.20:
            h_score -= 26
        elif flow <= -0.08:
            h_score -= 14

        if v_accel >= 1.8 and alpha_short > 0:
            h_score += 16
        elif v_accel >= 1.25 and alpha_short > 0:
            h_score += 10

        intel_adj = max(-25, min(25, int(round(int(intel_score or 0) * 0.65))))
        if squeeze_fuel and flow >= 0.12 and alpha_short > 0.15:
            intel_adj = min(30, intel_adj + 8)
        h_score += intel_adj

        if not clean_pd:
            h_score = int(h_score * 0.5)
        score = max(-100, min(100, h_score))

        severe_bear_catalyst = int(intel_score or 0) <= -24
        intel_tag = f" · Intel {intel_score:+d}" if intel_score else ""
        bull_struct = (e9 >= e21) or (sym_ret_3m >= 0.35) or (int(intel_score or 0) >= 14)

        if score >= 60 and eff >= 0.40 and flow >= 0.14 and alpha_short >= 0.25 and bull_struct and clean_pd and not severe_bear_catalyst:
            signal = "BUY"
            reason = (
                f"HAYEK 1M BURST (Score {score:+d}): α6m {alpha_short:+.2f}%, Vel {vel_pct_min:+.2f}%/m, "
                f"Eff {eff:.2f}, Flow {flow:+.2f}, VolAccel {v_accel:.1f}x{intel_tag}."
            )
        elif (flow <= -0.12 and alpha_short <= -0.10) or (two_red_fade and (flow <= 0.0 or vel_pct_min <= -0.25)) or score <= -35:
            signal = "SELL"
            reason = (
                f"HAYEK 1M VELOCITY DECAY (Score {score:+d}): α6m {alpha_short:+.2f}%, "
                f"Flow {flow:+.2f}, Vel {vel_pct_min:+.2f}%/m — divest & rotate."
            )
        else:
            veto_tag = " [distress-veto]" if severe_bear_catalyst else ""
            distort_tag = " [spike-filtered]" if not clean_pd else ""
            reason = (
                f"Hayek 1m α6m {alpha_short:+.2f}% · Vel {vel_pct_min:+.2f}%/m · Eff {eff:.2f} · "
                f"Flow {flow:+.2f} · VolAccel {v_accel:.1f}x{intel_tag} · Score {score:+d}{distort_tag}{veto_tag}"
            )
    elif strat == "hayek_price_discovery":
        # Friedrich Hayek Price-Discovery Model:
        # Strips out top-down market/macro drift via benchmark-relative dispersion (alpha),
        # filters noise via Efficiency Ratio, confirms genuine local knowledge via
        # signed order-flow imbalance + volume acceleration, and rejects single-bar distortion.
        short_idx = max(0, len(closes) - min(7, len(closes)))
        ret_short = ((last - closes[short_idx]) / closes[short_idx] * 100.0) if closes[short_idx] > 0 else 0.0
        alpha_short = round(ret_short - float(bench_ret_short or 0.0), 2)
        alpha_session = round(chg - float(bench_ret_session or 0.0), 2)
        eff = price_efficiency_ratio(closes, 8)
        flow = order_flow_imbalance(bars, 6)
        v_accel = volume_acceleration(bars, 3, 18)
        clean_pd = is_clean_price_discovery(bars, 6)

        h_score = 0
        # 1. Benchmark-relative price dispersion (±30)
        if alpha_short >= 0.70 or alpha_session >= 1.40:
            h_score += 30
        elif alpha_short >= 0.30:
            h_score += 18
        elif alpha_short <= -0.70 or alpha_session <= -1.40:
            h_score -= 30
        elif alpha_short <= -0.30:
            h_score -= 18

        # 2. Signal-to-noise price-discovery efficiency (±25)
        if alpha_short > 0.15:
            if eff >= 0.45:
                h_score += 25
            elif eff >= 0.30:
                h_score += 12
        elif alpha_short < -0.15:
            if eff >= 0.45:
                h_score -= 25
            elif eff >= 0.30:
                h_score -= 12

        # 3. Signed order-flow volume imbalance (±25)
        if flow >= 0.25:
            h_score += 25
        elif flow >= 0.12:
            h_score += 12
        elif flow <= -0.25:
            h_score -= 25
        elif flow <= -0.12:
            h_score -= 12

        # 4. Accelerating market participation + VWAP alignment (±20)
        if last > vwap_val and v_accel >= 1.30:
            h_score += 20
        elif last > vwap_val or v_accel >= 1.50:
            h_score += 10 if alpha_short >= 0 else 0
        if last < vwap_val and v_accel >= 1.30:
            h_score -= 20
        elif last < vwap_val or v_accel >= 1.50:
            h_score -= 10 if alpha_short <= 0 else 0

        # 5. Real-World Dispersed Knowledge Fusion (SEC 8-K + Live News + Macro/Commodity + Short Squeeze)
        intel_adj = max(-25, min(25, int(round(int(intel_score or 0) * 0.65))))
        if squeeze_fuel and flow >= 0.15 and alpha_short > 0.25:
            intel_adj = min(30, intel_adj + 8)
        h_score += intel_adj

        if not clean_pd:
            h_score = int(h_score * 0.5)
        score = max(-100, min(100, h_score))

        # Hard real-data catalyst protection: never buy into bankruptcy/offering/delisting or short a buyout/FDA approval
        severe_bear_catalyst = int(intel_score or 0) <= -24
        severe_bull_catalyst = int(intel_score or 0) >= 22
        intel_tag = f" · Intel {intel_score:+d}" if intel_score else ""

        # Confirm short-term structure alignment (EMA9 vs EMA21) unless backed by strong live catalyst
        bull_struct = (e9 >= e21) or (int(intel_score or 0) >= 14)
        bear_struct = (e9 <= e21) or (int(intel_score or 0) <= -14)
        if score >= 68 and eff >= 0.45 and flow >= 0.18 and alpha_short >= 0.50 and bull_struct and clean_pd and not severe_bear_catalyst:
            signal = "BUY"
            reason = (
                f"HAYEK LONG (Score {score:+d}): α30m {alpha_short:+.2f}%, Eff {eff:.2f}, "
                f"Flow {flow:+.2f}, VolAccel {v_accel:.1f}x{intel_tag}."
            )
        elif allow_short and score <= -68 and eff >= 0.45 and flow <= -0.18 and alpha_short <= -0.50 and bear_struct and clean_pd and not severe_bull_catalyst:
            signal = "SHORT"
            reason = (
                f"HAYEK SHORT (Score {score:+d}): α30m {alpha_short:+.2f}%, Eff {eff:.2f}, "
                f"Flow {flow:+.2f}, VolAccel {v_accel:.1f}x{intel_tag}."
            )
        elif not allow_short and score <= -50 and flow <= -0.15:
            signal = "SELL"
            reason = f"HAYEK EXIT (Score {score:+d}): α30m {alpha_short:+.2f}%, Flow {flow:+.2f}{intel_tag} (shorting off)."
        else:
            veto_tag = (
                " [distress-veto]" if severe_bear_catalyst else
                (" [buyout/catalyst-veto]" if severe_bull_catalyst else "")
            )
            distort_tag = " [spike-filtered]" if not clean_pd else ""
            reason = (
                f"Hayek α30m {alpha_short:+.2f}% · Eff {eff:.2f} · Flow {flow:+.2f} · "
                f"VolAccel {v_accel:.1f}x{intel_tag} · Score {score:+d}{distort_tag}{veto_tag}"
            )
    elif strat == "orb_breakout":
        if last > orb_hi and last > vwap_val and rvol >= 1.4 and r7 <= 78:
            signal = "BUY"
            reason = f"ORB LONG breakout > ${orb_hi:.2f} & VWAP ${vwap_val:.2f} (RVOL {rvol:.1f}x, Score {score:+d})."
        elif allow_short and last < orb_lo and last < vwap_val and rvol >= 1.4 and r7 >= 22:
            signal = "SHORT"
            reason = f"ORB SHORT breakdown < ${orb_lo:.2f} & VWAP ${vwap_val:.2f} (RVOL {rvol:.1f}x, Score {score:+d})."
        else:
            reason = f"Inside ORB (${orb_lo:.2f}-${orb_hi:.2f}) · RVOL {rvol:.1f}x · Score {score:+d}."
    elif strat == "vwap_reversion":
        if zscore <= -1.8 and r7 <= 25:
            signal = "BUY"
            reason = f"Extreme flush snapback LONG (z={zscore:.1f} below VWAP ${vwap_val:.2f}, RSI7 {r7:.0f})."
        elif allow_short and zscore >= 1.8 and r7 >= 75:
            signal = "SHORT"
            reason = f"Overextended spike fade SHORT (z={zscore:+.1f} above VWAP ${vwap_val:.2f}, RSI7 {r7:.0f})."
        else:
            reason = f"Near VWAP ${vwap_val:.2f} (z={zscore:+.1f}, RSI7 {r7:.0f}) — waiting for 1.8σ stretch."
    else:
        # intraday_scalp_both: fast 2-way VWAP + EMA9/21 + MACD momentum scalp
        if score >= 55 and last > vwap_val and e9 > e21 and 35 <= r7 <= 78:
            signal = "BUY"
            reason = f"SCALP LONG (Score {score:+d}): >VWAP ${vwap_val:.2f}, EMA9>21, RVOL {rvol:.1f}x, RSI7 {r7:.0f}."
        elif allow_short and score <= -55 and last < vwap_val and e9 < e21 and 22 <= r7 <= 65:
            signal = "SHORT"
            reason = f"SCALP SHORT (Score {score:+d}): <VWAP ${vwap_val:.2f}, EMA9<21, RVOL {rvol:.1f}x, RSI7 {r7:.0f}."
        elif score <= -45 and not allow_short:
            signal = "SELL"
            reason = f"Downtrend exit (Score {score:+d}): <VWAP ${vwap_val:.2f}, EMA9<21 (shorting off)."

    return {
        "last_price": round(last, 4),
        "change_pct": chg,
        "sma20": s20,
        "sma50": s50,
        "vwap": vwap_val,
        "rvol": rvol,
        "atr_pct": vol_pct,
        "rsi14": r14,
        "conviction": score,
        "signal": signal,
        "reason": reason,
    }


def evaluate_signal(closes: list[float], *, strategy: str = "momentum_sma") -> dict[str, Any]:
    """Deterministically compute long-term daily technical indicators & BUY/SELL/HOLD signal."""
    if not closes:
        return {
            "last_price": 0.0, "change_pct": 0.0, "sma20": 0.0, "sma50": 0.0,
            "vwap": 0.0, "rvol": 1.0, "atr_pct": 0.0, "rsi14": 50.0,
            "conviction": 0, "signal": "HOLD", "reason": "No market data available right now.",
        }

    last = float(closes[-1])
    prev = float(closes[-2]) if len(closes) >= 2 else last
    chg = round(((last - prev) / prev) * 100.0, 2) if prev > 0 else 0.0
    s20 = sma(closes, 20)
    s50 = sma(closes, 50)
    r14 = rsi(closes, 14)

    strat = str(strategy or "momentum_sma").strip().lower()
    signal = "HOLD"
    conviction = 0
    reason = "Waiting for clean setup."

    if strat == "dividend_dca":
        if r14 < 72.0:
            signal = "BUY"
            conviction = 60
            reason = f"Cash-Sweep DCA active (RSI {r14:.1f} < 72 — steady accumulation)."
        else:
            signal = "HOLD"
            reason = f"Waiting for pullback (RSI {r14:.1f} overbought)."
    elif strat == "mean_reversion_rsi":
        if last >= s50 * 0.96 and r14 <= 36.0:
            signal = "BUY"
            conviction = 75
            reason = f"Oversold dip in uptrend (RSI {r14:.1f} <= 36 near SMA50 ${s50:.2f})."
        elif r14 >= 68.0:
            signal = "SELL"
            conviction = -65
            reason = f"Mean-reversion profit target reached (RSI {r14:.1f} >= 68)."
        else:
            reason = f"Neutral RSI {r14:.1f} (buy <= 36, take profit >= 68)."
    else:
        if last > s20 and s20 > s50 and 38.0 <= r14 <= 68.0:
            signal = "BUY"
            conviction = 70
            reason = f"Confirmed uptrend: Price ${last:.2f} > SMA20 ${s20:.2f} > SMA50 ${s50:.2f} (RSI {r14:.1f})."
        elif last < s50 and s20 < s50:
            signal = "SELL"
            conviction = -70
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
        "vwap": s20,
        "rvol": 1.0,
        "atr_pct": 0.0,
        "rsi14": r14,
        "conviction": conviction,
        "signal": signal,
        "reason": reason,
    }
