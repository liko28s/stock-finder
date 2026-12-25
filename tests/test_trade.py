"""V15: one trade spec, one label, every layer."""
from stockfinder import decision
from stockfinder.ai import Analyzer
from stockfinder.config import TRADE_DEFAULTS, load


def test_settle_stop_first_tp_timeout_pending():
    bars = [(101, 99, 100), (105, 99, 104), (103, 96, 97)]
    assert decision.settle(True, 100, 104, 97, bars, 3) == ("tp", 4.0)
    assert decision.settle(True, 100, 104, 97, [(105, 96, 100)], 3)[0] == "sl"  # both same bar -> stop
    assert decision.settle(False, 100, 96, 103, bars, 3) == ("sl", -3.0)
    assert decision.settle(True, 100, 110, 90, bars, 3) == ("timeout", -3.0)
    assert decision.settle(True, 100, 110, 90, bars[:2], 3) == (None, None)


def test_config_trade_drives_the_decision_question(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text('[ai]\nbackend = "ollama"\ntake_profit_pct = 9.0\n[trade]\nstop_loss_pct = 5.0\nstop_loss_atr = 0\n')
    cfg = load(p, env={})
    assert cfg.trade == {**TRADE_DEFAULTS, "take_profit_pct": 9.0, "stop_loss_pct": 5.0, "stop_loss_atr": 0}
    goal = Analyzer(cfg.ai, cfg.keys).target({"close": 100, "atr_pct": 1.0}, "pre-bull")
    assert (goal["take_profit_pct"], goal["stop_loss_pct"], goal["horizon_trading_days"]) == (9.0, 5.0, 5)
    wl = Analyzer(cfg.ai, cfg.keys).target({"close": 100}, "pre-bull", {"decision_horizon_days": 10})
    assert wl["horizon_trading_days"] == 10 and wl["stop_loss_pct"] == 5.0
