import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from stockfinder import paper
from stockfinder.etoro import EToroError
from stockfinder.screener import NY


def at(y, m, d, h=11, mi=0):
    return datetime(y, m, d, h, mi, tzinfo=NY).timestamp()


WED = at(2026, 12, 23)  # a Wednesday, mid-session
CFG = SimpleNamespace(paper={"max_open": 2, "size_usd": 500, "scan_every_min": 120, "start_usd": 1000.0},
                      account={"fee_per_side_usd": 1.0},
                      trade={"take_profit_pct": 4.0, "stop_loss_pct": 8.0, "decision_horizon_days": 5})


class Notifier:
    def __init__(self):
        self.sent = []

    def send_text(self, t):
        self.sent.append(t)


class Etoro:
    """Fake read-only eToro: fixed quotes (bid/ask), a tradable set; records calls."""
    def __init__(self, bids, spread=0.1, untradable=(), fail=False):
        self.bids, self.spread, self.untradable, self.fail, self.asked = dict(bids), spread, set(untradable), fail, []

    def tradable(self, s):
        return s not in self.untradable

    def quotes(self, syms):
        if self.fail:
            raise EToroError("down")
        self.asked.append(list(syms))
        return {s: {"bid": self.bids[s], "ask": self.bids[s] + self.spread, "ts": None} for s in syms}


def pick(t, score=1.0, close=None, **kw):
    return {"ticker": t, "signal": "pre-bull", "family": "reversion", "score": score,
            "snapshot": {"technicals": {"close": close or 100.0}}, **kw}


def go(state, et, picks, now=WED, notifier=None, ledger=None):
    n = notifier or Notifier()
    paper.run(CFG, et, None, n, state, (ledger if ledger is not None else []).append, now=now, picks_fn=lambda c, p: picks)
    return n


def test_buy_at_ask_pays_fee_and_sell_at_bid_pays_fee_and_cash_reconciles():
    st, led = paper.new_state(1000.0), []
    pos = paper.open_position(st, "AAA", {"bid": 99.9, "ask": 100.0}, 99.5, WED, 500, 1.0, 4, 8, 5, led.append)
    assert st["cash"] == pytest.approx(1000 - 500 - 1) and pos["qty"] == pytest.approx(5.0)
    assert pos["target"] == pytest.approx(104.0) and pos["stop"] == pytest.approx(92.0)
    t = paper.close_position(st, pos, 104.0, "target", WED + 1, 1.0, led.append)
    assert st["cash"] == pytest.approx(1000 - 501 + 520 - 1)  # 1018
    assert t["pnl"] == pytest.approx(520 - 1 - 500 - 1) and t["fees"] == 2.0
    assert t["pnl"] == pytest.approx(st["cash"] - 1000)  # all money accounted for
    assert [e["type"] for e in led] == ["open", "close"]


def test_position_is_refused_when_cash_cannot_cover_it():
    st = paper.new_state(40.0)
    assert paper.open_position(st, "A", {"bid": 1, "ask": 1}, 1, WED, 500, 1.0, 4, 8, 5, [].append) is None
    assert st["cash"] == 40.0 and st["positions"] == []


def test_exit_reasons_and_gap_fills_at_the_worse_bid():
    st = paper.new_state()
    pos = paper.open_position(st, "A", {"bid": 100, "ask": 100}, 100, WED, 500, 1.0, 4, 8, 5, [].append)
    assert paper.exit_reason(pos, 99.0, WED + 60) is None
    assert paper.exit_reason(pos, 104.0, WED + 60) == "target"
    assert paper.exit_reason(pos, 92.0, WED + 60) == "stop"
    assert paper.exit_reason(pos, 99.0, pos["deadline"]) == "time"
    t = paper.close_position(st, pos, 85.0, "stop", WED + 60, 1.0, [].append)  # gapped far below the 92 stop
    assert t["exit"] == 85.0 and t["pct"] < -15  # the loss is the real bid, not the stop


def test_session_and_deadline_helpers():
    assert paper.in_session(WED) and not paper.in_session(at(2026, 12, 23, 8)) and not paper.in_session(at(2026, 12, 26, 11))
    assert not paper.in_session(at(2026, 12, 23, 16, 0))
    assert datetime.fromtimestamp(paper.add_weekdays(at(2026, 12, 24), 2), NY).strftime("%a %d") == "Mon 28"  # skips the weekend


def test_nothing_happens_outside_the_session():
    st, n = paper.new_state(), Notifier()
    et = Etoro({"SPY": 700, "AAA": 100})
    go(st, et, [pick("AAA")], now=at(2026, 12, 26, 11), notifier=n)
    assert et.asked == [] and st["bench"] is None and n.sent == []


def test_first_run_buys_spy_benchmark_then_opens_at_most_max_open_best_first_and_skips_untradable():
    st, led = paper.new_state(), []
    et = Etoro({"SPY": 700, "AAA": 100, "BBB": 50, "CCC": 20, "DDD": 10}, untradable={"BBB"})
    n = go(st, et, [pick("DDD", 1), pick("AAA", 9), pick("BBB", 8), pick("CCC", 7)], ledger=led)
    assert st["bench"]["shares"] == pytest.approx(999 / 700.1)
    assert [p["symbol"] for p in st["positions"]] == ["AAA", "CCC"]  # BBB untradable, DDD beyond max_open
    assert len(n.sent) == 2 and all("PAPER BUY" in m for m in n.sent)
    assert [e["type"] for e in led] == ["bench_open", "open", "open"]
    assert [round(p["size"]) for p in st["positions"]] == [500, 498] and st["cash"] == pytest.approx(0)  # second one shrinks to fit the fee


