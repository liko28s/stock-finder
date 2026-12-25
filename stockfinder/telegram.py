import html
import re
import time

import requests

from . import scenarios

LIMIT = 4096  # Bot API max text length
SIGNALS = {"pre-bull", "pre-bear"}


class NotifyError(Exception):
    """Message refused (V3) or delivery failed."""


ICON = {"pre-bull": "🟢", "pre-bear": "🔴"}


def tag(text):
    """Telegram hashtag: letters/digits/underscore only (BRK-B -> #BRK_B), searchable in chat."""
    return "#" + re.sub(r"\W", "_", text)


def esc(x):
    """Every dynamic string goes through this: messages are sent as Telegram HTML."""
    return html.escape(str(x))


def clip(text, n=1500):
    text = str(text).strip()
    return text if len(text) <= n else text[:n - 1] + "…"


def plain(text):
    """HTML message -> readable text, for the console and for oversize messages."""
    text = re.sub(r'<a href="([^"]*)">([^<]*)</a>', r"\2: \1", text)
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def content(text):
    """sendMessage text fields. Cutting HTML would break tags, so an oversize message goes as truncated plain text."""
    if len(plain(text)) > LIMIT:
        return {"text": plain(text)[:LIMIT]}
    return {"text": text, "parse_mode": "HTML"}


def news_block(news):
    return f"📰 <b>Latest news evaluated</b>\n{esc(clip(news, 500))}"


def position_lines(t):
    p = t.get("position")
    if not p:
        return ""
    cfd = " (CFD: overnight fees not included)" if p["instrument"] == "CFD" else ""
    return (f"\n• <b>Suggested position:</b> {p['size_usd']:,} USD {p['instrument']}{cfd}"
            f"\n• <b>Net at take profit:</b> +{p['win_usd']:.2f} USD · <b>at stop:</b> −{p['loss_usd']:.2f} USD"
            f" (fees {p['fees_usd']:.2f} USD)")


def decision_block(d, hedge=False):
    text = f"⚖️ <b>Decision model answer{' (Hedge)' if hedge else ''}</b>\n<i>{esc(d['question'])}</i>\n"
    if "error" in d:
        return text + "• <b>Answer:</b> ⚠️ not available (decision models failed)"
    t = d["target"]
    base = f" (chance alone: {t['chance_base_rate']:.0%})" if "chance_base_rate" in t else ""
    fees = " after fees" if "position" in t else ""
    need = f"\n• <b>Min. win rate needed:</b> {max(0.5, t['break_even']):.0%} (to be profitable{fees})" if "break_even" in t else ""
    levels = "".join(f"\n• <b>{label}:</b> {t[k + '_pct']:g}%" + (f" at {t[k + '_price']:.2f}" if k + "_price" in t else "")
                     + (f" ({esc(t['stop_basis'])})" if k == "stop_loss" and t.get("stop_basis", "fixed") != "fixed" else "")
                     for k, label in (("take_profit", "Take profit"), ("stop_loss", "Stop loss")))
    return (text + f"• <b>Answer:</b> {'✅ YES' if d['answer'] else '❌ NO'}\n"
            f"• <b>Probability of success:</b> {d['probability']:.0%}{base}{need}\n"
            f"• <b>Trade:</b> {t['side']}, {t['horizon_trading_days']} trading days{levels}\n"
            f"• <b>Model:</b> <code>{esc(d['model'])}</code>" + position_lines(t))


def bullets(rows):
    return "".join(f"\n• <b>{label}:</b> {value}" for label, value in rows)


def signal_block(signal, pick):
    """The deterministic side: why the screener flagged the ticker and, with a study, what the backtested rules say."""
    t = pick.get("snapshot", {}).get("technicals", {})
    label = {"momentum": "momentum (big move on high volume)", "watchlist": "watchlist dip (large, steady stock)"}
    rows = [("Trigger", label.get(pick.get("trigger"), "RSI extreme or moving-average cross"))] if pick.get("trigger") else []
    rows += [(label, fmt.format(t[k])) for k, label, fmt in
             (("rsi", "RSI", "{:.1f}"), ("ret1d", "1-day move", "{:+.1f}%"), ("volume_ratio", "Volume", "{:.1f}x average"))
             if k in t]
    if st := pick.get("study"):
        rows.append(("Backtest rule signal", esc(st["rule_signal"])))
        rows += [(f"{side.title()} votes", esc(", ".join(st["votes"][side]) or "none")) for side in ("bull", "bear")]
    return f"🎯 <b>Screener signal: {ICON.get(signal, '')} {esc(signal.upper())}</b>" + bullets(rows)


