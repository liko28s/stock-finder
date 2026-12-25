import json

import pytest

from stockfinder import data, decision, evaluate, prompts, replay, yahoo
from stockfinder.ai import Analyzer, build_prompt
from stockfinder.calllog import CallLog

from test_ai import CFG, PICK, FakeHttp
from test_decision import VERDICT, Http


def test_every_call_is_logged_with_prompt_reply_and_no_key(tmp_path):
    db = tmp_path / "calls.db"
    a = Analyzer(CFG, {"openrouter": "SECRET"}, FakeHttp(), CallLog(db))
    pick = dict(PICK)
    a.analyze(pick)
    a.http = Http({"answers": {"gain": {"type": "noul", "noul": 0.3}}, "usage": {"input_tokens": 100, "output_tokens": 1, "cost": 0}},
               {"answers": {"gain": {"type": "noul", "noul": 0.6}}})
    a.decide(pick, VERDICT, "news")
    first, second, hedge = evaluate.read(db)
    assert (first["process"], second["process"], hedge["process"]) == ("analysis", "decision", "hedge")
    assert hedge["pick_id"] == first["pick_id"] and hedge["context"]["target"]["side"] == "short"
    assert first["pick_id"] == second["pick_id"] and first["valid"] == "valid" and first["prompt_set"] == "a"
    assert "AAPL" in str(first["request"]) and first["response"] and second["result"]["probability"] == 0.3
    assert first["prompt_hash"] != second["prompt_hash"] and b"SECRET" not in db.read_bytes()
    assert (second["tokens_in"], second["tokens_out"]) == (100, 1)
    assert "analysis / a" in evaluate.operations([first, second])


def test_log_failure_never_breaks_the_call(tmp_path):
    a = Analyzer(CFG, {"openrouter": "k"}, FakeHttp(), CallLog(tmp_path / "missing" / "calls.db"))
    assert a.analyze(dict(PICK))["signal"] == "pre-bull"


def test_set_b_changes_exactly_one_thing_and_falls_back():
    a, b = (json.loads(prompts.load("decision.json", s)) for s in "ab")
    assert b.pop("state_omit") == ["first_analysis"]  # the one change: no first analysis in the state...
    a["instructions"]["method"] = [m for m in a["instructions"]["method"] if "first_analysis" not in m]
    assert a == b  # ...and no instruction pointing at it; everything else identical
    http = Http({"answers": {"gain": {"type": "noul", "noul": 0.3}}}, {"answers": {"gain": {"type": "noul", "noul": 0.3}}})
    an = Analyzer({"decision_models": ["m"], "prompt_set": "b"}, {"openrouter": "k"}, http)
    an.decide(dict(PICK), VERDICT, "n")
    assert "first_analysis" not in http.sent[0]["state"] and "first_analysis" not in json.dumps(http.sent[0]["questions"])
    assert [p.name for p in (prompts.DIR / "b").iterdir() if p.is_file()] == ["decision.json"]
    assert prompts.load("analysis", "b") == prompts.load("analysis")
    assert prompts.version("a", "decision.json") != prompts.version("b", "decision.json")
    with pytest.raises(ValueError):
        prompts.override({}, ["--prompts", "zzz"])


def test_target_levels_and_chance():
    t = decision.target({"close": 100.0, "vol20": 2.0}, "pre-bear", 5, 4.0, 3.0)
    assert (t["side"], t["take_profit_price"], t["stop_loss_price"]) == ("short", 96.0, 103.0)
    assert decision.chance(4, 3, 2.0, 10000) == pytest.approx(3 / 7)   # unlimited time: gambler's ruin
    assert decision.chance(4, 3, 2.0, 0.01) == pytest.approx(0, abs=1e-6)
    assert decision.chance(4, 3, 2.0, 1) < t["chance_base_rate"] < 3 / 7


@pytest.mark.parametrize("signal,day,hit", [
    ("pre-bull", (104.5, 99, 104), True), ("pre-bull", (101, 96.5, 97), False), ("pre-bull", (105, 96, 100), False),
    ("pre-bull", (101, 99, 100), False), ("pre-bear", (101, 95.5, 96), True), ("pre-bear", (103.5, 95, 96), False),
])
def test_trade_scoring_take_profit_before_stop(signal, day, hit):
    t = decision.target({"close": 100.0}, signal, 2, 4.0, 3.0)
    bars = [("2026-01-02", *day), ("2026-01-05", 100.5, 99.5, 100)]
    row = {"ok": 1, "ts": "2026-02-01T10:00:00", "process": "decision", "result": {"probability": 0.8},
           "context": {"close": 100.0, "target": t, "asof": "2026-01-01T10:00:00"}}
    assert evaluate.score(row, bars, 5) == {"hit": hit, "brier": pytest.approx((0.8 - hit) ** 2), "p": 0.8}
    assert evaluate.score(row, bars[:1], 5) is None  # window not complete yet


def test_analysis_scoring():
    bars = [("2026-01-02", 101, 99, 100), ("2026-01-05", 100, 96, 97)]
    call = {"ok": 1, "ts": "2026-01-01T10:00:00", "process": "analysis", "context": {"close": 100},
            "result": {"signal": "pre-bear"}}
    assert evaluate.score(call, bars, 2) == {"hit": True, "move": pytest.approx(3.0)}


