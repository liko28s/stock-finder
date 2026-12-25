"""Compatibility with the existing feedback loop: every bull/bear message (screener and study) can be rated with
👍/👎, gets reminders and post-mortems, and old feedback.json records keep working."""
import json
import logging
from datetime import datetime
from types import SimpleNamespace

import pandas as pd
import pytest

from stockfinder import feedback, study
from stockfinder.ai import Analyzer
from stockfinder.run import deliver, open_state, run
from stockfinder.telegram import LIMIT, Telegram, format_pick, plain

from test_finnhub import Resp
from test_run import GOOD, TH, Src

NOCHART = SimpleNamespace(alerts={"chart_links": False})
SNAP = {"source": "yahoo", "fetched_at": 1.8e9, "fundamentals": {"pe": 20.0},
        "technicals": {"close": 100.0, "rsi": 25.0, "ret1d": -2.0, "volume_ratio": 2.0}}
PM = {"assessment": "good_call", "what_happened": "RSI 25 bounced", "adjustments": [], "model": "m"}
STUDY = {"rule_signal": "flat", "position": 0, "votes": {"bull": [], "bear": []}, "chosen": {"bull": ["ret1d <=-3% / >=+3%"], "bear": []},
         "bt": {"days": 361, "strategy": 6.7, "buyhold": 4.0, "exposure": 0.18, "hit": 0.53},
         "today": "today test: flat"}
DECISION = {"question": "Win?", "news": "headline", "model": "d", "probability": 0.7, "answer": True,
            "target": {"side": "short", "take_profit_pct": 4.0, "stop_loss_pct": 3.0, "horizon_trading_days": 5}}


class Bot:
    """Fake Bot API behind the real Telegram class."""

    def __init__(self):
        self.sent, self.updates = [], []

    def post(self, url, json, timeout):
        if url.endswith("getUpdates"):
            return Resp({"ok": True, "result": self.updates})
        self.sent.append(json)
        return Resp({"ok": True, "result": {"message_id": 100 + len(self.sent)}})

    def react(self, message_id, emoji):
        self.updates = [{"update_id": len(self.sent), "message_reaction": {
            "chat": {"id": 42}, "message_id": message_id, "new_reaction": [{"emoji": emoji}]}}]


class Reviewer:
    prompt_set = "a"

    def postmortem(self, prompt, label, context=None):
        return PM


class Quotes:
    def path(self, t, ts):
        return [{"date": "2027-01-01", "open": 100, "high": 105, "low": 99, "close": 104}]

    def technicals(self, t):
        return {"rsi": 55.0}


def alert_pick(studied):
    extra = {"study": STUDY, "news": "headline"} if studied else {}
    return {"ticker": "NVDA", "signal": "pre-bear", "trigger": "extreme", "snapshot": SNAP, "pick_id": "p1", **extra}


@pytest.mark.parametrize("studied", [False, True])
@pytest.mark.parametrize("emoji,outcome", [("👍", "tp"), ("👎", "sl")])
def test_thumbs_to_outcome_to_postmortem(studied, emoji, outcome):
    bot, state, seen = Bot(), {"offset": None, "alerts": []}, {}
    tg = Telegram("T", "42", bot)
    verdict = {**GOOD, "signal": "pre-bear", "model": "m", "decision": DECISION}
    assert deliver(NOCHART, alert_pick(studied), verdict, tg, seen, "k", state, Quotes())
    text = plain(bot.sent[0]["text"])
    assert bot.sent[0]["parse_mode"] == "HTML" and "#NVDA #pre_bear" in text and "👍 target hit" in text and "👎" in text
    bot.react(101, emoji)
    feedback.sync(state, tg, 5, Quotes(), Reviewer(), now=state["alerts"][0]["ts"])
    a = state["alerts"][0]
    assert a["outcome"] == outcome and a["postmortem"] == PM and seen == {"k": "pre-bear"}
    assert bot.sent[1]["reply_to_message_id"] == 101 and "post-mortem" in bot.sent[1]["text"]