def test_a_symbol_is_not_bought_twice_in_the_same_day_and_scans_are_throttled():
    st, et = paper.new_state(), Etoro({"SPY": 700, "AAA": 100})
    go(st, et, [pick("AAA")])
    # close it by time later the same day? no: stop it out, then the same ticker must not re-enter today
    et.bids["AAA"] = 80
    n = go(st, et, [pick("AAA")], now=WED + 300)
    assert st["positions"] == [] and "stop" in n.sent[0]
    n2 = go(st, et, [pick("AAA")], now=WED + 3 * 3600)  # past the scan interval, same day
    assert st["positions"] == [] and n2.sent == []


def test_no_stream_of_messages_when_nothing_trades():
    st, n = paper.new_state(), Notifier()
    et = Etoro({"SPY": 700})
    for k in range(10):
        go(st, et, [], now=WED + k * 1800, notifier=n)
    assert n.sent == []


def test_exit_sends_one_message_and_quote_failure_skips_the_tick_quietly():
    st, et = paper.new_state(), Etoro({"SPY": 700, "AAA": 100})
    go(st, et, [pick("AAA")])
    et.fail = True
    n = go(st, et, [], now=WED + 600)
    assert n.sent == [] and len(st["positions"]) == 1
    et.fail, et.bids["AAA"] = False, 105
    n = go(st, et, [], now=WED + 1200)
    assert len(n.sent) == 1 and "PAPER SELL" in n.sent[0] and "target" in n.sent[0] and st["positions"] == []


def test_summary_vs_spy_net_of_fees_and_the_stated_keep_stop_rule():
    st = paper.new_state()
    paper.bench_open(st, {"ask": 700.0}, WED, 1.0, [].append)
    s = paper.summary(st, {}, 700.0, 1.0, WED + 86400)
    assert s["equity"] == 1000 and s["bench"] == pytest.approx(999 / 700 * 700 - 1) and s["edge"] > 0  # no fee drag yet on cash
    assert s["verdict"].startswith("window open: 0/20")
    st["closed"] = [{"pnl": 5.0, "fees": 2.0, "pct": 1.0, "gap_pct": 0.1}] * 20
    st["cash"] = 1100.0
    assert paper.summary(st, {}, 700.0, 1.0, WED + 86400)["verdict"].startswith("KEEP")
    st["cash"] = 990.0
    assert paper.summary(st, {}, 700.0, 1.0, WED + 86400)["verdict"].startswith("SWITCH OFF")
    st["closed"] = []
    assert paper.summary(st, {}, 700.0, 1.0, WED + 13 * 604800)["verdict"].startswith("SWITCH OFF")  # 12 weeks, too few trades


def test_gap_between_etoro_ask_and_yahoo_close_is_reported():
    st = paper.new_state()
    paper.open_position(st, "A", {"bid": 100, "ask": 101.0}, 100.0, WED, 500, 1.0, 4, 8, 5, [].append)
    assert paper.summary(st, {"A": 101.0}, 700, 1.0, WED)["gap"] == pytest.approx(1.0)


def test_weekly_summary_goes_out_once_on_friday_afternoon():
    fri = at(2026, 12, 25, 15, 30)
    st, n, et = paper.new_state(), Notifier(), Etoro({"SPY": 700})
    go(st, et, [], now=at(2026, 12, 24, 15, 30), notifier=n)  # Thursday: nothing
    go(st, et, [], now=fri, notifier=n)
    go(st, et, [], now=fri + 1800, notifier=n)
    assert len(n.sent) == 1 and "Paper account vs SPY" in n.sent[0]


def test_state_and_ledger_persist_append_only(tmp_path):
    p, lp = str(tmp_path / "s.json"), str(tmp_path / "l.jsonl")
    st, add = paper.load_state(p, 1000.0), paper.appender(lp)
    assert st["cash"] == 1000.0
    paper.bench_open(st, {"ask": 700.0}, WED, 1.0, add)
    paper.save_state(st, p)
    paper.appender(lp)({"type": "x"})
    assert paper.load_state(p)["bench"]["entry"] == 700.0
    assert [json.loads(l)["type"] for l in open(lp)] == ["bench_open", "x"]


def test_main_refuses_without_keys_or_when_disabled(tmp_path, monkeypatch):
    c = tmp_path / "c.toml"
    c.write_text('[universe]\ntickers=["A"]\n[thresholds]\n[ai]\nbackend="ollama"\n[paper]\nenabled=false\n')
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit, match="off"):
        paper.main([], str(c))
    c.write_text(c.read_text().replace("false", "true"))
    with pytest.raises(SystemExit, match="ETORO_API_KEY"):
        paper.main([], str(c))


def test_shipped_config_has_the_paper_section_switched_off_until_keys_exist():
    from stockfinder.config import load
    pc = load().paper
    assert pc["enabled"] is False and pc["size_usd"] == 500.0 and pc["max_open"] == 2 and pc["benchmark"] == "SPY"
