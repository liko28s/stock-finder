"""Compare models and prompt sets from calls.db. Usage: python -m stockfinder.evaluate [--horizon 5] [--db calls.db]
Operations: calls, success, validator pass, latency, tokens, cost. LAYERS: screener vs +AI vs +study vs final on the
same picks. CALIBRATION: reliability per decision model (V19). Outcomes (once enough later bars exist):
analysis and review calls (first vs final call) -> share that moved the called way and mean signed % after `horizon` days; decision calls -> share whose
logged trade won (take profit before stop loss) and the Brier score of the probability (lower is better; compare with
the base rate); PAIRED compares prompt sets only on the same inputs (see replay.py).
ponytail: first call per group/ticker/day only; counts bars strictly after the call's local date, from daily bars."""
import json
import sqlite3
import sys
from collections import defaultdict
from contextlib import closing
from statistics import mean

from . import decision, prompts
from .yahoo import Yahoo

GROUP = ("process", "prompt_set", "prompt_hash", "model")


def read(path):
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        rows = [dict(r) for r in db.execute("SELECT * FROM calls ORDER BY id")]
    for r in rows:
        for k in ("request", "result", "context"):
            r[k] = json.loads(r[k]) if r[k] else {}
    return rows


def grouped(rows, keys=GROUP):
    """keys missing from the row are looked up in its context (e.g. family, V17)."""
    by = defaultdict(list)
    for r in rows:
        by[tuple(str((r[k] if k in r else r["context"].get(k)) or "-") for k in keys)].append(r)
    return sorted(by.items())


def operations(rows):
    out = ["OPERATIONS (process / prompt set / prompt hash / model)"]
    for key, v in grouped(rows):
        judged = [r for r in v if r["valid"]]
        valid = f"{sum(r['valid'] == 'valid' for r in judged) / len(judged):.0%}" if judged else "-"
        out.append(f"  {' / '.join(key)}: calls={len(v)} ok={sum(r['ok'] for r in v) / len(v):.0%} valid={valid} "
                   f"secs={mean(r['secs'] or 0 for r in v):.1f} tokens={sum((r['tokens_in'] or 0) + (r['tokens_out'] or 0) for r in v)} "
                   f"cost=${sum(r['cost'] or 0 for r in v):.4f}")
    return "\n".join(out)


def current(prompt_set):
    """Hash of the set's current decision prompt; None for experiment rows (e.g. "bare") that aren't a prompt set."""
    try:
        return prompts.version(prompt_set, *decision.TEMPLATES)
    except (ValueError, OSError):
        return None


def asof(row):
    """Day the data belongs to: replayed calls keep the original date."""
    return (row["context"].get("asof") or row["ts"])[:10]


def score(row, bars, horizon):
    """bars: [(YYYY-MM-DD, high, low, close)]. None if not scorable (yet). Decision rows use their own logged trade."""
    ctx, res = row["context"], row["result"]
    close, target = ctx.get("close"), ctx.get("target") or {}
    is_dec = row["process"] == "decision"
    if is_dec and "take_profit_price" not in target:  # logged before the take-profit/stop-loss question
        return None
    h = target["horizon_trading_days"] if is_dec else horizon
    after = [b for b in bars if b[0] > asof(row)][:h]
    if not row["ok"] or not close or len(after) < h:
        return None
    if is_dec:
        label, _ = decision.settle(target["side"] == "long", close, target["take_profit_price"], target["stop_loss_price"],
                                   [b[1:] for b in after], h)
        hit = label == "tp"
        return {"hit": hit, "brier": (res["probability"] - hit) ** 2, "p": res["probability"]}
    if res.get("signal") not in ("pre-bull", "pre-bear"):
        return None
    move = float((after[-1][3] / close - 1) * 100 * (1 if res["signal"] == "pre-bull" else -1))  # float: yahoo bars are numpy; statistics.mean rejects numpy.bool
    return {"hit": move > 0, "move": move}


def outcomes(rows, bars_for, horizon=5):
    out = [f"OUTCOMES ({horizon} trading days; decisions use their logged horizon) by process / set / hash / model / family"]
    seen, cache, pairs = set(), {}, defaultdict(dict)
    for key, v in grouped([r for r in rows if r["process"] in ("analysis", "nvda", "review", "decision") and r["ok"]],
                          GROUP + ("family",)):
        got = []
        for r in v:
            if r["ticker"] not in cache:
                cache[r["ticker"]] = bars_for(r["ticker"])
            s = score(r, cache[r["ticker"]], horizon)
            if s and "brier" in s and r["prompt_hash"] == current(r["prompt_set"]):  # current text of a real set only  # same pick, model and trade under several prompt sets
                pair = (r["model"], r["pick_id"], json.dumps(r["context"]["target"], sort_keys=True))
                pairs[pair].setdefault(r["prompt_set"], s["brier"])
            once = (key, r["ticker"], asof(r))
            if s and once not in seen:
                seen.add(once)
                got.append(s)
        if not got:
            continue
        hit = mean(s["hit"] for s in got)
        extra = (f"brier={mean(s['brier'] for s in got):.3f} (base-rate brier={hit * (1 - hit):.3f})" if "brier" in got[0]
                 else f"mean move={mean(s['move'] for s in got):+.2f}%")
        out.append(f"  {' / '.join(key)}: n={len(got)} hit={hit:.0%} {extra}")
    if len(out) == 1:
        out.append("  nothing scorable yet: needs more trading days after the calls")
    for other in sorted({s for p in pairs.values() for s in p} - {"a"}):
        both = [(p["a"], p[other]) for p in pairs.values() if "a" in p and other in p]
        if both:
            a, b = (mean(x) for x in zip(*both))
            out.append(f"PAIRED a vs {other} (same inputs, n={len(both)}): brier a={a:.3f} {other}={b:.3f}")
    return "\n".join(out)