def test_study_reminder_and_reaction_on_it():
    bot, state = Bot(), {"offset": None, "alerts": []}
    tg = Telegram("T", "42", bot)
    deliver(NOCHART, alert_pick(True), {**GOOD, "signal": "pre-bear"}, tg, {}, "k", state, Quotes())
    assert feedback.remind_due(state, tg, 5, now=state["alerts"][0]["ts"] + 6 * 86400) == 1
    bot.react(102, "👍")
    feedback.sync(state, tg, 5)
    assert state["alerts"][0]["outcome"] == "tp"


def test_old_feedback_records_still_work(tmp_path):
    old = {"offset": 5, "alerts": [{"id": 7, "ticker": "AAPL", "signal": "pre-bull", "ts": 1.8e9, "outcome": None,
                                    "reminder_id": None, "snapshot": SNAP, "reasoning": "r", "confidence": 0.7,
                                    "model": "m", "scenarios": None, "postmortem": None}]}  # no pick_id / decision
    (tmp_path / "feedback.json").write_text(json.dumps(old))
    state, bot = feedback.load(tmp_path / "feedback.json"), Bot()
    bot.react(7, "👍")
    feedback.sync(state, Telegram("T", "42", bot), 5, Quotes(), Reviewer(), now=1.8e9)
    assert state["alerts"][0]["outcome"] == "tp" and state["alerts"][0]["postmortem"] == PM


def test_one_layout_decision_optional_and_fits_telegram():
    def msg(studied, decision):
        return plain(format_pick("NVDA", "pre-bear", "x" * 5000, 0.7, "yahoo", "m", None, None, True, decision,
                                 alert_pick(studied)))
    order = ["bull/bear", "signal", "AI analysis", "Decision model answer", "Latest news", "React", "Advisory"]
    for studied in (False, True):
        t = msg(studied, {**DECISION, "news": "n" * 700})
        low = t.lower()
        assert [low.index(s.lower()) for s in order] == sorted(low.index(s.lower()) for s in order)
        assert len(t) <= LIMIT and ("Backtest (walk-forward out-of-sample" in t) == studied and "Screener signal" in t
        assert "Decision model" not in msg(studied, None)


def history(n=420):
    import random
    r, c = random.Random(1), [100.0]
    for _ in range(n - 1):
        c.append(c[-1] * (1 + r.gauss(0, 0.02)))
    return pd.DataFrame({"Close": c, "High": [x * (1 + r.random() / 50) for x in c], "Low": [x * 0.99 for x in c],
                         "Volume": [1e6 * (1 + r.random()) for _ in c]}, index=pd.date_range("2025-01-01", periods=n))


class Yahoo:
    def ticker(self, t):
        return SimpleNamespace(history=lambda **kw: history())

    def fundamentals(self, t):
        return {"pe": 20.0}


class PipeHttp:
    """Chat model answering `signal` and citing the RSI it was sent; decision model; records prompts."""

    def __init__(self, signal="pre-bull", action="keep"):
        self.signal, self.action, self.prompts, self.reviews = signal, action, [], []

    def post(self, url, json, timeout, headers=None):
        if "decisions" in url:
            return Resp({"answers": {"gain": {"type": "noul", "noul": 0.6}}})
        user = json["messages"][1]["content"]
        review = "<first_analysis>" in user
        (self.reviews if review else self.prompts).append(user)
        data = globals()["json"].loads(user.split('source="finnhub">\n')[1].split("\n</market_data>")[0])
        rsi = data["technicals"]["rsi"]
        v = {"signal": self.signal, "confidence": 0.7, "reasoning": f"rsi {rsi}", "cited_metrics": {"rsi": rsi}}
        if review:
            final = {"keep": self.signal, "reverse": "pre-bear" if self.signal == "pre-bull" else "pre-bull",
                     "none": "neutral"}[self.action]
            v = {**v, "action": self.action, "signal": final, "reasoning": f"final rsi {rsi}"}
        return Resp({"choices": [{"message": {"content": globals()["json"].dumps(v)}}]})


AI = {"backend": "openrouter", "openrouter_model": "m", "decision_models": ["d"], "auto_free_models": False,
      "trade": {"stop_loss_pct": 3.0, "stop_loss_atr": 0}}  # fake decider answers 0.7: above this trade's break-even (0.43), not the 8% default's (0.67)


