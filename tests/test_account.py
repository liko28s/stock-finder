from stockfinder import decision
from stockfinder.config import load
from stockfinder.telegram import decision_block, plain

ACC = {"budget_usd": 2000, "risk_pct": 1.0, "max_position_pct": 50, "fee_per_side_usd": 1.0, "cfd_spread_pct": 0.15}


def test_long_stock_size_risk_and_fees():
    p = decision.position(ACC, "long", 3.0, 4.4)
    assert p["instrument"] == "stock" and p["size_usd"] == 409 and p["fees_usd"] == 2.0
    assert abs(p["loss_usd"] - 20.0) < 0.05 and p["win_usd"] == round(409.09 * 0.03 - 2, 2)
    assert p["break_even"] == round(20 / (20 + p["win_usd"]), 2)  # fees push it above 4.4 / 7.4 = 59%
    assert p["break_even"] > round(4.4 / 7.4, 2)


def test_short_is_cfd_spread_and_size_capped():
    p = decision.position(ACC, "short", 4.0, 8.0)
    assert p["instrument"] == "CFD" and p["size_usd"] == round(20 / 0.083) and p["fees_usd"] == round(p["size_usd"] * 0.003, 2)
    assert decision.position(ACC, "long", 4.0, 0.5)["size_usd"] == 1000  # tiny stop: max_position_pct caps it


def test_target_break_even_includes_fees_and_message_shows_position():
    t = decision.target({"close": 100.0, "atr_pct": 2.2}, "pre-bull", 10, 3.0, 8.0, 2.0, account=ACC)
    assert t["break_even"] == t["position"]["break_even"] > round(4.4 / 7.4, 2)
    text = plain(decision_block({"question": "q", "model": "m", "probability": 0.7, "answer": False, "target": t}))
    assert "Suggested position: 409 USD stock" in text and "at stop: −20.00 USD" in text and "after fees" in text
    assert "position" not in decision.target({"close": 100.0}, "pre-bull")  # no account: unchanged


def test_config_has_the_etoro_account():
    a = load().account
    assert a["budget_usd"] == 1000 and a["fee_per_side_usd"] == 1.0 and a["cfd_spread_pct"] == 0.15
