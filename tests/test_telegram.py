import pytest
import requests

from stockfinder.telegram import LIMIT, Console, NotifyError, Telegram, content, format_pick, plain

from test_finnhub import Resp


class FakeHttp:
    def __init__(self, resp=None):
        self.resp, self.calls = resp or Resp({"ok": True}), []

    def post(self, url, json, timeout):
        self.calls.append((url, json))
        if isinstance(self.resp, Exception):
            raise self.resp
        return self.resp


def tg(http):
    return Telegram("TOKEN", "42", http)


@pytest.mark.parametrize("signal,reasoning", [
    ("neutral", "RSI 27.4"), ("", "RSI 27.4"), (None, "RSI 27.4"), ("pre-bull", ""), ("pre-bull", "   "), ("pre-bull", None),
])
def test_refuses_without_signal_or_reasoning(signal, reasoning):
    http = FakeHttp()
    with pytest.raises(NotifyError):
        tg(http).send("AAPL", signal, reasoning)
    assert http.calls == []  # nothing left the process


def test_sends_ticker_signal_reasoning():
    http = FakeHttp()
    tg(http).send("AAPL", "pre-bear", "RSI 78.1 overbought", 0.8, "finnhub")
    url, body = http.calls[0]
    assert url.endswith("/botTOKEN/sendMessage") and body["chat_id"] == "42"
    assert all(s in body["text"] for s in ("AAPL", "PRE-BEAR", "RSI 78.1", "80%", "finnhub"))


def test_truncates_to_telegram_limit():
    assert content("<b>" + "a" * 10000 + "</b>") == {"text": "a" * LIMIT}
    assert len(plain(format_pick("X", "pre-bull", "a" * 10000))) < LIMIT


def test_html_escaped_and_decision_shown():
    d = {"question": "Win?", "news": "A <b> & B", "model": "x/decider:free", "probability": 0.82, "answer": True,
         "target": {"side": "short", "take_profit_pct": 4.0, "stop_loss_pct": 3.0, "horizon_trading_days": 5,
                    "take_profit_price": 96.0, "stop_loss_price": 103.0, "chance_base_rate": 0.4}}
    t = format_pick("AAPL", "pre-bull", "rsi<30 & more", decision=d)
    assert "rsi&lt;30 &amp; more" in t and "A &lt;b&gt; &amp; B" in t
    assert all(s in plain(t) for s in ("Decision model answer", "YES", "82%", "chance alone: 40%", "short", "Take profit: 4% at 96.00", "Stop loss: 3% at 103.00", "x/decider:free", "rsi<30 & more"))
    assert "not available" in format_pick("AAPL", "pre-bull", "r", decision={"question": "q", "news": "n", "error": "e"})


def test_hedge_block_follows_the_decision_block():
    d = {"question": "Win long?", "news": "n", "model": "m", "probability": 0.3, "answer": False,
         "target": {"side": "long", "take_profit_pct": 4.0, "stop_loss_pct": 3.0, "horizon_trading_days": 5}}
    h = {**d, "question": "Win short?", "probability": 0.6, "answer": True, "target": {**d["target"], "side": "short"}}
    t = plain(format_pick("AAPL", "pre-bull", "r", decision={**d, "hedge": h}))
    assert t.index("Decision model answer\n") < t.index("Decision model answer (Hedge)\nWin short?") < t.index("Latest news")
    assert t.count("(Hedge)") == 1 and "Decision model answer (Hedge)" not in plain(format_pick("AAPL", "pre-bull", "r", decision=d))


def test_failure_does_not_leak_token():
    with pytest.raises(NotifyError) as e:
        tg(FakeHttp(requests.ConnectionError("https://api.telegram.org/botTOKEN/sendMessage"))).send(
            "AAPL", "pre-bull", "RSI 27.4")
    assert "TOKEN" not in str(e.value)


def test_ok_false_raises():
    with pytest.raises(NotifyError):
        tg(FakeHttp(Resp({"ok": False}))).send("AAPL", "pre-bull", "RSI 27.4")


def test_hashtags_for_search_and_reaction_hint():
    t = format_pick("BRK-B", "pre-bull", "RSI 27.4", 0.7, "yahoo", "some/model:free")
    assert "#BRK_B #pre_bull" in t and "some/model:free" in t and "👍" in t and "👎" in t


def test_send_returns_message_id():
    assert tg(FakeHttp(Resp({"ok": True, "result": {"message_id": 7}}))).send("AAPL", "pre-bull", "RSI 27.4") == 7


def test_send_text_plain_and_failure_safe():
    http = FakeHttp()
    tg(http).send_text("digest")
    assert http.calls[0][1]["text"] == "digest"
    with pytest.raises(NotifyError):
        tg(FakeHttp(Resp({"ok": False}))).send_text("x")


def test_console_prints_pick_and_keeps_v3(capsys):
    pick = {"ticker": "AAPL", "snapshot": {"source": "yahoo"}}
    assert Console().send_pick(pick, {"signal": "pre-bull", "reasoning": "RSI 27.4", "confidence": 0.7}) is None
    out = capsys.readouterr().out
    assert "#AAPL" in out and "RSI 27.4" in out and "React" not in out
    with pytest.raises(NotifyError):
        Console().send_pick(pick, {"signal": "neutral", "reasoning": "x", "confidence": 0.5})