def layers(rows, bars_for, horizon=5):
    """V17/V19 ablation on the same dated inputs: every analysed pick scored as (1) the screener's call, (2) only when
    the AI agreed, (3) also when the study didn't contradict, (4) the final reviewed call. Mean signed % after
    `horizon` days from realized prices, per family; a layer earns its place only by beating the one before."""
    final = {r["pick_id"]: r["result"].get("signal") for r in rows if r["process"] == "review" and r["ok"] and r["pick_id"]}
    got, seen, cache = defaultdict(list), set(), {}
    for r in rows:
        ctx = r["context"]
        if r["process"] != "analysis" or not r["ok"] or ctx.get("screener_signal") not in ("pre-bull", "pre-bear"):
            continue
        if (once := (r["ticker"], asof(r))) in seen:
            continue
        seen.add(once)
        if r["ticker"] not in cache:
            cache[r["ticker"]] = bars_for(r["ticker"])
        sig, ai = ctx["screener_signal"], r["result"].get("signal")
        pos = (ctx.get("study") or {}).get("position") or 0
        calls = {"1 screener": sig, "2 +AI agrees": sig if ai == sig else None}
        calls["3 +study ok"] = calls["2 +AI agrees"] if pos * (1 if sig == "pre-bull" else -1) >= 0 else None
        calls["4 final"] = final.get(r["pick_id"], calls["3 +study ok"]) if calls["3 +study ok"] else None
        for layer, call in calls.items():
            sc = call in ("pre-bull", "pre-bear") and score({**r, "result": {"signal": call}}, cache[r["ticker"]], horizon)
            if sc:
                for fam in ("all", ctx.get("family") or "n/a"):
                    got[layer, fam].append(sc["move"])
    out = [f"LAYERS (same picks, mean signed move after {horizon} days; n = calls the layer let through)"]
    for (layer, fam), mv in sorted(got.items(), key=lambda kv: (kv[0][1] != "all", kv[0][1], kv[0][0])):
        out.append(f"  {fam:<9} {layer:<13} n={len(mv)} hit={mean(m > 0 for m in mv):.0%} mean={mean(mv):+.2f}%")
    if len(out) == 1:
        out.append("  nothing scorable yet")
    return "\n".join(out)


MIN_CALIBRATED = 50  # V19: below this many settled decisions per model, probabilities are display-only


def calibration(rows, bars_for):
    """V19: per decision model, Brier and a reliability table (predicted p vs realized win rate per 0.2 bin)."""
    by, cache = defaultdict(list), {}
    for r in rows:
        if r["process"] != "decision" or not r["ok"]:
            continue
        if r["ticker"] not in cache:
            cache[r["ticker"]] = bars_for(r["ticker"])
        if (sc := score(r, cache[r["ticker"]], 5)) and "p" in sc:
            by[r["model"] or "-"].append((sc["p"], sc["hit"]))
    out = ["CALIBRATION (decision models; trade won = tp before stop)"]
    for model, ps in sorted(by.items()):
        ok = "calibration usable" if len(ps) >= MIN_CALIBRATED else f"too few to rank or size by (< {MIN_CALIBRATED})"
        out.append(f"  {model}: n={len(ps)} brier={mean((p - h) ** 2 for p, h in ps):.3f} · {ok}")
        for lo in (0.0, 0.2, 0.4, 0.6, 0.8):
            b = [(p, h) for p, h in ps if lo <= p < lo + 0.2 or (lo == 0.8 and p == 1.0)]
            if b:
                out.append(f"    p {lo:.1f}-{lo + 0.2:.1f}: n={len(b)} predicted={mean(p for p, _ in b):.2f} "
                           f"won={mean(h for _, h in b):.2f}")
    if len(out) == 1:
        out.append("  nothing scorable yet")
    return "\n".join(out)


def yahoo_bars(ticker, yahoo=None):
    try:
        h = (yahoo or Yahoo()).ticker(ticker).history(period="2y", interval="1d").dropna(subset=["Close"])
    except Exception as e:  # yfinance raises assorted types
        print(f"{ticker}: history failed ({type(e).__name__})", file=sys.stderr)
        return []
    return [(str(i.date()), r["High"], r["Low"], r["Close"]) for i, r in h.iterrows()]


def main(argv=sys.argv[1:]):
    arg = lambda name, default: argv[argv.index(name) + 1] if name in argv else default
    rows = read(arg("--db", "calls.db"))
    h, bars = int(arg("--horizon", 5)), {}
    cached = lambda t: bars[t] if t in bars else bars.setdefault(t, yahoo_bars(t))
    print(operations(rows), outcomes(rows, cached, h), layers(rows, cached, h), calibration(rows, cached), sep="\n\n")


if __name__ == "__main__":
    main()