def study_blocks(st):
    """Backtest record and rules, when the pick has a study."""
    bt, today = st["bt"], st["today"]
    ci = bt.get("ci")
    stats = [("Per trade (net)", f"{bt.get('expectancy', 0):+.2f}%" + (f" (90% CI {ci[0]:+.2f} to {ci[1]:+.2f})" if ci else "")
              + f" · {bt.get('n', 0)} trades"),
             ("Max drawdown", f"{bt.get('maxdd', 0):.1f}%"),
             ("Strategy", f"{bt['strategy']:+.1f}%"), ("Buy &amp; hold", f"{bt['buyhold']:+.1f}%"),
             ("In the market", f"{bt['exposure']:.0%} of periods"), ("Hit rate", f"{bt['hit']:.0%}")]
    stats += [(f"{f.title()} rules", f"{b['expectancy']:+.2f}%/trade · {b['n']} trades")
              for f, b in st.get("families", {}).items() if b["n"]]
    rules = "\n\n".join(f"📐 <b>{side.title()} rules</b>" + ("".join(f"\n• {esc(r)}" for r in st["chosen"][side]) or "\n• none")
                        for side in ("bull", "bear"))
    return [f"🧪 <b>Backtest</b> (walk-forward out-of-sample, {bt['days']} days"
            + (", exploratory rules only" if st.get("exploratory") else "") + ")" + bullets(stats)
            + f"\n{esc(today[0].upper() + today[1:])}", rules]


ACTION_LABEL = {"keep": "keep the initial call", "reverse": "reverse to the opposite trade", "none": "no action, stand aside"}


def review_block(signal, rv):
    if rv.get("advisory"):
        note = "\n<i>Sent on the watchlist rule; the AI, decision model and review are advisory.</i>"
        if "error" in rv:
            return "🏁 <b>AI review (advisory): unavailable</b>" + note
        rows = [("Action", ACTION_LABEL[rv["action"]]), ("Confidence", f"{rv['confidence']:.0%}"),
                ("Model", rv.get("model") and f"<code>{esc(rv['model'])}</code>")]
        return (f"🏁 <b>AI review (advisory): {ICON.get(rv['signal'], '⚪')} {esc(rv['signal'].upper())}</b>"
                + bullets([r for r in rows if r[1]]) + f"\n\n{esc(clip(rv['reasoning']))}" + note)
    if "error" in rv:
        return "🏁 <b>Final decision: initial call stands</b>\n• <b>Review:</b> ⚠️ unavailable"
    rows = [("Action", ACTION_LABEL[rv["action"]]), ("Confidence", f"{rv['confidence']:.0%}"),
            ("Model", rv.get("model") and f"<code>{esc(rv['model'])}</code>")]
    return (f"🏁 <b>Final decision: {ICON.get(signal, '⚪')} {esc(signal.upper())}</b>" + bullets([r for r in rows if r[1]])
            + f"\n\n{esc(clip(rv['reasoning']))}")


def format_pick(ticker, signal, reasoning, confidence=None, source=None, model=None, links=None, scn=None, react=True,
                decision=None, pick=None, review=None):
    """One layout for every bull/bear message; sections without data (decision, backtest, sample trade) are left out."""
    pick = pick or {}
    st, t = pick.get("study"), pick.get("snapshot", {}).get("technicals", {})
    when = pick.get("date") or (time.strftime("%Y-%m-%d", time.localtime(ts)) if
                                (ts := pick.get("snapshot", {}).get("fetched_at")) else None)
    sub = " · ".join(x for x in (when and esc(when), "close" in t and f"close {t['close']:.2f}") if x)
    head = (f"📊 <b>{esc(ticker)} · bull/bear {'study' if st else 'alert'}</b>\n{esc(tag(ticker))} {tag(signal)}"
            + (f"\n{sub}" if sub else ""))
    first = (review or {}).get("initial", {}).get("signal") or signal
    facts = [(k, v) for k, v in (("Call", f"{ICON.get(first, '')} {esc(first.upper())}"),
                                 ("Confidence", None if confidence is None else f"{confidence:.0%}"),
                                 ("Model", model and f"<code>{esc(model)}</code>"), ("Data", source and esc(source))) if v]
    label = "AI analysis (initial)" if review else "AI analysis"
    parts = [head, signal_block(pick.get("signal", signal), pick), f"🧠 <b>{label}</b>{bullets(facts)}\n\n{esc(clip(reasoning))}"]
    if decision:
        parts.append(decision_block(decision))
        if decision.get("hedge"):
            parts.append(decision_block(decision["hedge"], True))
    if review:
        parts.append(review_block(signal, review))
    if news := (decision or {}).get("news") or pick.get("news"):
        parts.append(news_block(news))
    if st:
        parts += study_blocks(st)
    if scn:
        parts.append(scenarios.lines(scn, signal))
    if links:
        urls = " · ".join(f'{icon} <a href="{esc(links[k])}">{label}</a>' for k, icon, label in
                          (("chart", "📈", "Chart"), ("tradingview", "🔗", "TradingView")) if links.get(k))
        parts.append(f"🔔 <b>Alert</b>\n• <b>Time:</b> {esc(links['when'])}\n• <b>Price:</b> {links['price']:.2f}"
                     + (f"\n{urls}" if urls else ""))
    if react:
        parts.append("<b>React to this message</b>\n👍 target hit\n👎 stop hit")
    parts.append("<i>Advisory only, not a trade order.</i>")
    return "\n\n".join(parts)