def scan(tmp_path=None, signal="pre-bull", position=0, enabled=True, seen=None, state=None, bot=None, action="keep",
         **config):
    """The real pipeline end to end: universe -> thresholds -> study -> AI -> decision -> Telegram."""
    universe = {"tickers": ["A", "B", "C"], "screens": ["s"], "max_tickers": config.get("max_tickers", 10)}
    cfg = SimpleNamespace(universe=universe, alerts={"chart_links": False},
                          thresholds={**TH, "max_picks": config.get("max_picks", 10)})
    studied = []

    def enrich(pick):
        studied.append(pick["ticker"])
        study.enrich(pick, Yahoo(), enabled, news=lambda t: f"{t} headline")

    bot, http = bot or Bot(), PipeHttp(signal, action)
    original, study.position = study.position, lambda t, chosen: position
    try:
        sent = run(cfg, Src(discovered=["D"]), None, Analyzer(AI, {"openrouter": "k"}, http), Telegram("T", "42", bot),
                   {} if seen is None else seen, state, now=datetime(2026, 11, 25, 9), enrich=enrich)
    finally:
        study.position = original
    return SimpleNamespace(sent=sent, bot=bot, studied=studied, prompts=http.prompts, reviews=http.reviews)


def test_every_configured_symbol_is_studied_in_one_message_each_and_rateable():
    state, seen = {"offset": None, "alerts": []}, {}
    r = scan(state=state, seen=seen)
    assert r.sent == 4 and r.studied == ["A", "B", "C", "D"] and len(r.prompts) == 4  # tickers + screens, one AI call each
    text = plain(r.bot.sent[0]["text"])
    assert all(x in text for x in ("#A #pre_bull", "Screener signal", "Backtest rule signal", "Backtest (walk-forward out-of-sample",
                                   "Decision model answer", "A headline", "👍 target hit"))
    assert "A headline" in r.prompts[0] and "rule signal: flat" in r.prompts[0]
    assert scan(state=state, seen=seen).studied == []  # already alerted today: no study, no AI call
    r.bot.react(state["alerts"][0]["id"], "👎")
    feedback.sync(state, Telegram("T", "42", r.bot), 5)
    assert state["alerts"][0]["outcome"] == "sl" and state["alerts"][0]["decision"]["answer"]


def test_config_rules_limit_what_gets_studied():
    assert scan(max_picks=2).studied == ["A", "B"]
    assert scan(max_tickers=3).studied == ["A", "B", "C"]
    from stockfinder import run as runner
    cfg = SimpleNamespace(universe={"tickers": ["A"]}, thresholds={**TH, "rsi_oversold": 0}, alerts={})
    assert runner.run(cfg, Src(), None, None, None, now=datetime(2026, 1, 1, 8), enrich=lambda p: pytest.fail("not screened")) == 0  # before the digest hour


def test_rules_contradicting_the_ai_block_the_alert_and_flat_does_not():
    assert scan(position=-1).sent == 0 and scan(position=1).sent == 4 and scan(position=0).sent == 4
    assert scan(signal="neutral").sent == 0


def test_study_off_or_failing_still_alerts(caplog):
    r = scan(enabled=False)
    assert r.sent == 4 and "Backtest (walk-forward out-of-sample" not in r.bot.sent[0]["text"] and "not available" in r.prompts[0]

    class Broken:
        def ticker(self, t):
            raise RuntimeError("secret-url")

    pick = {"ticker": "A"}
    with caplog.at_level(logging.WARNING):
        study.enrich(pick, Broken(), news=lambda t: "n")
    assert pick == {"ticker": "A", "news": "n"} and "secret-url" not in caplog.text


def test_short_history_is_not_studied():
    from stockfinder.data import SourceError
    short = SimpleNamespace(ticker=lambda t: SimpleNamespace(history=lambda **kw: history(130)))
    with pytest.raises(SourceError):
        study.build("NEW", short)


def test_state_resets_each_day(tmp_path):
    p = tmp_path / "s.json"
    p.write_text(json.dumps({"_day": "2000-01-01", "study:NVDA": "pre-bear"}))
    assert list(open_state(p)) == ["_day"]
