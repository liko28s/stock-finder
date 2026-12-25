"""Third call (review): the analysis model sees its first call and the decision model's answer and gives the final
action. V11 keep/reverse/none, V12 fallback, V2 citations, V8 logging, V10 thumbs on the final message."""
import json

import pytest

from stockfinder import evaluate, feedback, resend
from stockfinder.ai import AIError, Analyzer, parse_final
from stockfinder.calllog import CallLog
from stockfinder.telegram import Telegram, plain

from test_compat import AI, Bot, PipeHttp, Quotes, Reviewer, scan


def reply(action, signal, rsi=25.0):
    return json.dumps({"action": action, "signal": signal, "confidence": 0.6, "reasoning": f"rsi {rsi}",
                       "cited_metrics": {"rsi": rsi}})


@pytest.mark.parametrize("action,signal", [("keep", "pre-bear"), ("reverse", "pre-bull"), ("none", "pre-bull"),
                                           ("sideways", "neutral")])
def test_parse_final_rejects_action_signal_mismatch(action, signal):
    with pytest.raises(AIError):
        parse_final(reply(action, signal), "pre-bull")


def test_parse_final_accepts_consistent_replies():
    assert parse_final(reply("keep", "pre-bull"), "pre-bull")["action"] == "keep"
    assert parse_final(reply("reverse", "pre-bear"), "pre-bull")["signal"] == "pre-bear"
    assert parse_final(reply("none", "neutral"), "pre-bull")["signal"] == "neutral"


def test_keep_sends_final_block_after_decision():
    r = scan()
    text = plain(r.bot.sent[0]["text"])
    assert r.sent == 4 and len(r.reviews) == 4
    assert "AI analysis (initial)" in text and "Final decision: 🟢 PRE-BULL" in text and "keep the initial call" in text
    assert text.index("Decision model answer") < text.index("Final decision") < text.index("Latest news")
    assert "<first_analysis>" in r.reviews[0] and "probability_yes" in r.reviews[0]


def test_reverse_sends_opposite_signal_drops_table_and_is_rateable():
    state, seen = {"offset": None, "alerts": []}, {}
    r = scan(action="reverse", state=state, seen=seen)
    text = plain(r.bot.sent[0]["text"])
    assert r.sent == 4 and "#A #pre_bear" in text and "Screener signal: 🟢 PRE-BULL" in text
    assert "Final decision: 🔴 PRE-BEAR" in text and "sample trade" not in text and "👍 target hit" in text
    a = state["alerts"][0]
    assert a["signal"] == "pre-bear" and a["reasoning"].startswith("final") and a["review"]["action"] == "reverse"
    assert seen["A"] == "pre-bull" and scan(action="reverse", state=state, seen=seen).sent == 0  # handled today
    r.bot.react(a["id"], "👍")
    feedback.sync(state, Telegram("T", "42", r.bot), 5, Quotes(), Reviewer(), now=a["ts"])
    assert a["outcome"] == "tp" and a["postmortem"]


def test_none_sends_plain_message_without_thumbs_or_feedback():
    state, seen = {"offset": None, "alerts": []}, {}
    r = scan(action="none", state=state, seen=seen)
    text = plain(r.bot.sent[0]["text"])
    assert r.sent == 0 and len(r.bot.sent) == 4 and state["alerts"] == []
    assert "Final decision: ⚪ NEUTRAL" in text and "no action" in text and "👍" not in text
    assert seen["A"] == "pre-bull" and scan(action="none", state=state, seen=seen).bot.sent == []


def test_review_failure_falls_back_to_first_call():
    class Broken(PipeHttp):
        def post(self, url, json, timeout, headers=None):
            if "<first_analysis>" in json.get("messages", [{}, {}])[1].get("content", ""):
                return super().post(url, {**json, "messages": [{}, {"content": "x"}]}, timeout, headers)
            return super().post(url, json, timeout, headers)

    import test_compat
    orig, test_compat.PipeHttp = test_compat.PipeHttp, Broken
    try:
        r = scan()
    finally:
        test_compat.PipeHttp = orig
    text = plain(r.bot.sent[0]["text"])
    assert r.sent == 4 and "initial call stands" in text and "#A #pre_bull" in text and "👍" in text


def test_uncited_review_falls_back():
    class Uncited(PipeHttp):
        def post(self, url, json, timeout, headers=None):
            out = super().post(url, json, timeout, headers)
            if self.reviews and "decisions" not in url and "<first_analysis>" in json["messages"][1]["content"]:
                body = out.json()
                v = globals()["json"].loads(body["choices"][0]["message"]["content"])
                v["cited_metrics"], v["reasoning"] = {"rsi": 99.0}, "rsi 99"
                body["choices"][0]["message"]["content"] = globals()["json"].dumps(v)
            return out

    import test_compat
    orig, test_compat.PipeHttp = test_compat.PipeHttp, Uncited
    try:
        r = scan(action="reverse")
    finally:
        test_compat.PipeHttp = orig
    assert "#A #pre_bull" in plain(r.bot.sent[0]["text"]) and "initial call stands" in plain(r.bot.sent[0]["text"])


def logged_pick(tmp_path, action="reverse"):
    """One real pipeline pass with a call log, the way the scan writes calls.db and feedback.json."""
    import test_compat
    db, state = tmp_path / "calls.db", {"offset": None, "alerts": []}
    orig = test_compat.Analyzer
    test_compat.Analyzer = lambda *a: orig(*a, calls=CallLog(db))
    try:
        scan(action=action, state=state)
    finally:
        test_compat.Analyzer = orig
    return db, state


def test_review_is_logged_with_same_pick_id_and_scored(tmp_path):
    db, state = logged_pick(tmp_path)
    rows = evaluate.read(db)
    by = {}
    for r in rows:
        by.setdefault(r["pick_id"], []).append(r["process"])
    assert all(v == ["analysis", "decision", "hedge", "review"] for v in by.values()) and len(by) == 4
    rv = next(r for r in rows if r["process"] == "review")
    assert rv["valid"] == "valid" and rv["context"]["first"]["signal"] == "pre-bull" and rv["result"]["signal"] == "pre-bear"


def test_resend_rebuilds_from_log_and_sends_new_rateable_messages(tmp_path):
    db, state = logged_pick(tmp_path, action="keep")
    day = evaluate.read(db)[0]["ts"][:10]
    bot, http = Bot(), PipeHttp("pre-bull", "reverse")
    analyzer = Analyzer(AI, {"openrouter": "k"}, http, CallLog(db))
    cfg = type("C", (), {"alerts": {"chart_links": False}})()
    sent = resend.resend(cfg, analyzer, Telegram("T", "42", bot), state, db, day, quotes=None)
    assert sent == 4 and len(bot.sent) == 4 and http.prompts == []  # no new analysis: data and first call from the log
    assert len(http.reviews) == 4 and all("Final decision: 🔴 PRE-BEAR" in plain(m["text"]) for m in bot.sent)
    new = state["alerts"][4:]
    assert len(new) == 4 and all(a["signal"] == "pre-bear" and a["pick_id"] for a in new)
    assert resend.resend(cfg, analyzer, Telegram("T", "42", Bot()), state, db, day, quotes=None) == 4  # bypasses dedupe
