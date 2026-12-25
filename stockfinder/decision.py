"""Second opinion: after the usual analysis, a decision model (OpenRouter Decisions API: no text, just a probability)
judges that result against the latest news. Advisory extra: it never raises and never blocks a message."""
import json
import logging
import re
import time
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from math import exp, pi, sin

import requests

from .prompts import load as load_prompt

URL = "https://openrouter.ai/api/alpha/decisions"  # alpha: shape may change
RSS = "https://feeds.finance.yahoo.com/rss/2.0/headline"
MODELS = ["perplexity/pplx-decider-v1.3:free", "perplexity/pplx-decider-flash-v1.3:free"]
ALIASES = {"NVDA": "nvidia"}  # ponytail: one known company name; others match by ticker, else newest feed item

TEMPLATES = ("decision.json", "indicators")  # what the prompt hash covers

log = logging.getLogger(__name__)


def latest_news(ticker, http=requests):
    """Newest Yahoo Finance headline-RSS item that mentions the ticker/company, as one text line. The feed is
    unsorted and mixes in other names, so filter then take max pubDate."""
    r = http.get(RSS, params={"s": ticker, "region": "US", "lang": "en-US"}, headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
    r.raise_for_status()
    items = [{c.tag: re.sub(r"<[^>]+>", "", c.text or "").strip() for c in it} for it in ET.fromstring(r.content).iter("item")]
    items = [i for i in items if i.get("title") and i.get("pubDate")]
    if not items:
        raise ValueError("news feed empty")
    want = rf"\b({re.escape(ticker)}{'|' + ALIASES[ticker] if ticker in ALIASES else ''})\b"
    hit = [i for i in items if re.search(want, i["title"] + " " + i.get("description", ""), re.I)]
    n = max(hit or items, key=lambda i: parsedate_to_datetime(i["pubDate"]))
    text = f"[{n['pubDate']}] {n['title']}. {n.get('description', '')}"[:700]
    return text.replace("<", " ").replace(">", " ")  # prompts delimit data with tags: the feed must not close them


def safe_news(ticker, http=requests):
    try:
        return latest_news(ticker, http)
    except (requests.RequestException, ET.ParseError, ValueError, TypeError) as e:
        return f"unavailable ({type(e).__name__})"


def chance(tp, sl, vol, days):
    """Probability that a driftless random walk with daily volatility `vol` % touches +tp before -sl within `days`
    (two-barrier first passage, Fourier series). Longer windows tend to sl / (tp + sl)."""
    width = tp + sl
    k = (pi * vol / width) ** 2 * days / 2
    series = sum(2 * (-1) ** n / (n * pi) * sin(n * pi * sl / width) * exp(-n * n * k) for n in range(1, 400))
    return min(1.0, max(0.0, sl / width + series))


def levels(close, long, tp, sl, atr_mult=None, atr=None):
    """(take profit price, stop price): stop = atr_mult x atr_pct capped at sl %, else sl %. Unrounded (study)."""
    if atr_mult and atr:
        sl = min(sl, round(atr_mult * atr, 1))
    sign = 1 if long else -1
    return close * (1 + sign * tp / 100), close * (1 - sign * sl / 100)


def position(account, side, tp, sl):
    """Size so that a stop-out costs at most risk_pct of the budget, fees included, capped at max_position_pct.
    Long = real stock (fixed fee each way); short = CFD (spread % each way; overnight fees not modelled).
    break_even = win rate this trade needs to make money after fees."""
    budget = account["budget_usd"]
    risk, cap = budget * account.get("risk_pct", 1.0) / 100, budget * account.get("max_position_pct", 50) / 100
    if side == "short":
        fixed, spread, kind = 0.0, 2 * account.get("cfd_spread_pct", 0.15), "CFD"
    else:
        fixed, spread, kind = 2 * account.get("fee_per_side_usd", 1.0), 0.0, "stock"
    size = max(0.0, min(cap, (risk - fixed) / ((sl + spread) / 100)))
    fees = fixed + size * spread / 100
    win, loss = size * tp / 100 - fees, size * sl / 100 + fees
    return {"size_usd": round(size), "instrument": kind, "fees_usd": round(fees, 2), "win_usd": round(win, 2),
            "loss_usd": round(loss, 2), "break_even": round(loss / (win + loss), 2) if win > 0 else 1.0}


def target(technicals, signal, days=5, tp=4.0, sl=3.0, atr_mult=None, account=None):
    """The concrete trade the decision model judges: take profit `tp` % before the stop loss, in the call's direction
    (pre-bear = short). With atr_mult the stop is atr_mult x the stock's daily range (atr_pct), capped at `sl` %, so a
    calm stock gets a tight stop and a wild one the cap; without it (or without ATR) the stop is `sl` %.
    chance_base_rate gives the model its starting point instead of letting it guess."""
    side = "short" if signal == "pre-bear" else "long"
    sign = 1 if side == "long" else -1
    close, vol, atr = technicals.get("close"), technicals.get("vol20"), technicals.get("atr_pct")
    basis = "fixed"
    if atr_mult and atr:
        sl, basis = min(sl, round(atr_mult * atr, 1)), f"{atr_mult:g}x ATR, max {sl:g}%"
    out = {"side": side, "take_profit_pct": tp, "stop_loss_pct": sl, "stop_basis": basis, "horizon_trading_days": days,
           "break_even": round(sl / (tp + sl), 2)}  # win rate needed not to lose: YES only above it
    if close:
        out |= {"take_profit_price": round(close * (1 + sign * tp / 100), 2),
                "stop_loss_price": round(close * (1 - sign * sl / 100), 2)}
    if vol:
        out["chance_base_rate"] = round(chance(tp, sl, vol, days), 2)
    if account and account.get("budget_usd"):
        out["position"] = position(account, side, tp, sl)
        out["break_even"] = out["position"]["break_even"]  # fees included: what YES must beat
    return out


def spec(trade, override=None):
    """target() kwargs from the [trade] config (V15) plus per-pick overrides (watchlist). Defaults = config.TRADE_DEFAULTS."""
    c = {"take_profit_pct": 4.0, "stop_loss_pct": 8.0, "stop_loss_atr": 2.0, "decision_horizon_days": 5,
         **(trade or {}), **(override or {})}  # stop_loss_atr = 0: fixed stop
    return {"days": c["decision_horizon_days"], "tp": c["take_profit_pct"], "sl": c["stop_loss_pct"],
            "atr_mult": c.get("stop_loss_atr")}


def settle(long, entry, tp_price, sl_price, bars, days):
    """V15 label: bars = [(high, low, close)] strictly after entry. ("tp" | "sl" | "timeout" | None if the window
    isn't over yet, % in the trade's direction). Stop checked first: both touched the same bar = "sl"."""
    sign = 1 if long else -1
    pct = lambda px: round(sign * (px / entry - 1) * 100, 6)
    for high, low, _ in bars[:days]:
        if (low <= sl_price) if long else (high >= sl_price):
            return "sl", pct(sl_price)
        if (high >= tp_price) if long else (low <= tp_price):
            return "tp", pct(tp_price)
    return ("timeout", pct(bars[days - 1][2])) if len(bars) >= days else (None, None)


def decide(models, key, ticker, data, first, news, goal, http=requests, prompts="a", record=None):
    """{question, target, news, model, answer, probability}, or {question, target, news, error} when every model fails."""
    spec = json.loads(load_prompt("decision.json", prompts))
    question = spec["question"].format(symbol=ticker, side=goal["side"], tp=goal["take_profit_pct"],
                                       sl=goal["stop_loss_pct"], days=goal["horizon_trading_days"])
    spec["instructions"]["indicator_guide"] = load_prompt("indicators", prompts)
    state = {"ticker": ticker, "target": goal, **data, "first_analysis": first, "latest_news": news}
    for k in spec.get("state_omit", []):  # A/B: a set can withhold parts of the state (e.g. the first analysis)
        state.pop(k, None)
    body = {"state": state,
            "questions": {"gain": {"type": "noul", "instructions": {"question": question, **spec["instructions"]},
                                   "criteria": spec["criteria"]}}}
    out, errors = {"question": question, "target": goal, "news": news}, []
    for model in models:
        request, t0 = {"model": model, **body}, time.monotonic()
        trace = {"request": request}
        try:
            r = http.post(URL, headers={"Authorization": f"Bearer {key}"}, json=request, timeout=60)
            r.raise_for_status()
            trace["response"] = r.json()
            p = trace["response"]["answers"]["gain"]["noul"]
            if isinstance(p, bool) or not isinstance(p, (int, float)) or not 0 <= p <= 1:
                raise ValueError("bad probability")
        except (requests.RequestException, ValueError, KeyError, TypeError) as e:
            code = getattr(getattr(e, "response", None), "status_code", None)
            reason = type(e).__name__ + (f" HTTP {code}" if code else "")
            if record:
                record(model, trace, time.monotonic() - t0, error=reason)
            errors.append(f"{model}: {reason}")
            log.warning("%s: decision model failed (%s)", ticker, errors[-1])
            continue
        result = {"model": model, "probability": float(p), "answer": p >= max(0.5, goal.get("break_even", 0.5))}
        if record:
            record(model, trace, time.monotonic() - t0, result=result)
        log.info("%s: decision model=%s probability=%.2f", ticker, model, p)
        return {**out, **result}
    return {**out, "error": "; ".join(errors)}
