"""Explain what happened after an alert once the human reports the outcome (👍 TP / 👎 SL). The model sees the
data at signal time, the original reasoning, and the price path since; excursions are computed here, not by the model."""
import json
from datetime import datetime, timezone

from .ai import rounded
from .data import SourceError
from .prompts import load as load_prompt
from .telegram import clip, esc, tag

ICON = {"tp": "👍 target hit", "sl": "👎 stop hit"}


def excursions(signal, entry, bars):
    """Percent moves vs entry in the call's direction (bear: price falling is positive). Returns best/worst/last."""
    sign = 1 if signal == "pre-bull" else -1
    pct = lambda px: sign * (px - entry) / entry * 100
    best = max(bars, key=lambda b: pct(b["high"] if sign > 0 else b["low"]))
    worst = min(bars, key=lambda b: pct(b["low"] if sign > 0 else b["high"]))
    return {"mfe": pct(best["high"] if sign > 0 else best["low"]), "mfe_day": best["date"],
            "mae": pct(worst["low"] if sign > 0 else worst["high"]), "mae_day": worst["date"],
            "last": pct(bars[-1]["close"])}


INTRADAY, MAX_INTRADAY = "60m", 70  # hourly bars for the first ~10 sessions: enough to judge an early exit


def trade_of(alert, analyzer=None):
    """The trade the alert implied: the logged decision target, else today's settings applied to the signal-time data."""
    t = (alert.get("decision") or {}).get("target")
    if t and "take_profit_price" in t:
        return t
    if analyzer is not None and hasattr(analyzer, "target"):
        return analyzer.target(alert["snapshot"]["technicals"], alert["signal"])
    return None


def annotate(signal, entry, bars):
    """Each bar gets its best / worst / close move vs entry, in percent, in the call's direction."""
    sign = 1 if signal == "pre-bull" else -1
    pct = lambda px: round(sign * (px - entry) / entry * 100, 2)
    return [{**b, "best_pct": pct(b["high"] if sign > 0 else b["low"]), "worst_pct": pct(b["low"] if sign > 0 else b["high"]),
             "close_pct": pct(b["close"])} for b in bars]


def touches(signal, trade, bars):
    """When the path first reached the take profit and the stop: {take_profit, stop_loss, first}. A bar touching both
    can't be ordered from bars alone."""
    if not trade or "take_profit_price" not in trade:
        return None
    up = signal == "pre-bull"
    hit = lambda b, px, fav: (b["high"] >= px) if up == fav else (b["low"] <= px)
    tp = next((b["date"] for b in bars if hit(b, trade["take_profit_price"], True)), None)
    sl = next((b["date"] for b in bars if hit(b, trade["stop_loss_price"], False)), None)
    first = ("neither" if not (tp or sl) else "take profit" if sl is None or (tp and tp < sl)
             else "stop loss" if tp is None or sl < tp else "same bar, order unknown")
    return {"take_profit": tp, "stop_loss": sl, "first": first}


def build_prompt(alert, bars, now_tech, prompts="a", hourly=None, trade=None):
    snap = alert["snapshot"]
    entry = snap["technicals"]["close"]
    hit = touches(alert["signal"], trade, hourly or bars)
    levels = ("not available" if not trade else json.dumps(
        {k: trade.get(k) for k in ("side", "take_profit_pct", "take_profit_price", "stop_loss_pct", "stop_loss_price",
                                   "stop_basis", "horizon_trading_days") if trade.get(k) is not None}
        | {"first_touch": hit}, indent=1))
    return load_prompt("postmortem", prompts).format(
        indicators=load_prompt("indicators", prompts), ticker=alert["ticker"], signal=alert["signal"], confidence=alert.get("confidence"),
        sent=datetime.fromtimestamp(alert["ts"], timezone.utc).strftime("%Y-%m-%d %H:%M UTC"), entry=round(entry, 2),
        reasoning=alert.get("reasoning", "n/a"),
        signal_data=json.dumps({"fundamentals": rounded(snap["fundamentals"]), "technicals": rounded(snap["technicals"])}, indent=1),
        outcome=ICON[alert["outcome"]], trade=levels, bars=json.dumps(annotate(alert["signal"], entry, bars)),
        hourly=json.dumps(annotate(alert["signal"], entry, hourly[:MAX_INTRADAY])) if hourly else "not available",
        now_data=json.dumps(rounded(now_tech), indent=1), **excursions(alert["signal"], entry, bars))


