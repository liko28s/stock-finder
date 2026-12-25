"""Human feedback loop: 👍 on an alert = target (TP) hit, 👎 = stop (SL) hit. Reactions are polled from
Telegram, stored per alert, and summarised as a hit rate. Advisory only (V5): nothing here trades."""
import json
import logging
import time
from pathlib import Path

from datetime import datetime, timezone

from . import decision, postmortem
from .ai import AIError
from .data import SourceError
from .telegram import NotifyError, esc, tag

log = logging.getLogger(__name__)
OUTCOME = {"👍": "tp", "👎": "sl"}
DAY = 86400


def load(path="feedback.json"):
    p = Path(path)
    return json.loads(p.read_text()) if p.exists() else {"offset": None, "alerts": []}


def save(state, path="feedback.json"):
    Path(path).write_text(json.dumps(state, indent=1))


def _final(verdict):
    """The review that decided the alert; an advisory one (watchlist) didn't, so the AI analysis stays the record."""
    rv = verdict.get("review") or {}
    return {} if rv.get("advisory") else rv


def record(state, message_id, ticker, signal, now=None, pick=None, verdict=None):
    """pick/verdict kept so the post-mortem can replay the signal-time data and reasoning."""
    if message_id is not None:
        state["alerts"].append({"id": message_id, "ticker": ticker, "signal": signal,
                                "ts": time.time() if now is None else now, "outcome": None, "reminder_id": None,
                                "snapshot": pick and pick["snapshot"],
                                "reasoning": verdict and (_final(verdict).get("reasoning") or verdict["reasoning"]),
                                "confidence": verdict and (_final(verdict).get("confidence") or verdict["confidence"]),
                                "model": verdict and (_final(verdict).get("model") or verdict.get("model")),
                                "scenarios": verdict and verdict.get("scenarios"),
                                "pick_id": pick and pick.get("pick_id"), "decision": verdict and verdict.get("decision"),
                                "review": verdict and verdict.get("review"),
                                "family": pick and pick.get("family"), "trade": pick and pick.get("trade"),
                                "auto": None, "postmortem": None})


def apply_reactions(state, updates):
    """Update outcomes from message_reaction updates; reactions on the alert or its reminder both count.
    Last reaction wins; removing it clears the outcome; unrelated emoji are ignored. Returns changes made."""
    changed = 0
    for u in updates:
        if "update_id" in u:
            state["offset"] = u["update_id"] + 1
        mr = u.get("message_reaction")
        if not mr:
            continue
        alert = next((a for a in state["alerts"] if mr["message_id"] in (a["id"], a["reminder_id"])), None)
        if alert is None:
            continue
        emojis = [r.get("emoji") for r in mr.get("new_reaction", [])]
        new = next((OUTCOME[e] for e in emojis if e in OUTCOME), None)
        if new is None and emojis:
            continue
        if alert["outcome"] != new:
            alert["outcome"], alert["postmortem"], changed = new, None, changed + 1  # new outcome -> redo review
    return changed


def remind_due(state, tg, days, now=None):
    """One reminder reply per unresolved alert older than `days`. Returns how many sent."""
    now, sent = (time.time() if now is None else now), 0
    for a in state["alerts"]:
        if a["outcome"] or a["reminder_id"] or now - a["ts"] < days * DAY:
            continue
        try:
            a["reminder_id"] = tg.reply(a["id"], f"⏰ <b>{esc(a['ticker'])} · follow-up</b>\n{esc(tag(a['ticker']))} {esc(tag(a['signal']))}\n\n"
                                                 f"{days} days since the <b>{esc(a['signal'])}</b> alert. Did it play out?"
                                                 "\n\n👍 target hit\n👎 stop hit")
            sent += 1
        except NotifyError as e:
            log.error("%s: reminder failed: %s", a["ticker"], e)
    return sent


