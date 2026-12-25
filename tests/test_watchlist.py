from types import SimpleNamespace

from stockfinder.ai import Analyzer, build_prompt
from stockfinder.config import load
from stockfinder.run import run
from stockfinder.screener import watchlist_pick
from stockfinder.telegram import Telegram, plain

from test_compat import AI, Bot, PipeHttp
from test_run import TH, Src, snap

WL = {"enabled": True, "tickers": ["AAPL", "MSFT"], "rsi_max": 30, "take_profit_pct": 3.0, "stop_loss_atr": 2.0,
      "stop_loss_pct": 8.0, "decision_horizon_days": 10}


def test_pick_only_at_or_below_rsi_max_without_volume_rule():
    quiet = {**snap(rsi=29), "technicals": {**snap(rsi=29)["technicals"], "volume_ratio": 0.6}}
    p = watchlist_pick("AAPL", quiet, WL)
    assert p["signal"] == "pre-bull" and p["trigger"] == "watchlist" and p["trade"]["take_profit_pct"] == 3.0
    assert "rise 3% within 10 trading days" in build_prompt(p)
    assert watchlist_pick("AAPL", snap(rsi=31), WL) is None


class Calm(Src):
    """Screener sees nothing (rsi 45 with volume 2x is no extreme); watchlist tickers sit at RSI 25."""

    def snapshot(self, t):
        s = snap(self.src, rsi=25 if t in WL["tickers"] else 45)
        s["technicals"].update(atr_pct=1.5, vol20=1.2, close=100.0, volume_ratio=0.5 if t in WL["tickers"] else 2.0)
        return s


def test_watchlist_runs_in_its_own_slots_with_its_own_trade_and_is_rateable():
    cfg = SimpleNamespace(universe={"tickers": ["A", "AAPL"]}, thresholds={**TH, "max_picks": 0, "volume_ratio": 1e9}, alerts={"chart_links": False},
                          watchlist=WL)
    bot, state = Bot(), {"offset": None, "alerts": []}
    sent = run(cfg, Calm(src="finnhub"), None, Analyzer(AI, {"openrouter": "k"}, PipeHttp("pre-bull")),
               Telegram("T", "42", bot), {}, state, enrich=lambda p: p.update(news="headline"))
    assert sent == 2 and [a["ticker"] for a in state["alerts"]] == ["AAPL", "MSFT"]  # MSFT fetched though not in universe
    text = plain(bot.sent[0]["text"])
    assert "watchlist dip" in text and "3% take profit before its 3% stop loss within 10 trading days" in text
    assert "Stop loss: 3% at 97.00 (2x ATR, max 8%)" in text and "👍 target hit" in text
    assert state["alerts"][0]["decision"]["target"]["horizon_trading_days"] == 10


def test_watchlist_off_or_already_picked_adds_nothing():
    cfg = SimpleNamespace(universe={"tickers": ["AAPL"]}, thresholds={**TH, "volume_ratio": 1e9}, alerts={"chart_links": False},
                          watchlist={**WL, "enabled": False})
    bot = Bot()
    assert run(cfg, Calm(src="finnhub"), None, Analyzer(AI, {"openrouter": "k"}, PipeHttp()), Telegram("T", "42", bot)) == 0
    from stockfinder.run import watchlist
    assert watchlist(SimpleNamespace(watchlist=WL), lambda t: snap(rsi=20), {"AAPL"})[0]["ticker"] == "MSFT"


def test_config_ships_the_backtested_watchlist():
    wl = load().watchlist
    assert wl["enabled"] and wl["rsi_max"] == 30 and wl["take_profit_pct"] == 3.0 and wl["decision_horizon_days"] == 10
    assert {"AAPL", "MSFT", "INTC"} <= set(wl["tickers"])


def test_target_uses_the_pick_trade():
    t = Analyzer({"take_profit_pct": 4.0, "stop_loss_pct": 8.0}, {}).target({"close": 100.0, "atr_pct": 1.5}, "pre-bull",
                                                                            {"take_profit_pct": 3.0, "stop_loss_atr": 2.0,
                                                                             "decision_horizon_days": 10})
    assert (t["take_profit_pct"], t["stop_loss_pct"], t["horizon_trading_days"]) == (3.0, 3.0, 10)


def scan_watchlist(http, state=None):
    cfg = SimpleNamespace(universe={"tickers": ["A"]}, thresholds={**TH, "max_picks": 0, "volume_ratio": 1e9}, alerts={"chart_links": False},
                          watchlist={**WL, "tickers": ["AAPL"]})
    bot = Bot()
    sent = run(cfg, Calm(src="finnhub"), None, Analyzer(AI, {"openrouter": "k"}, http), Telegram("T", "42", bot), {},
               state, enrich=lambda p: p.update(news="headline"))
    return sent, plain(bot.sent[0]["text"]) if bot.sent else ""


def test_ai_disagreeing_is_advisory_and_the_long_is_sent():
    state = {"offset": None, "alerts": []}
    sent, text = scan_watchlist(PipeHttp("pre-bear", "keep"), state)
    assert sent == 1 and "#AAPL #pre_bull" in text and "Call: 🔴 PRE-BEAR" in text
    assert "AI review (advisory): 🔴 PRE-BEAR" in text and "advisory" in text and "👍 target hit" in text
    assert "long position in AAPL reach its 3% take profit" in text and "sample trade" not in text
    a = state["alerts"][0]
    assert a["signal"] == "pre-bull" and a["decision"]["target"]["side"] == "long" and a["reasoning"].startswith("rsi")


def test_ai_unavailable_still_sends_the_rule():
    class Down(PipeHttp):
        def post(self, url, json, timeout, headers=None):
            return super().post(url, {**json, "messages": [{}, {"content": "x"}]}, timeout, headers)

    sent, text = scan_watchlist(Down())
    assert sent == 1 and "Watchlist rule: RSI 25.0" in text and "AI analysis unavailable" in text
