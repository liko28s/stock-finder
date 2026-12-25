from stockfinder.backtest import FILTERS, line

ROW = {"signal": "pre-bull", "trigger": "momentum", "ret1d": 20, "rsi": 50, "volx": 4, "last": 1.0, "mae": -2.0}


def test_filters_drop_expected_rows():
    f = list(FILTERS.values())
    assert f[0](ROW) and not f[0]({**ROW, "ret1d": 10})                       # bull momentum spike
    bear = {**ROW, "signal": "pre-bear", "trigger": "extreme", "rsi": 80, "volx": 3}
    assert not f[1](bear) and f[1]({**bear, "rsi": 35})                       # keep only overbought+volume
    assert f[2]({**ROW, "volx": 2}) and f[2](ROW) and not f[2]({**ROW, "ret1d": 8})
    assert "n=0" in line("x", [])
