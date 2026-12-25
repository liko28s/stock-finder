from stockfinder.missed import parse_log, parse_review, stats
from stockfinder.ai import AIError
import pytest

LOG = """2026-11-08 10:00:00,1 WARNING OLD: no alert, AI verdict unusable: x
2026-11-10 10:00:00,1 WARNING AAA: no alert, AI verdict unusable: x
2026-11-10 10:30:00,1 WARNING AAA: no alert, AI verdict unusable: y
2026-11-10 10:30:00,1 INFO BBB: model=m ok 1.0s tokens=5
2026-11-11 10:30:00,1 WARNING CCC: no alert, AI verdict unusable: z"""


def test_parse_log_dedupes_and_filters():
    assert parse_log(LOG, "2026-11-09") == [("2026-11-10", "AAA"), ("2026-11-11", "CCC")]


def test_stats_and_review_schema():
    r = [{"signal": "pre-bull", "last": 2.0, "mfe": 4.0, "mae": -1.0}, {"signal": "pre-bull", "last": -2.0, "mfe": 1.0, "mae": -3.0}]
    assert stats(r) == "pre-bull: n=2, win=50%, last=+0.0%, mfe=+2.5%, mae=-2.0%"
    assert parse_review('{"summary": "s", "still_actionable": ["A"], "adjustments": []}')["summary"] == "s"
    with pytest.raises(AIError):
        parse_review('{"summary": "s"}')
