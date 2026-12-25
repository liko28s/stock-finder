from types import SimpleNamespace

from stockfinder.market import gate, message, regime
from stockfinder.run import market_view

UP = [100 + i * 0.1 for i in range(250)]


def test_regimes():
    assert regime(UP, {})["state"] == "uptrend"
    down = UP[::-1]
    assert regime(down, {})["state"] == "downtrend" and regime(down, {})["exposure"] == 0
    assert gate("pre-bull", regime(down, {})) is False and gate("pre-bear", regime(down, {})) is True
    assert gate("pre-bear", regime(UP, {})) is False and gate("pre-bull", None) is True


def test_reversal_event():
    closes = [200 - i * 0.2 for i in range(240)] + [150.0] * 9 + [155.0]  # fell, bottomed, +3.3% bounce
    mk = regime(closes, {})
    assert any("REVERSAL:" in e for e in mk["events"]) and "REVERSAL" in message("SPY", mk)


def test_market_view_dedupes():
    sent = []
    notifier = SimpleNamespace(send_text=sent.append)
    primary = SimpleNamespace(closes=lambda s: UP)
    cfg = SimpleNamespace(market={"enabled": True})
    seen = {}
    assert market_view(cfg, primary, notifier, seen)["state"] == "uptrend"
    market_view(cfg, primary, notifier, seen)
    assert len(sent) == 1
    assert market_view(SimpleNamespace(market={}), primary, notifier, seen) is None
