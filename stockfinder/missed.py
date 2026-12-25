"""Review signals that never became alerts (AI backend down) as one set against today's prices.
Replays each (ticker, day) from scan.log through the screener rules on daily Yahoo bars, measures the move since,
and asks one model to judge the batch. Usage: python -m stockfinder.missed [--since YYYY-MM-DD] [--no-ai] [--prompts b]
ponytail: daily-close replay, not Jesse (needs Postgres+Redis, crypto-first candles); intraday entry differs slightly."""
import json
import logging
import re
import sys
from collections import defaultdict

from .ai import AIError, Analyzer, rounded
from .calllog import CallLog
from .config import load
from .data import SourceError, rsi, technicals
from .postmortem import excursions
from . import prompts
from .screener import classify_ex
from .yahoo import Yahoo

LINE = re.compile(r"^(\d{4}-\d\d-\d\d) \S+ WARNING (\S+): no alert, AI verdict unusable")


def parse_log(text, since):
    """Sorted unique (day, ticker) of picks that reached the AI and got no verdict, from `since` on."""
    return sorted({(m[1], m[2]) for l in text.splitlines() if (m := LINE.match(l)) and m[1] >= since}, key=lambda x: x)


def replay(tk, day, h, th):
    """Row for one missed pick, or None if the rules don't fire on that day's daily bars or no later bars exist."""
    cut, after = h[h.index.strftime("%Y-%m-%d") <= day], h[h.index.strftime("%Y-%m-%d") > day]
    if after.empty:
        return None
    c = cut["Close"].tolist()
    try:
        t = technicals(c, cut["Volume"].tolist(), rsi(c), cut["High"].tolist(), cut["Low"].tolist())
    except SourceError:
        return None
    signal, trigger = classify_ex({"technicals": t}, th)
    if not signal:
        return None
    bars = [{"date": str(i.date()), "high": r["High"], "low": r["Low"], "close": r["Close"]} for i, r in after.iterrows()]
    return {"ticker": tk, "day": day, "signal": signal, "trigger": trigger, "entry": c[-1], "now": bars[-1]["close"],
            "rsi": t["rsi"], "volx": t["volume_ratio"], "ret1d": t["ret1d"], **excursions(signal, c[-1], bars)}


def stats(rows):
    by = defaultdict(list)
    for r in rows:
        by[r["signal"]].append(r)
    return "\n".join(
        f"{s}: n={len(v)}, win={sum(r['last'] > 0 for r in v) / len(v):.0%}, last={sum(r['last'] for r in v) / len(v):+.1f}%, "
        f"mfe={sum(r['mfe'] for r in v) / len(v):+.1f}%, mae={sum(r['mae'] for r in v) / len(v):+.1f}%" for s, v in by.items())


def fmt(r):
    return (f"{r['ticker']} {r['day']} {r['signal']}/{r['trigger']} entry={r['entry']:.2f} now={r['now']:.2f} "
            f"last={r['last']:+.1f}% mfe={r['mfe']:+.1f}% mae={r['mae']:+.1f}% rsi={r['rsi']:.0f} "
            f"volx={r['volx']:.1f} ret1d={r['ret1d']:+.1f}%")


def parse_review(text):
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
    try:
        v = json.loads(text)
    except ValueError as e:
        raise AIError("reply is not JSON") from e
    if not (isinstance(v, dict) and isinstance(v.get("summary"), str) and all(
            isinstance(v.get(k), list) and all(isinstance(x, str) for x in v[k]) for k in ("still_actionable", "adjustments"))):
        raise AIError("bad review schema")
    return v


def main(argv=sys.argv[1:], config_path="config.toml", log_path="scan.log"):
    since = argv[argv.index("--since") + 1] if "--since" in argv else "2026-11-09"
    cfg, yahoo = load(config_path), Yahoo()
    prompts.override(cfg.ai, argv)
    picks = parse_log(open(log_path).read(), since)
    hist, rows = {}, []
    for day, tk in picks:
        if tk not in hist:
            try:
                hist[tk] = yahoo.ticker(tk).history(period="1y", interval="1d").dropna(subset=["Close"])
            except Exception as e:  # yfinance raises assorted types
                logging.warning("%s: history failed (%s)", tk, type(e).__name__)
                hist[tk] = None
        if hist[tk] is not None and (r := replay(tk, day, hist[tk], cfg.thresholds)):
            rows.append(r)
    print(f"{len(picks)} missed ticker-days since {since}, {len(rows)} reproduced by the rules on daily bars\n")
    if not rows:
        return
    print("\n".join(fmt(r) for r in rows), "\n\n" + stats(rows))
    if "--no-ai" in argv:
        return
    analyzer = Analyzer(cfg.ai, cfg.keys, calls=CallLog())
    prompt = prompts.load("missed_review", analyzer.prompt_set).format(rows="\n".join(fmt(r) for r in rows), stats=stats(rows),
                                                                   indicators=prompts.load("indicators", analyzer.prompt_set))
    meta = analyzer.meta("missed_review", None, ("missed_review", "indicators"), context={"rows": rows})
    rv = analyzer._roll(prompt, parse_review, "missed-review", meta)
    print(f"\nReview (AI: {rv.get('model')}):\n{rv['summary']}\nStill actionable: {', '.join(rv['still_actionable']) or 'none'}")
    print("".join(f"\n• {a}" for a in rv["adjustments"]))


if __name__ == "__main__":
    main()
