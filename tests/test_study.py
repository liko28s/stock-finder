from types import SimpleNamespace

from stockfinder import decision, study

RSS = b"""<rss><channel>
<item><title>Old Nvidia news</title><description>a</description><pubDate>Wed, 25 Nov 2026 10:00:00 +0000</pubDate></item>
<item><title>Apple thing</title><description>b</description><pubDate>Thu, 26 Nov 2026 09:00:00 +0000</pubDate></item>
<item><title>NVDA newest</title><description>&lt;b&gt;x&lt;/b&gt; y</description><pubDate>Thu, 26 Nov 2026 03:00:00 +0000</pubDate></item>
</channel></rss>"""


def test_latest_news_newest_matching_item_html_stripped():
    http = SimpleNamespace(get=lambda *a, **k: SimpleNamespace(content=RSS, raise_for_status=lambda: None))
    n = decision.latest_news("NVDA", http=http)
    assert "NVDA newest" in n and "x y" in n and "Apple" not in n


def test_score_edge_vs_baseline():
    s = study.score([2.0, 2.0, 2.0, 2.0], base=1.0, h=1)
    assert s["n"] == 4 and s["hit"] == 1.0 and s["edge"] == 1.0


def test_pick_votes_position():
    good = {"n": 20, "edge": 1.0, "t": 2.0, "hit": 0.6, "mean": 1.0}
    bad = {**good, "edge": -1.0}
    res = {"rsi<=30 / >=70": {"bull": good, "bear": bad}, "macd_hist >0 / <0": {"bull": bad, "bear": good}}
    chosen = study.pick(res)
    assert chosen == {"bull": ["rsi<=30 / >=70"], "bear": ["macd_hist >0 / <0"]}
    assert study.position({"rsi": 25, "macd_hist": 1}, chosen) == 1   # bull vote only
    assert study.position({"rsi": 50, "macd_hist": -1}, chosen) == -1  # bear vote only
    assert study.position({"rsi": 50, "macd_hist": 1}, chosen) == 0    # nothing fires


SP = {"days": 3, "tp": 50.0, "sl": 50.0, "atr_mult": 0, "cost_bps": 0.0, "short_bps": 0.0}


def test_periods_hold_the_configured_trade_without_overlap():  # V15
    bars = [(c, c, c) for c in (100, 101, 102, 103, 104, 105, 106)]
    rows = [(i, {"rsi": 25}) for i in range(len(bars))]
    res_by = study.outcomes(bars, rows, SP)
    per = study.periods(bars, res_by, rows, {"bull": ["rsi<=30 / >=70"], "bear": []}, SP)
    assert [p[0] for p in per] == [1, 1] and abs(per[0][1] - 3.0) < 1e-9  # trades 0->3, 3->6 only
    bt = study.summarize(per, 3)
    assert bt["days"] == 6 and bt["n"] == 2 and bt["maxdd"] == 0.0 and abs(bt["buyhold"] - 6.0) < 1e-9


def test_trade_exits_at_take_profit_and_charges_costs():  # V15: labels come from the path, not the close
    bars = [(100, 100, 100), (120, 100, 101), (101, 99, 100), (101, 99, 100)]
    rows = [(0, {"rsi": 25})]
    sp = {**SP, "tp": 10.0, "cost_bps": 10.0}
    res_by = study.outcomes(bars, rows, sp)
    assert res_by[0, 1] == 10.0  # high 120 hit +10% before the close went back to flat
    per = study.periods(bars, res_by, rows, {"bull": ["rsi<=30 / >=70"], "bear": []}, sp)
    assert abs(per[0][1] - 9.9) < 1e-9  # one switch in = 10 bps


def test_walk_forward_purges_train_trades_crossing_the_window(monkeypatch):  # V16
    bars = [(100, 100, 100)] * 400
    rows = [(i, {"rsi": 25}) for i in range(400)]
    res_by = study.outcomes(bars, rows, SP)
    seen = []
    monkeypatch.setattr(study, "test_rules", lambda r, train, h: seen.append(max(i for i, _ in train)) or {})
    monkeypatch.setattr(study, "pick", lambda res: {"bull": [], "bear": []})
    study.walk_forward(bars, res_by, rows, SP)
    usable = [i for i, _ in rows if (i, 1) in res_by]
    cuts = [usable[int(len(usable) * (0.5 + k * 0.5 / study.FOLDS))] for k in range(study.FOLDS)]
    assert seen == [c - 4 for c in cuts]  # last train trade (i + 3 days) closes before the window opens


def test_every_rule_has_one_family_and_families_filter():  # V17
    assert set(study.FAMILY) == set(study.RULES) and set(study.FAMILY.values()) == set(study.FAMILIES)
    chosen = {"bull": ["rsi<=30 / >=70", "macd_hist >0 / <0"], "bear": []}
    assert study.only(chosen, "trend") == {"bull": ["macd_hist >0 / <0"], "bear": []}


def test_exploratory_marks_rules_below_the_confirmatory_bar():  # V16
    res = {"r": {"bull": {"n": 10, "t": 3.0}, "bear": {"n": 40, "t": 2.5}}}
    assert study.exploratory(res, {"bull": ["r"], "bear": ["r"]}) == ["bull r"]
