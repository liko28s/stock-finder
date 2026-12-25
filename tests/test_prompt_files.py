"""V14: model-bound text lives in prompts/, not in Python."""
from pathlib import Path

from stockfinder import ai, screener

PKG = Path(ai.__file__).parent
SNAP = {"source": "yahoo", "fundamentals": {}, "technicals": {"rsi": 25.0, "close": 10.0}}


def test_no_prompt_wording_in_python():  # ponytail: phrase grep, catches the usual leaks (the old `why` strings)
    for f in PKG.glob("*.py"):
        text = f.read_text()
        for phrase in ("judge whether", "You are a", "large 1-day move", "exhausted spike"):
            assert phrase not in text, f"{f.name}: prompt text '{phrase}' belongs in prompts/"


def test_trigger_why_comes_from_why_json():
    for trigger, want in (("momentum", "large 1-day move"), ("extreme", "RSI extreme or moving-average"), ("watchlist", "RSI 30 or lower")):
        pick = {"ticker": "X", "signal": "pre-bull", "trigger": trigger, "snapshot": SNAP}
        if trigger == "watchlist":
            pick = screener.watchlist_pick("X", SNAP, {"rsi_max": 30, "take_profit_pct": 3.0, "decision_horizon_days": 10})
        assert want in ai.build_prompt(pick)