def test_replay_runs_each_set_once_on_same_data_and_pairs(tmp_path):
    db = tmp_path / "calls.db"
    ok = {"answers": {"gain": {"type": "noul", "noul": 0.3}}}
    a = Analyzer({"backend": "openrouter", "decision_models": ["m"]}, {"openrouter": "k"}, Http(ok, ok, ok), CallLog(db))
    a.decide({"ticker": "AAPL", "snapshot": {"fundamentals": {}, "technicals": {"close": 100.0}}}, VERDICT, "news")
    assert replay.replay(a, evaluate.read(db), ["a", "b"]) == 1  # a already ran
    assert replay.replay(a, evaluate.read(db), ["a", "b"]) == 0
    first, second = [r for r in evaluate.read(db) if r["process"] == "decision"]  # the hedge row is not replayed
    assert {k: v for k, v in first["request"]["state"].items() if k != "first_analysis"} == second["request"]["state"]
    assert second["prompt_set"] == "b"
    bars = [(f"2999-01-0{i}", 101, 99, 100) for i in range(1, 6)]
    assert "PAIRED a vs b (same inputs, n=1)" in evaluate.outcomes([first, second], lambda t: bars)


def test_indicator_guide_covers_every_metric_and_reaches_every_prompt():
    c = [100 + (i % 3) for i in range(80)]
    sent = {*data.technicals(c, [1.0] * 80, 50.0, [x + 1 for x in c], [x - 1 for x in c]), *yahoo.FUND_KEYS}
    guide = prompts.load("indicators")
    listed = {n for line in guide.splitlines() if line.startswith("- ") for n in line[2:].split(":")[0].split(", ")}
    assert sent <= listed, sent - listed
    for name in ("analysis", "postmortem", "missed_review"):
        assert "{indicators}" in prompts.load(name)
    assert "{indicators}" not in build_prompt(PICK) and "Relative Strength Index" in build_prompt(PICK)
    http = Http({"answers": {"gain": {"type": "noul", "noul": 0.3}}}, {"answers": {"gain": {"type": "noul", "noul": 0.3}}})
    Analyzer({"decision_models": ["m"]}, {"openrouter": "k"}, http).decide(dict(PICK), VERDICT, "n")
    assert all(r["questions"]["gain"]["instructions"]["indicator_guide"] == guide for r in http.sent)


def test_experiment_rows_do_not_break_evaluate_or_replay(tmp_path):
    db = tmp_path / "calls.db"
    CallLog(db).write(process="decision", ticker="X", prompt_set="bare", prompt_hash="bare-v1", ok=1, pick_id=None,
                      request={"state": {"ticker": "X"}}, result={"probability": 0.5},
                      context={"close": 100.0, "asof": "2026-01-01T10:00:00", "target": decision.target(
                          {"close": 100.0}, "pre-bull", 1, 4.0, 3.0)})
    rows = evaluate.read(db)
    assert "bare / bare-v1" in evaluate.outcomes(rows, lambda t: [("2026-01-02", 105, 99, 104)])
    assert replay.replay(None, rows, ["a"]) == 0


def _row(process, ticker, pick_id, result, **ctx):
    return {"process": process, "ticker": ticker, "pick_id": pick_id, "ok": 1, "ts": "2026-11-02T15:00:00",
            "model": "m", "prompt_set": "a", "prompt_hash": "h", "result": result,
            "context": {"close": 100.0, **ctx}}


BARS = [("2026-11-02", 100, 100, 100)] + [(f"2026-11-0{d}", 101 + d, 99, 100 + d) for d in range(3, 8)]  # up 7% in 5d


def test_layers_score_each_filter_on_the_same_picks():  # V17, V19
    rows = [_row("analysis", "A", "p1", {"signal": "pre-bull"}, screener_signal="pre-bull", family="reversion"),
            _row("analysis", "B", "p2", {"signal": "neutral"}, screener_signal="pre-bull", family="trend"),
            _row("analysis", "C", "p3", {"signal": "pre-bull"}, screener_signal="pre-bull", family="trend",
                 study={"position": -1}),
            _row("review", "A", "p1", {"signal": "pre-bear"})]
    out = evaluate.layers(rows, lambda t: BARS)
    assert "all       1 screener    n=3 hit=100% mean=+7.00%" in out
    assert "all       2 +AI agrees  n=2" in out and "all       3 +study ok   n=1" in out  # B neutral, C contradicted
    assert "all       4 final       n=1 hit=0% mean=-7.00%" in out  # review reversed A to a short
    assert "trend     1 screener    n=2" in out


def test_calibration_bins_predicted_vs_won():  # V19
    target = {"side": "long", "take_profit_price": 104.0, "stop_loss_price": 92.0, "horizon_trading_days": 5}
    rows = [_row("decision", "A", "p1", {"probability": 0.9}, target=target),
            _row("decision", "B", "p2", {"probability": 0.3}, target={**target, "take_profit_price": 150.0})]
    out = evaluate.calibration(rows, lambda t: BARS)
    assert "m: n=2" in out and "too few to rank or size by" in out
    assert "p 0.8-1.0: n=1 predicted=0.90 won=1.00" in out and "p 0.2-0.4: n=1 predicted=0.30 won=0.00" in out


def test_evaluate_runs_on_numpy_bars():  # yahoo bars are numpy floats: statistics.mean rejected numpy.bool in outcomes/layers
    np = pytest.importorskip("numpy")
    bars = [(d, np.float64(hi), np.float64(lo), np.float64(c)) for d, hi, lo, c in BARS]
    rows = [_row("analysis", "A", "p1", {"signal": "pre-bull"}, screener_signal="pre-bull", family="reversion")]
    assert "hit=100%" in evaluate.outcomes(rows, lambda t: bars)
    assert "n=1 hit=100%" in evaluate.layers(rows, lambda t: bars)