def check(ticker, signal, reasoning):
    """V3: no alert without a pre-bull/pre-bear classification and non-empty reasoning."""
    if signal not in SIGNALS:
        raise NotifyError(f"refusing to send {ticker}: signal {signal!r} is not pre-bull/pre-bear")
    if not (reasoning or "").strip():
        raise NotifyError(f"refusing to send {ticker}: no reasoning")


class Console:
    """Prints alerts to stdout instead of Telegram (no bot token set, or --console). No reactions, so no feedback loop."""

    def send_pick(self, pick, verdict):
        check(pick["ticker"], verdict["signal"], verdict["reasoning"])
        self.send_text(format_pick(pick["ticker"], verdict["signal"], verdict["reasoning"], verdict["confidence"],
                                   pick["snapshot"]["source"], verdict.get("model"), pick.get("links"),
                                   verdict.get("scenarios"), react=False, decision=verdict.get("decision"), pick=pick,
                                   review=verdict.get("review")))
        return None  # no message id: feedback.record skips it

    def send_text(self, text):
        print(plain(text), "\n" + "-" * 60, flush=True)


class Telegram:
    def __init__(self, token, chat_id, http=requests):
        self.api = f"https://api.telegram.org/bot{token}/"  # token in URL: never log/raise it
        self.url = self.api + "sendMessage"
        self.chat_id, self.http = chat_id, http

    def send(self, ticker, signal, reasoning, confidence=None, source=None, model=None, links=None, scn=None,
             decision=None, pick=None, review=None):
        """V3: refuses without a pre-bull/pre-bear classification and non-empty reasoning. Returns message_id."""
        check(ticker, signal, reasoning)
        try:
            r = self.http.post(self.url, json={"chat_id": self.chat_id, **content(format_pick(
                ticker, signal, reasoning, confidence, source, model, links, scn, decision=decision, pick=pick, review=review))}, timeout=15)
            r.raise_for_status()
            body = r.json()
            ok = body.get("ok")
        except (requests.RequestException, ValueError) as e:
            raise NotifyError(f"telegram send failed for {ticker}: {type(e).__name__}") from e
        if not ok:
            raise NotifyError(f"telegram rejected message for {ticker}")
        return (body.get("result") or {}).get("message_id")

    def send_pick(self, pick, verdict):
        return self.send(pick["ticker"], verdict["signal"], verdict["reasoning"], verdict["confidence"],
                         pick["snapshot"]["source"], verdict.get("model"), pick.get("links"), verdict.get("scenarios"),
                         verdict.get("decision"), pick, verdict.get("review"))

    def _post(self, method, payload, what):
        try:
            r = self.http.post(self.api + method, json=payload, timeout=40)
            r.raise_for_status()
            body = r.json()
        except (requests.RequestException, ValueError) as e:
            raise NotifyError(f"telegram {what} failed: {type(e).__name__}") from e
        if not body.get("ok"):
            raise NotifyError(f"telegram rejected {what}")
        return body["result"]

    def reply(self, message_id, text):
        """Follow-up under an earlier alert (not a pick, so V3 doesn't apply). Returns message_id."""
        res = self._post("sendMessage", {"chat_id": self.chat_id, **content(text),
                                         "reply_to_message_id": message_id}, "reply")
        return res.get("message_id")

    def reaction_updates(self, offset=None):
        """Emoji reactions on our messages since offset, from this chat only."""
        res = self._post("getUpdates", {"offset": offset, "timeout": 0, "allowed_updates": ["message_reaction"]},
                         "getUpdates")
        return [u for u in res if str(u.get("message_reaction", {}).get("chat", {}).get("id")) == str(self.chat_id)
                or "message_reaction" not in u]

    def send_text(self, text):
        """Status message (digest/debug/study), HTML with dynamic parts escaped; picks must go through send() (V3)."""
        try:
            r = self.http.post(self.url, json={"chat_id": self.chat_id, **content(text)}, timeout=15)
            r.raise_for_status()
            ok = r.json().get("ok")
        except (requests.RequestException, ValueError) as e:
            raise NotifyError(f"telegram send failed: {type(e).__name__}") from e
        if not ok:
            raise NotifyError("telegram rejected status message")
