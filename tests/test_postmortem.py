import pytest

from stockfinder import feedback as fb, postmortem as pm
from stockfinder.ai import AIError
from stockfinder.data import SourceError

SNAP = {"fundamentals": {"pe": 20.0}, "technicals": {"close": 100.0, "rsi": 27.4, "volume_ratio": 2.0}}
BARS = [{"date": "2026-10-20", "open": 100, "high": 104, "low": 97, "close": 103},
        {"date": "2026-10-21", "open": 103, "high": 110, "low": 102, "close": 108}]
PM = {"assessment": "good_call", "what_happened": "RSI 27.4 bounced to 110", "adjustments": ["x"], "model": "m",
      "exit_review": "Exiting at +4% on 2026-10-20 would have locked the gain.", "level_review": "Stop was wide enough.",
      "suggested_levels": {"take_profit_pct": 4.0, "stop_loss_pct": None}}
HOURLY = [{"date": "2026-10-20 10:30", "open": 100, "high": 101, "low": 96.5, "close": 99, "volume": 5},
          {"date": "2026-10-20 11:30", "open": 99, "high": 104.5, "low": 98, "close": 104, "volume": 5}]


def test_excursions_bull_and_bear():
    e = pm.excursions("pre-bull", 100, BARS)
    assert (e["mfe"], e["mfe_day"], e["mae"], e["mae_day"], e["last"]) == (10, "2026-10-21", -3, "2026-10-20", 8)
    e = pm.excursions("pre-bear", 100, BARS)  # falling price is favourable for a bear call
    assert (e["mfe"], e["mae"], e["last"]) == (3, -10, -8)


class Yahoo:
    def path(self, t, ts, interval="1d"):
        return BARS if interval == "1d" else HOURLY

    def technicals(self, t):
        return {"rsi": 55.0}


class An:
    def __init__(self, err=None):
        self.err, self.prompts = err, []

    def postmortem(self, prompt, label, context=None):
        if self.err:
            raise self.err
        self.prompts.append(prompt)
        return PM


class Tg:
    def __init__(self):
        self.replies = []

    def reply(self, mid, text):
        self.replies.append((mid, text))
        return 1


def resolved(outcome="tp"):
    s = {"offset": None, "alerts": []}
    fb.record(s, 10, "AAPL", "pre-bull", now=1.8e9, pick={"snapshot": SNAP},
              verdict={"reasoning": "RSI 27.4 oversold", "confidence": 0.8, "model": "m"})
    s["alerts"][0]["outcome"] = outcome
    return s


def test_review_replies_under_alert_with_data_in_prompt_once():
    s, tg, an = resolved(), Tg(), An()
    assert fb.review_resolved(s, tg, Yahoo(), an) == 1
    p = an.prompts[0]
    assert all(x in p for x in ("27.4", "RSI 27.4 oversold", "target hit", "+10.0%", "2026-10-21", '"rsi": 55.0'))
    mid, text = tg.replies[0]
    assert mid == 10 and "AAPL · post-mortem" in text and "#AAPL" in text and "good call" in text and "bounced" in text
    assert fb.review_resolved(s, tg, Yahoo(), an) == 0  # already reviewed


def test_prompt_and_message_carry_levels_candles_and_exit_review():
    s = resolved("sl")
    a = s["alerts"][0]
    a["decision"] = {"target": {"side": "long", "take_profit_pct": 4.0, "take_profit_price": 104.0, "stop_loss_pct": 3.0,
                                "stop_loss_price": 97.0, "horizon_trading_days": 5}}
    an, tg = An(), Tg()
    fb.review_resolved(s, tg, Yahoo(), an)
    p = an.prompts[0]
    assert '"take_profit_price": 104.0' in p and '"first": "stop loss"' in p and "2026-10-20 11:30" in p  # hourly path
    assert '"best_pct": 4.5' in p and '"volume": 5' in p and "Exit timing" in p
    text = tg.replies[0][1]
    assert "Stop loss:</b> 3% at 97.00 · touched 2026-10-20 10:30" in text and "First touched:</b> stop loss" in text
    assert "Exit timing" in text and "locked the gain" in text and "Suggested for similar setups:</b> TP 4%" in text
    assert a["postmortem"]["trade"]["first_touch"]["take_profit"] == "2026-10-20 11:30"


def test_touches_orders_and_same_bar():
    t = {"take_profit_price": 104.0, "stop_loss_price": 97.0}
    assert pm.touches("pre-bull", t, BARS) == {"take_profit": "2026-10-20", "stop_loss": "2026-10-20",
                                                 "first": "same bar, order unknown"}
    assert pm.touches("pre-bear", {"take_profit_price": 96.0, "stop_loss_price": 103.0}, BARS)["first"] == "stop loss"
    assert pm.touches("pre-bull", t, []) == {"take_profit": None, "stop_loss": None, "first": "neither"}


@pytest.mark.parametrize("err", [AIError("x"), SourceError("x")])
def test_failure_is_retried_not_lost(err):
    s, tg = resolved("sl"), Tg()
    assert fb.review_resolved(s, tg, Yahoo(), An(err)) == 0 and s["alerts"][0]["postmortem"] is None
    assert fb.review_resolved(s, tg, Yahoo(), An()) == 1


def test_changed_reaction_triggers_new_review():
    s = resolved()
    fb.review_resolved(s, Tg(), Yahoo(), An())
    fb.apply_reactions(s, [{"update_id": 1, "message_reaction": {"chat": {"id": 1}, "message_id": 10,
                                                                 "new_reaction": [{"emoji": "👎"}]}}])
    assert s["alerts"][0]["outcome"] == "sl" and s["alerts"][0]["postmortem"] is None


def test_alert_without_stored_snapshot_skipped():
    s = {"offset": None, "alerts": []}
    fb.record(s, 10, "AAPL", "pre-bull", now=1.0)
    s["alerts"][0]["outcome"] = "tp"
    assert fb.review_resolved(s, Tg(), Yahoo(), An()) == 0