def analyze(alert, yahoo, analyzer):
    """Raises SourceError/AIError; caller retries next scan. Hourly bars are an extra: missing ones don't block."""
    bars = yahoo.path(alert["ticker"], alert["ts"])
    try:
        hourly = yahoo.path(alert["ticker"], alert["ts"], INTRADAY)
    except (SourceError, TypeError):
        hourly = None
    trade = trade_of(alert, analyzer)
    prompt = build_prompt(alert, bars, yahoo.technicals(alert["ticker"]), getattr(analyzer, "prompt_set", "a"), hourly, trade)
    pm = analyzer.postmortem(prompt, alert["ticker"], {"alert_id": alert.get("id"), "alert_pick_id": alert.get("pick_id"),
                                                       "outcome": alert["outcome"]})
    if not trade or "take_profit_price" not in trade:
        return pm
    keep = ("take_profit_pct", "take_profit_price", "stop_loss_pct", "stop_loss_price", "horizon_trading_days")
    return {**pm, "trade": {**{k: trade.get(k) for k in keep}, "first_touch": touches(alert["signal"], trade, hourly or bars)}}


def format_message(alert, pm):
    adj = "".join(f"\n• {esc(clip(a, 300))}" for a in pm["adjustments"])
    parts = [f"📊 <b>{esc(alert['ticker'])} · post-mortem</b>\n{esc(tag(alert['ticker']))} {esc(tag(alert['signal']))}",
             f"🎯 <b>Result: {ICON[alert['outcome']]}</b>\n• <b>Signal:</b> {esc(alert['signal'].upper())}"]
    if t := pm.get("trade"):
        ft = t.get("first_touch") or {}
        parts[-1] += (f"\n• <b>Take profit:</b> {t['take_profit_pct']:g}% at {t['take_profit_price']:.2f}"
                      f"{' · touched ' + esc(ft['take_profit']) if ft.get('take_profit') else ' · not touched'}"
                      f"\n• <b>Stop loss:</b> {t['stop_loss_pct']:g}% at {t['stop_loss_price']:.2f}"
                      f"{' · touched ' + esc(ft['stop_loss']) if ft.get('stop_loss') else ' · not touched'}"
                      + (f"\n• <b>First touched:</b> {esc(ft['first'])}" if ft.get("first") else ""))
    parts.append(f"🧠 <b>AI review</b>\n• <b>Assessment:</b> {pm['assessment'].replace('_', ' ')}\n"
                 f"• <b>Model:</b> <code>{esc(pm.get('model', 'n/a'))}</code>\n\n{esc(clip(pm['what_happened'], 1500))}")
    if pm.get("exit_review"):
        parts.append(f"🚪 <b>Exit timing</b>\n{esc(clip(pm['exit_review'], 700))}")
    if pm.get("level_review"):
        lv = pm.get("suggested_levels") or {}
        sug = " · ".join(f"{label} {lv[k]:g}%" for k, label in (("take_profit_pct", "TP"), ("stop_loss_pct", "SL"))
                         if lv.get(k) is not None)
        parts.append(f"📏 <b>TP / SL review</b>\n{esc(clip(pm['level_review'], 700))}"
                     + (f"\n• <b>Suggested for similar setups:</b> {sug}" if sug else ""))
    if adj:
        parts.append(f"🧪 <b>Worth testing</b>{adj}")
    parts.append("<i>Advisory only.</i>")
    return "\n\n".join(parts)
