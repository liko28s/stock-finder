"""Test the missed-review suggestions: walk the screener rules over ~1y of daily bars for every ticker the scanner has
touched, record the forward 5-day move of each call, then compare what each suggested filter would DROP vs KEEP.
Good filter = dropped group worse than kept group, in both the period the AI derived it from and the earlier one.
Usage: python -m stockfinder.backtest [--split 2026-11-09] [--horizon 5]
ponytail: daily closes, ticker pool = names seen in scan.log + config (survivor/mover-biased); no costs/slippage."""
import re
import sys
from statistics import mean, stdev

from .config import load
from .data import SourceError, rsi, technicals
from .postmortem import excursions
from .screener import classify_ex
from .yahoo import Yahoo

TK = re.compile(r"^\d{4}-\d\d-\d\d \S+ (?:INFO|WARNING) ([A-Z][A-Z0-9.=-]{0,7}): ")

# name -> True when the filter would drop that call (the AI's suggestions, verbatim thresholds)
FILTERS = {
    "bull momentum ret1d>15%": lambda r: r["signal"] == "pre-bull" and r["trigger"] == "momentum" and r["ret1d"] > 15,
    "bear extreme needs rsi>=75 & volx>=2.5": lambda r: r["signal"] == "pre-bear" and r["trigger"] == "extreme"
                                                       and not (r["rsi"] >= 75 and r["volx"] >= 2.5),
    "momentum needs volx>=3 & |ret1d|<=10": lambda r: r["trigger"] == "momentum" and not (r["volx"] >= 3 and abs(r["ret1d"]) <= 10),
}


def walk(tk, h, th, horizon):
    """Every day the rules fire, with the forward `horizon`-day outcome. Only days with a full horizon after them."""
    c, v, hi, lo = (h[k].tolist() for k in ("Close", "Volume", "High", "Low"))
    days, out = [str(i.date()) for i in h.index], []
    for i in range(60, len(c) - horizon):
        try:
            t = technicals(c[:i + 1], v[:i + 1], rsi(c[:i + 1]), hi[:i + 1], lo[:i + 1])
        except SourceError:
            continue
        signal, trigger = classify_ex({"technicals": t}, th)
        if signal:
            bars = [{"date": days[j], "high": hi[j], "low": lo[j], "close": c[j]} for j in range(i + 1, i + 1 + horizon)]
            out.append({"ticker": tk, "day": days[i], "signal": signal, "trigger": trigger, "rsi": t["rsi"],
                        "volx": t["volume_ratio"], "ret1d": t["ret1d"], **excursions(signal, c[i], bars)})
    return out


def line(name, rows):
    if not rows:
        return f"  {name:<42} n=0"
    x = [r["last"] for r in rows]
    se = f" ±{stdev(x) / len(x) ** 0.5:.1f}" if len(x) > 1 else ""
    return f"  {name:<42} n={len(x):<4} win={sum(v > 0 for v in x) / len(x):.0%}  last={mean(x):+.2f}%{se}  mae={mean(r['mae'] for r in rows):+.1f}%"


def report(rows):
    out = [line("all calls", rows)]
    for k in sorted({(r["signal"], r["trigger"]) for r in rows}):  # which call type carries the (non-)edge
        out.append(line("/".join(k), [r for r in rows if (r["signal"], r["trigger"]) == k]))
    for name, drop in FILTERS.items():
        out += [line(f"{name}: DROPPED", [r for r in rows if drop(r)]), line(f"{name}: KEPT", [r for r in rows if not drop(r)])]
    return "\n".join(out)


def main(argv=sys.argv[1:], config_path="config.toml", log_path="scan.log"):
    arg = lambda k, d: argv[argv.index(k) + 1] if k in argv else d
    split, horizon = arg("--split", "2026-11-09"), int(arg("--horizon", 5))
    cfg, yahoo = load(config_path), Yahoo()
    pool = list(dict.fromkeys([*cfg.universe["tickers"], *(m[1] for l in open(log_path) if (m := TK.match(l)))]))
    rows = []
    for tk in pool:
        try:
            rows += walk(tk, yahoo.ticker(tk).history(period="1y", interval="1d").dropna(subset=["Close"]), cfg.thresholds, horizon)
        except Exception as e:  # yfinance raises assorted types; one bad ticker must not kill the run
            print(f"skip {tk}: {type(e).__name__}", file=sys.stderr)
    print(f"{len(pool)} tickers, {len(rows)} calls, {horizon}-day forward move; 'last' = mean % in call direction\n")
    print(f"IN-SAMPLE (signals since {split}, where the AI found the patterns)\n" + report([r for r in rows if r["day"] >= split]))
    print(f"\nOUT-OF-SAMPLE (before {split})\n" + report([r for r in rows if r["day"] < split]))


if __name__ == "__main__":
    main()
