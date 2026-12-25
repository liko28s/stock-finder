import requests

from stockfinder.ai import Analyzer

from test_finnhub import Resp

PICK = {"ticker": "AAPL", "snapshot": {"fundamentals": {}, "technicals": {"rsi": 27.4}}}
VERDICT = {"signal": "pre-bull", "confidence": 0.7, "reasoning": "RSI 27.4", "cited_metrics": {}}


class Http:
    def __init__(self, *replies):
        self.replies, self.sent = list(replies), []

    def post(self, url, headers, json, timeout):
        self.sent.append(json)
        r = self.replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return Resp(r)


FIXED3 = {"stop_loss_pct": 3.0, "stop_loss_atr": 0}  # old default trade: 3% fixed stop

def test_second_call_carries_result_and_news_and_rolls_over():
    http = Http(requests.ConnectionError(), {"answers": {"gain": {"type": "noul", "noul": 0.2}}},
                {"answers": {"gain": {"type": "noul", "noul": 0.6}}})
    d = Analyzer({"decision_models": ["a", "b"], "trade": FIXED3}, {"openrouter": "k"}, http).decide(PICK, VERDICT, "big news")
    state = http.sent[1]["state"]
    assert state["first_analysis"]["reasoning"] == "RSI 27.4" and state["latest_news"] == "big news"
    q = http.sent[1]["questions"]["gain"]
    assert "long position in AAPL" in q["instructions"]["question"] and set(q["criteria"]) == {"true", "false"}
    assert state["target"] == d["target"] == {"side": "long", "take_profit_pct": 4.0, "stop_loss_pct": 3.0,
                                              "horizon_trading_days": 5, "break_even": 0.43,
                                              "stop_basis": "fixed"}
    assert "4% take profit before its 3% stop loss within 5 trading days" in q["instructions"]["question"]
    assert d["model"] == "b" and d["answer"] is False and d["probability"] == 0.2


def test_hedge_is_the_same_call_with_only_the_side_flipped():
    ok = {"answers": {"gain": {"type": "noul", "noul": 0.6}}}
    pick = {**PICK, "snapshot": {"fundamentals": {}, "technicals": {"close": 100.0, "atr_pct": 1.0, "vol20": 2.0}}}
    http = Http({"answers": {"gain": {"type": "noul", "noul": 0.3}}}, ok)
    d = Analyzer({"decision_models": ["a"], "trade": FIXED3}, {"openrouter": "k"}, http).decide(pick, VERDICT, "n")
    long, short = http.sent
    assert "long position in AAPL" in long["questions"]["gain"]["instructions"]["question"]
    assert short["questions"]["gain"]["instructions"]["question"] == \
        long["questions"]["gain"]["instructions"]["question"].replace("long", "short")
    assert {k: v for k, v in long["state"].items() if k != "target"} == {k: v for k, v in short["state"].items() if k != "target"}
    lt, st = long["state"]["target"], short["state"]["target"]
    assert (lt["side"], st["side"]) == ("long", "short") and lt["take_profit_pct"] == st["take_profit_pct"] \
        and lt["stop_loss_pct"] == st["stop_loss_pct"] and lt["chance_base_rate"] == st["chance_base_rate"]
    assert (lt["take_profit_price"], lt["stop_loss_price"]) == (104.0, 97.0) and (st["take_profit_price"], st["stop_loss_price"]) == (96.0, 103.0)
    assert d["hedge"]["target"] == st and d["hedge"]["probability"] == 0.6 and "hedge" not in d["hedge"]
    # a failing hedge never touches the primary answer; a failing primary skips the hedge
    http = Http({"answers": {"gain": {"type": "noul", "noul": 0.3}}}, {"answers": {"gain": {"type": "refusal"}}})
    d = Analyzer({"decision_models": ["a"], "trade": FIXED3}, {"openrouter": "k"}, http).decide(pick, VERDICT, "n")
    assert d["probability"] == 0.3 and "error" in d["hedge"]
    http = Http({"answers": {"gain": {"type": "refusal"}}})
    assert "hedge" not in Analyzer({"decision_models": ["a"], "trade": FIXED3}, {"openrouter": "k"}, http).decide(pick, VERDICT, "n") and len(http.sent) == 1


def test_all_fail_reports_error_and_disabled_returns_none():
    http = Http({"answers": {"gain": {"type": "refusal"}}})
    assert "error" in Analyzer({"decision_models": ["a"], "trade": FIXED3}, {"openrouter": "k"}, http).decide(PICK, VERDICT, "n")
    assert Analyzer({"decision_models": []}, {"openrouter": "k"}).decide(PICK, VERDICT) is None
    assert Analyzer({}, {}).decide(PICK, VERDICT) is None


def test_yes_only_above_break_even():
    from stockfinder import decision
    t = decision.target({"close": 100.0}, "pre-bull", 5, 4.0, 8.0)
    assert t["break_even"] == 0.67
    for p, yes in ((0.6, False), (0.7, True)):
        http = Http({"answers": {"gain": {"type": "noul", "noul": p}}})
        assert decision.decide(["m"], "k", "X", {"technicals": {}}, {}, "n", t, http)["answer"] is yes
    assert decision.decide(["m"], "k", "X", {"technicals": {}}, {}, "n", decision.target({}, "pre-bull", 5, 4.0, 3.0),
                           Http({"answers": {"gain": {"type": "noul", "noul": 0.45}}}))["answer"] is False  # floor stays 50%


def test_stop_follows_volatility_capped_at_max():
    from stockfinder import decision
    calm = decision.target({"close": 100.0, "atr_pct": 1.5, "vol20": 1.2}, "pre-bull", 5, 4.0, 8.0, 2.0)
    wild = decision.target({"close": 100.0, "atr_pct": 9.0, "vol20": 8.0}, "pre-bear", 5, 4.0, 8.0, 2.0)
    assert (calm["stop_loss_pct"], calm["stop_loss_price"], calm["break_even"]) == (3.0, 97.0, 0.43)
    assert (wild["stop_loss_pct"], wild["stop_loss_price"], wild["stop_basis"]) == (8.0, 108.0, "2x ATR, max 8%")
    fixed = decision.target({"close": 100.0}, "pre-bull", 5, 4.0, 8.0, 2.0)  # no ATR: the cap
    assert (fixed["stop_loss_pct"], fixed["stop_basis"]) == (8.0, "fixed")