def review_resolved(state, tg, yahoo, analyzer):
    """Post-mortem for every alert with an outcome but no review yet; failures retry next scan."""
    done = 0
    for a in state["alerts"]:
        if not a["outcome"] or a["postmortem"] or not a.get("snapshot"):
            continue
        try:
            pm = postmortem.analyze(a, yahoo, analyzer)
            tg.reply(a["id"], postmortem.format_message(a, pm))
            a["postmortem"] = pm
            done += 1
        except (SourceError, AIError, NotifyError) as e:
            log.error("%s: post-mortem failed, will retry: %s", a["ticker"], e)
    return done


def label(state, yahoo, trade=None, now=None):
    """V15/V19: settle every unlabeled alert on its price path against its trade (config [trade] + the pick's own,
    e.g. watchlist): alert["auto"] = {outcome tp|sl|timeout, ret %, prices}. Still-open windows wait for a later
    scan. This is the outcome evaluation trusts; 👍/👎 stays as a second, human label. Returns how many settled."""
    done = 0
    for a in state["alerts"]:
        if a.get("auto") or not a.get("snapshot") or a["signal"] not in ("pre-bull", "pre-bear"):
            continue
        t, now_ = a["snapshot"]["technicals"], time.time() if now is None else now
        override = {k: v for k, v in (a.get("trade") or {}).items() if k != "signal"}
        if now_ - a["ts"] < decision.spec(trade, override)["days"] * DAY:  # window can't be over yet: no fetch
            continue
        goal = decision.target(t, a["signal"], **decision.spec(trade, override))
        day = datetime.fromtimestamp(a["ts"], timezone.utc).date().isoformat()
        try:
            bars = [(b["high"], b["low"], b["close"]) for b in yahoo.path(a["ticker"], a["ts"]) if b["date"] > day]
        except SourceError as e:
            log.warning("%s: outcome label waits (%s)", a["ticker"], e)
            continue
        out, ret = decision.settle(goal["side"] == "long", t["close"], goal["take_profit_price"], goal["stop_loss_price"],
                                   bars, goal["horizon_trading_days"])
        if out:
            a["auto"] = {"outcome": out, "ret": ret, "take_profit_price": goal["take_profit_price"],
                         "stop_loss_price": goal["stop_loss_price"], "days": goal["horizon_trading_days"]}
            done += 1
    return done


def sync(state, tg, review_after_days, yahoo=None, analyzer=None, now=None):
    """Poll reactions, review resolved alerts, then nudge for overdue ones. Poll failure is logged, never fatal."""
    try:
        apply_reactions(state, tg.reaction_updates(state["offset"]))
    except NotifyError as e:
        log.error("reaction poll failed: %s", e)
    if yahoo and analyzer:
        review_resolved(state, tg, yahoo, analyzer)
    return remind_due(state, tg, review_after_days, now)


def summary(state):
    """Per signal: reaction tp / sl / pending counts and hit rate = tp / (tp + sl); plus the price-path labels
    (V19, primary): auto = {tp, sl, timeout} counts and mean % per settled trade. Also per family (V17)."""
    rows = {}
    for a in state["alerts"]:
        for key in (a["signal"], f"{a['signal']} / {a.get('family') or 'n/a'}"):
            r = rows.setdefault(key, {"tp": 0, "sl": 0, "pending": 0, "auto": {"tp": 0, "sl": 0, "timeout": 0}, "rets": []})
            r[a["outcome"] or "pending"] += 1
            if auto := a.get("auto"):
                r["auto"][auto["outcome"]] += 1
                r["rets"].append(auto["ret"])
    for r in rows.values():
        done = r["tp"] + r["sl"]
        r["hit_rate"] = r["tp"] / done if done else None
        rets = r.pop("rets")
        r["auto_mean"] = sum(rets) / len(rets) if rets else None
    return rows


def main(path="feedback.json"):
    for sig, r in sorted(summary(load(path)).items()):
        rate = "n/a" if r["hit_rate"] is None else f"{r['hit_rate']:.0%}"
        au, mean = r["auto"], "n/a" if r["auto_mean"] is None else f"{r['auto_mean']:+.2f}%"
        print(f"{sig}: price path tp {au['tp']} sl {au['sl']} timeout {au['timeout']} mean {mean} · "
              f"reactions 👍 {r['tp']}  👎 {r['sl']}  pending {r['pending']}  hit rate {rate}")


if __name__ == "__main__":
    main()
