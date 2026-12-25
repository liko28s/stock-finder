import logging
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from .data import SourceError

log = logging.getLogger(__name__)


def classify_ex(snap, th, frac=1.0):
    """(signal, trigger) or (None, None). Needs volume confirmation (V18: volume_ratio / frac, the share of the
    session elapsed, so a half-day bar isn't judged against full days) and, when min_dollar_volume is set, enough
    liquidity. trigger 'extreme' = RSI extreme or fresh MA cross (takes priority); 'momentum' = a big 1-day move,
    only when nothing else fires (so a capitulation day with RSI 22 stays an oversold call, not a conflict). Big =
    |ret1d| / atr_pct >= move_atr (volatility-normalized), else |ret1d| >= move_pct; both unset disables momentum."""
    t = snap["technicals"]
    oversold = t["rsi"] <= th["rsi_oversold"]
    # V20 (.sf/bt backtest, 184 tickers, 1990-2026, net of fees): oversold longs only paid off above their own 200d
    # average, and the volume rule hurt them. The volume rule still applies to every other trigger.
    if oversold and "reversion_volume_ratio" in th:
        need = th["reversion_volume_ratio"]
    else:
        need = th["volume_ratio"]
    if t["volume_ratio"] / frac < need:
        return None, None
    if th.get("min_dollar_volume") and t.get("dollar_volume20", float("inf")) < th["min_dollar_volume"]:
        return None, None
    golden = t["sma20_prev"] <= t["sma50_prev"] and t["sma20"] > t["sma50"]
    death = t["sma20_prev"] >= t["sma50_prev"] and t["sma20"] < t["sma50"]
    bull = oversold or golden
    bear = t["rsi"] >= th["rsi_overbought"] or death
    if oversold and not golden and falling_knife(t, th):
        return None, None
    if oversold and not golden and th.get("reversion_above_sma200") and not t["close"] > t.get("sma200", float("inf")):
        return None, None  # dip in a stock under its 200d average (or too new to tell): no edge in the backtest
    if bull != bear:
        return ("pre-bull" if bull else "pre-bear"), "extreme"
    r1, atr = t.get("ret1d"), t.get("atr_pct")
    if bull or r1 is None:  # bull and bear both true = conflicting: no call
        return None, None
    if th.get("move_atr") and atr:
        big = abs(r1) / atr >= th["move_atr"]
    else:
        big = bool(th.get("move_pct")) and abs(r1) >= th["move_pct"]
    return (("pre-bull" if r1 > 0 else "pre-bear"), "momentum") if big else (None, None)


def family(t, signal, trigger):
    """V17 hypothesis behind a pick: 'trend' (fresh MA cross), 'reversion' (RSI extreme, watchlist), 'momentum'."""
    if trigger == "momentum":
        return "momentum"
    cross = (t["sma20_prev"] <= t["sma50_prev"] and t["sma20"] > t["sma50"]) if signal == "pre-bull" else \
            (t["sma20_prev"] >= t["sma50_prev"] and t["sma20"] < t["sma50"])
    return "trend" if trigger == "extreme" and cross else "reversion"


NY = ZoneInfo("America/New_York")


def session_fraction(ts):
    """Share of the regular US session (9:30-16:00 New York) elapsed at ts; 1.0 outside it (last bar complete).
    ponytail: linear in time (real volume is U-shaped, so mid-day ratios read high) and holidays count as sessions."""
    d = datetime.fromtimestamp(ts, NY)
    mins = d.hour * 60 + d.minute - 570
    return 1.0 if d.weekday() >= 5 or not 0 <= mins < 390 else max(mins / 390, 0.1)


def falling_knife(t, th):
    """Oversold inside a strong downtrend (adx > max_downtrend_adx, -DI above +DI). The AI rejected nearly all of
    these as pre-bull, so they're dropped before spending a call on them. Unset threshold or no ADX = never."""
    lim = th.get("max_downtrend_adx")
    return bool(lim and t.get("adx") is not None and t["adx"] > lim and t.get("minus_di", 0) > t.get("plus_di", 0))


def classify(snap, th):
    """pre-bull / pre-bear / None."""
    return classify_ex(snap, th)[0]


def relevance(snap):
    """Ranking score: volume ratio x the bigger of the 1-day move (%) and RSI distance from 50 (/4, so RSI 22 ~ 7).
    ponytail: hand-picked blend, tune against 👍/👎 hit rates once there is feedback data."""
    t = snap["technicals"]
    return t["volume_ratio"] * max(abs(t.get("ret1d") or 0.0), abs(t["rsi"] - 50) / 4)


def top_picks(picks, n):
    """Most relevant n picks (n unset = all). Only these get an AI call."""
    ranked = sorted(picks, key=lambda p: p["score"], reverse=True)
    if n and len(ranked) > n:
        log.info("keeping top %d of %d picks, dropped: %s", n, len(ranked), ", ".join(p["ticker"] for p in ranked[n:]))
    return ranked[:n] if n else ranked


def screen(tickers, fetch, th, now=time.time):
    """fetch(ticker) -> snapshot. V1: snapshots older than ttl_seconds are dropped, never reused."""
    picks = []
    for tk in tickers:
        try:
            snap = fetch(tk)
        except SourceError as e:
            log.warning("skip %s: %s", tk, e)
            continue
        age = now() - snap["fetched_at"]
        if age > th["ttl_seconds"]:
            log.warning("skip %s: stale data (%.0fs > ttl)", tk, age)
            continue
        signal, trigger = classify_ex(snap, th, session_fraction(snap["fetched_at"]))
        if signal:
            picks.append({"ticker": tk, "signal": signal, "trigger": trigger, "score": relevance(snap), "snapshot": snap,
                          "family": family(snap["technicals"], signal, trigger)})
    return picks


TRADE_KEYS = ("take_profit_pct", "stop_loss_atr", "stop_loss_pct", "decision_horizon_days")


def watchlist_pick(ticker, snap, wl):
    """Long pick for a large, steady stock at RSI <= rsi_max, no volume rule; carries its own trade. None otherwise."""
    t = snap["technicals"]
    if t.get("rsi") is None or t["rsi"] > wl.get("rsi_max", 30):
        return None
    why = {"rsi_max": wl.get("rsi_max", 30), "take_profit_pct": wl.get("take_profit_pct", 3.0),
           "days": wl.get("decision_horizon_days", 10)}  # filled into prompts/why.json
    return {"ticker": ticker, "signal": "pre-bull", "trigger": "watchlist", "family": "reversion", "score": 0.0,
            "snapshot": snap, "why": why,
            "trade": {"signal": "pre-bull", **{k: wl[k] for k in TRADE_KEYS if k in wl}}}
