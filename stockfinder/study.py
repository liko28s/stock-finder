"""Bull/bear study of one ticker, attached to every screened pick (run.py): each indicator rule is scored on ~5y of
daily bars by the configured trade (V15: [trade] tp / ATR stop / horizon, settled on highs and lows). Rules need an
edge over taking that trade every day (n >= 8, t >= 1: exploratory; t >= 2 and n >= 30 confirmatory). The vote
strategy is scored walk-forward (V16: purged expanding folds, refit per fold) as net expectancy per trade with a
bootstrap interval, max drawdown, per hypothesis family (V17), and the last settled trade is shown. The result goes
into the analysis prompt and the message, next to the newest headline.
By hand (report only, nothing sent): python -m stockfinder.study TICKER|--universe [--horizon 5]
ponytail: daily bars, fixed thresholds, flat bps costs; t-stats shrink n by the horizon to allow for
overlapping windows. News has no history, so it is NOT backtested."""
import logging
import sys
from math import sqrt
from random import Random
from statistics import mean, median, stdev

from . import decision
from .config import load
from .data import SourceError, rsi, technicals
from .decision import safe_news
from .yahoo import Yahoo

START, WINDOW, TRAIN = 60, 250, 0.7
COST_BPS, SHORT_BPS = 5.0, 3.0  # used when no [trade] config is given
MIN_N, MIN_T, MIN_DAYS = 8, 1.0, 100  # MIN_DAYS: less history than this says nothing
STRICT_N, STRICT_T = 30, 2.0  # V16: below this a picked rule is only exploratory
FOLDS, BOOT = 4, 1000

log = logging.getLogger(__name__)

# name -> (bull when, bear when). Every indicator the snapshot offers; atr_pct/volume_ratio are not directional alone,
# so they are tested through a move (volume) or as a regime split (atr, see regime()).
RULES = {
    "rsi<=30 / >=70": (lambda t: t["rsi"] <= 30, lambda t: t["rsi"] >= 70),
    "sma20 above/below sma50": (lambda t: t["sma20"] > t["sma50"], lambda t: t["sma20"] < t["sma50"]),
    "fresh golden/death cross": (lambda t: t["sma20_prev"] <= t["sma50_prev"] and t["sma20"] > t["sma50"],
                                 lambda t: t["sma20_prev"] >= t["sma50_prev"] and t["sma20"] < t["sma50"]),
    "close above/below sma20": (lambda t: t["close"] > t["sma20"], lambda t: t["close"] < t["sma20"]),
    "macd_hist >0 / <0": (lambda t: t["macd_hist"] > 0, lambda t: t["macd_hist"] < 0),
    "adx>25 with +DI/-DI": (lambda t: t["adx"] > 25 and t["plus_di"] > t["minus_di"],
                            lambda t: t["adx"] > 25 and t["minus_di"] > t["plus_di"]),
    "obv_slope20 >0.1 / <-0.1": (lambda t: t["obv_slope20"] > 0.1, lambda t: t["obv_slope20"] < -0.1),
    "ker10>=0.5 trend with ret5d": (lambda t: t["ker10"] >= 0.5 and t["ret5d"] > 0,
                                    lambda t: t["ker10"] >= 0.5 and t["ret5d"] < 0),
    "zscore20 <=-2 / >=2 (reversion)": (lambda t: t["zscore20"] <= -2, lambda t: t["zscore20"] >= 2),
    "ret1d >=+3% / <=-3% (momentum)": (lambda t: t["ret1d"] >= 3, lambda t: t["ret1d"] <= -3),
    "ret1d <=-3% / >=+3% (reversal)": (lambda t: t["ret1d"] <= -3, lambda t: t["ret1d"] >= 3),
    "ret5d >=+8% / <=-8% (momentum)": (lambda t: t["ret5d"] >= 8, lambda t: t["ret5d"] <= -8),
    "ret20d >=+15% / <=-15% (momentum)": (lambda t: t["ret20d"] >= 15, lambda t: t["ret20d"] <= -15),
    "volume x1.5 with ret1d sign": (lambda t: t["volume_ratio"] >= 1.5 and t["ret1d"] > 0,
                                    lambda t: t["volume_ratio"] >= 1.5 and t["ret1d"] < 0),
}
# V17: each rule tests one hypothesis; results are reported per family, never only pooled
FAMILY = {"rsi<=30 / >=70": "reversion", "zscore20 <=-2 / >=2 (reversion)": "reversion",
          "ret1d <=-3% / >=+3% (reversal)": "reversion",
          "sma20 above/below sma50": "trend", "fresh golden/death cross": "trend", "close above/below sma20": "trend",
          "macd_hist >0 / <0": "trend", "adx>25 with +DI/-DI": "trend", "ker10>=0.5 trend with ret5d": "trend",
          "ret1d >=+3% / <=-3% (momentum)": "momentum", "ret5d >=+8% / <=-8% (momentum)": "momentum",
          "ret20d >=+15% / <=-15% (momentum)": "momentum", "volume x1.5 with ret1d sign": "momentum",
          "obv_slope20 >0.1 / <-0.1": "momentum"}
FAMILIES = ("reversion", "trend", "momentum")


def indicators(h):
    """(bars [(high, low, close)], [(index, technicals)], dates) for every day from START on, each from the trailing
    WINDOW bars only, as live."""
    h = h.dropna(subset=["Close"])
    c, v, hi, lo = (h[k].tolist() for k in ("Close", "Volume", "High", "Low"))
    out = []
    for i in range(START, len(c)):
        s = slice(max(0, i - WINDOW + 1), i + 1)
        try:
            out.append((i, technicals(c[s], v[s], rsi(c[s]), hi[s], lo[s])))
        except SourceError:
            pass
    return list(zip(hi, lo, c)), out, [str(d.date()) for d in h.index]


def fwd(c, i, h):
    return (c[i + h] / c[i] - 1) * 100 if i + h < len(c) else None


def outcomes(bars, rows, spec):
    """V15: {(i, +1 long | -1 short): gross % of the configured trade opened at close i}, settled on the bars after
    it (tp / stop / close at the horizon). Rule-independent, so computed once per day and side."""
    out = {}
    for i, t in rows:
        if i + spec["days"] >= len(bars):
            continue
        for side in (1, -1):
            tp, sl = decision.levels(bars[i][2], side > 0, spec["tp"], spec["sl"], spec["atr_mult"], t.get("atr_pct"))
            out[i, side] = decision.settle(side > 0, bars[i][2], tp, sl, bars[i + 1:], spec["days"])[1]
    return out


def score(x, base, h):
    """x = trade % in the call's direction; edge vs the same-side trade taken every day (`base`)."""
    if len(x) < 2:
        return {"n": len(x), "hit": 0.0, "mean": 0.0, "edge": 0.0, "t": 0.0}
    m, se = mean(x), stdev(x) / sqrt(max(len(x) / h, 1))
    return {"n": len(x), "hit": sum(v > 0 for v in x) / len(x), "mean": m, "edge": m - base, "t": (m - base) / se if se else 0.0}


def test_rules(res_by, rows, h):
    """{rule: {"bull": stats, "bear": stats}} over rows with a settled trade (res_by = outcomes())."""
    rows = [(i, t) for i, t in rows if (i, 1) in res_by]
    base = {s: mean(res_by[i, s] for i, _ in rows) if rows else 0.0 for s in (1, -1)}
    return {name: {"bull": score([res_by[i, 1] for i, t in rows if bull(t)], base[1], h),
                   "bear": score([res_by[i, -1] for i, t in rows if bear(t)], base[-1], h)}
            for name, (bull, bear) in RULES.items()}


def pick(train_res):
    """Rules kept per side: enough samples, positive edge over the every-day trade, t >= MIN_T — on TRAIN only."""
    return {side: [n for n, r in train_res.items() if r[side]["n"] >= MIN_N and r[side]["edge"] > 0 and r[side]["t"] >= MIN_T]
            for side in ("bull", "bear")}


def exploratory(res, chosen):
    """Picked rules below the confirmatory bar (V16): many correlated rules are tried, so n >= MIN_N / t >= MIN_T is loose."""
    return [f"{s} {n}" for s in ("bull", "bear") for n in chosen[s] if res[n][s]["n"] < STRICT_N or res[n][s]["t"] < STRICT_T]


def only(chosen, family):
    return chosen if family is None else {s: [n for n in v if FAMILY[n] == family] for s, v in chosen.items()}


def votes(t, chosen):
    return {s: [n for n in chosen[s] if RULES[n][s == "bear"](t)] for s in ("bull", "bear")}


def position(t, chosen):
    v = votes(t, chosen)
    return (len(v["bull"]) > len(v["bear"])) - (len(v["bull"]) < len(v["bear"]))


def periods(bars, res_by, rows, chosen, spec):
    """Same trade the rules were picked on: signal at close i, the configured trade to close i+h at the latest, then
    decide again (no overlap). [(position, net %, buy&hold %)]; costs per switch, plus borrow on shorts."""
    h, out, prev, nxt = spec["days"], [], 0, None
    for i, t in rows:
        if (i, 1) not in res_by:
            break
        if nxt is not None and i < nxt:
            continue
        nxt, pos = i + h, position(t, chosen)
        gross = res_by[i, pos] if pos else 0.0
        net = gross - spec["cost_bps"] / 100 * abs(pos - prev) - (spec["short_bps"] / 100 if pos < 0 else 0)
        out.append((pos, net, (bars[i + h][2] / bars[i][2] - 1) * 100))
        prev = pos
    return out


def summarize(per, h, rng=None):
    """Total %, buy&hold %, exposure, hit, switches, max drawdown %, and per active trade: n, net expectancy % and a
    bootstrap 90% interval for it (V16)."""
    eq = bh = peak = 1.0
    dd, prev, trades = 0.0, 0, 0
    for pos, net, b in per:
        eq, bh = eq * (1 + net / 100), bh * (1 + b / 100)
        peak, dd = max(peak, eq), min(dd, eq / max(peak, eq) - 1)
        trades += pos != prev
        prev = pos
    act = [net for pos, net, _ in per if pos]
    ci = None
    if len(act) >= 2:
        rng = rng or Random(0)
        boots = sorted(mean(rng.choices(act, k=len(act))) for _ in range(BOOT))
        ci = (boots[int(BOOT * 0.05)], boots[int(BOOT * 0.95)])
    return {"days": len(per) * h, "strategy": (eq - 1) * 100, "buyhold": (bh - 1) * 100,
            "exposure": len(act) / len(per) if per else 0.0, "hit": sum(x > 0 for x in act) / len(act) if act else 0.0,
            "trades": trades, "maxdd": dd * 100, "n": len(act), "expectancy": mean(act) if act else 0.0, "ci": ci}


def walk_forward(bars, res_by, rows, spec, family=None):
    """V16: FOLDS expanding windows over the newer half. Each fold picks rules on everything before its window, with
    train trades purged so none closes inside it, then trades the window untouched. Returns the folds' periods."""
    h = spec["days"]
    usable = [r for r in rows if (r[0], 1) in res_by]
    cuts = [usable[int(len(usable) * (0.5 + k * 0.5 / FOLDS))][0] for k in range(FOLDS)] + [len(bars)]
    per = []
    for a, b in zip(cuts, cuts[1:]):
        chosen = only(pick(test_rules(res_by, [r for r in rows if r[0] + h < a], h)), family)
        per += periods(bars, res_by, [r for r in rows if a <= r[0] < b], chosen, spec)
    return per


def regime(c, rows, h):
    """atr_pct is not directional: does the forward move size differ when volatility is high?"""
    r = [(t["atr_pct"], abs(fwd(c, i, h))) for i, t in rows if i + h < len(c)]
    med = median(a for a, _ in r)
    hi, lo = [m for a, m in r if a > med], [m for a, m in r if a <= med]
    return f"atr_pct regime: mean |{h}d move| {mean(hi) if hi else 0:.1f}% when atr_pct>{med:.1f} vs {mean(lo):.1f}% below (sizing aid, not a direction)"


def fmt_rules(res, chosen):
    out = []
    for name, r in res.items():
        for side in ("bull", "bear"):
            s = r[side]
            out.append(f"  {'*' if name in chosen[side] else ' '} {side:<4} {FAMILY[name]:<9} {name:<36} n={s['n']:<4} "
                       f"hit={s['hit']:.0%} mean={s['mean']:+.2f}% edge={s['edge']:+.2f}% t={s['t']:+.1f}")
    return "\n".join(out)


def fmt_bt(bt):
    ci = f"[{bt['ci'][0]:+.2f}, {bt['ci'][1]:+.2f}]" if bt["ci"] else "n/a"
    return (f"{bt['n']} trades, net {bt['expectancy']:+.2f}%/trade (90% CI {ci}), max dd {bt['maxdd']:.1f}%, "
            f"total {bt['strategy']:+.1f}% vs buy&hold {bt['buyhold']:+.1f}%, exposure {bt['exposure']:.0%}, hit {bt['hit']:.0%}")


def strategy_text(st):
    """The study as the analysis prompt sees it."""
    bt, chosen, v = st["bt"], st["chosen"], st["votes"]
    fam = sorted({FAMILY[n] for s in v.values() for n in s})
    return (f"bull rules: {'; '.join(chosen['bull']) or 'none'}\nbear rules: {'; '.join(chosen['bear']) or 'none'}\n"
            f"firing today: bull {v['bull'] or 'none'}, bear {v['bear'] or 'none'} (families: {', '.join(fam) or 'none'})\n"
            f"rule signal: {st['rule_signal']}" + (" (exploratory rules only)" if st.get("exploratory") else "") + "\n"
            f"walk-forward out-of-sample ({bt['days']} days): {fmt_bt(bt)}\n"
            + "".join(f"  {f}: {fmt_bt(b)}\n" for f, b in st.get("families", {}).items()) + st["today"])


def build(ticker, yahoo, trade=None, horizon=None):
    """{rule_signal, position, votes, chosen, bt, families, exploratory, today, report}. trade: the [trade] config
    (V15), horizon overrides its days. Raises SourceError when history is too short."""
    sp = {**decision.spec(trade), "cost_bps": (trade or {}).get("cost_bps", COST_BPS),
          "short_bps": (trade or {}).get("short_bps", SHORT_BPS)}
    if horizon:
        sp["days"] = horizon
    h = sp["days"]
    hist = yahoo.ticker(ticker).history(period="5y", interval="1d")
    bars, rows, days = indicators(hist)
    c = [b[2] for b in bars]
    res_by = outcomes(bars, rows, sp)
    usable = [r for r in rows if (r[0], 1) in res_by]
    if len(usable) < MIN_DAYS:
        raise SourceError(f"{ticker}: only {len(usable)} usable days")
    cut = usable[int(len(usable) * TRAIN)][0]
    # purge: a train trade must close before the test starts, or test prices leak into rule picking
    train, test = [r for r in rows if r[0] + h < cut], [r for r in rows if r[0] >= cut]
    res_tr, res_te = test_rules(res_by, train, h), test_rules(res_by, test, h)
    chosen_tr = pick(res_tr)
    bt = summarize(walk_forward(bars, res_by, rows, sp), h)  # honest out-of-sample check of the procedure
    fams = {f: summarize(walk_forward(bars, res_by, rows, sp, f), h) for f in FAMILIES}
    res_all = test_rules(res_by, rows, h)
    chosen = pick(res_all)  # deployed strategy: same procedure refit on all history
    bt_all = summarize(periods(bars, res_by, rows, chosen, sp), h)  # in-sample by construction
    weak = exploratory(res_all, chosen)

    i_now, t_now = rows[-1]
    word = {1: "BULL (long)", -1: "BEAR (short)", 0: "flat"}
    past = next(((i, t) for i, t in reversed(rows) if i + h <= i_now), None)  # latest call whose trade is over
    if past:
        pos_p = position(past[1], chosen)
        r = res_by.get((past[0], pos_p), 0.0) if pos_p else 0.0
        today = (f"last settled test: signal at {days[past[0]]} close = {word[pos_p]}, {h}-day trade to {days[past[0] + h]} "
                 f"-> {r:+.2f}% gross")
    else:
        today = "last settled test: none"
    v = votes(t_now, chosen)
    pos_now = position(t_now, chosen)
    trade_line = (f"trade: tp {sp['tp']:g}%, stop {sp['atr_mult'] or 0:g}x ATR max {sp['sl']:g}%, {h} days, "
                  f"cost {sp['cost_bps']:g}bps/switch + {sp['short_bps']:g}bps/short")
    report = "\n".join([
        f"{ticker} bull/bear study · {days[i_now]} · {trade_line}",
        f"train {days[train[0][0]]}..{days[train[-1][0]]} ({len(train)}d, purged {h}d), test {days[test[0][0]]}..{days[test[-1][0]]} ({len(test)}d)",
        "", "TRAIN rules (* = picked on train only)", fmt_rules(res_tr, chosen_tr),
        "", "TEST rules (out-of-sample, * = picked on train)", fmt_rules(res_te, chosen_tr), "",
        "ALL-history rules (* = deployed)", fmt_rules(res_all, chosen), "", regime(c, rows, h), "",
        f"WALK-FORWARD ({FOLDS} folds, purged, refit per fold) all rules: {fmt_bt(bt)}",
        *(f"  {f:<9}: {fmt_bt(b)}" for f, b in fams.items()),
        f"DEPLOYED (refit on all)  bull {chosen['bull'] or 'none'} / bear {chosen['bear'] or 'none'}",
        f"  in-sample: {fmt_bt(bt_all)}",
        f"  exploratory (n<{STRICT_N} or t<{STRICT_T:g}): {', '.join(weak) or 'none'}",
        today, "",
        f"TODAY signal for next session: {word[pos_now]} (bull votes {v['bull'] or 'none'}; bear votes {v['bear'] or 'none'})"])
    return {"rule_signal": word[pos_now], "position": pos_now, "votes": v, "chosen": chosen, "bt": bt, "families": fams,
            "exploratory": bool(weak) and len(weak) == sum(map(len, chosen.values())), "today": today, "report": report}


def enrich(pick, yahoo, enabled=True, news=safe_news, trade=None):
    """Adds pick["news"] and, if enabled, pick["study"] on the pick's own trade (V15: config [trade] + its overrides).
    Extras: a failure is logged and the pick goes on without."""
    pick["news"] = news(pick["ticker"])
    if enabled:
        try:
            pick["study"] = build(pick["ticker"], yahoo, {**(trade or {}), **(pick.get("trade") or {})})
        except Exception as e:  # yfinance raises assorted types; type only
            log.warning("%s: study skipped (%s)", pick["ticker"], type(e).__name__)


def universe(tickers, yahoo, trade, horizon=None, out=print):
    """T45: the same walk-forward per family, pooled over many tickers (one ticker proves little). Per family:
    trades, net expectancy with its interval, hit. ponytail: Yahoo has no delisted names, so this universe is
    survivor-biased (results flatter); the config list is hand-picked, not point-in-time."""
    pooled = {f: [] for f in (None, *FAMILIES)}
    sp = {**decision.spec(trade), "cost_bps": trade.get("cost_bps", COST_BPS), "short_bps": trade.get("short_bps", SHORT_BPS)}
    if horizon:
        sp["days"] = horizon
    for t in tickers:
        try:
            bars, rows, _ = indicators(yahoo.ticker(t).history(period="5y", interval="1d"))
            res_by = outcomes(bars, rows, sp)
            if sum((r[0], 1) in res_by for r in rows) < MIN_DAYS:
                raise SourceError("short history")
        except Exception as e:  # yfinance raises assorted types
            out(f"  {t}: skipped ({type(e).__name__})")
            continue
        for f in pooled:
            pooled[f] += walk_forward(bars, res_by, rows, sp, f)
    out(f"UNIVERSE walk-forward, {len(tickers)} tickers, {sp['days']}-day trade (survivor-biased: no delisted names)")
    for f, per in pooled.items():
        b = summarize(per, sp["days"])  # totals compound across tickers: meaningless here, so per trade only
        ci = f"[{b['ci'][0]:+.2f}, {b['ci'][1]:+.2f}]" if b["ci"] else "n/a"
        out(f"  {f or 'all rules':<9}: {b['n']} trades, net {b['expectancy']:+.2f}%/trade (90% CI {ci}), hit {b['hit']:.0%}")


def main(argv=sys.argv[1:]):
    if not argv or (argv[0].startswith("-") and argv[0] != "--universe"):
        sys.exit("usage: python -m stockfinder.study TICKER|--universe [--horizon 5]")
    h = int(argv[argv.index("--horizon") + 1]) if "--horizon" in argv else None
    cfg = load()
    if argv[0] == "--universe":
        tickers = list(dict.fromkeys([*cfg.universe.get("tickers", []), *cfg.watchlist.get("tickers", [])]))
        return universe(tickers, Yahoo(), cfg.trade, h)
    ticker = argv[0].upper()
    print(build(ticker, Yahoo(), cfg.trade, h)["report"], f"\nNEWS: {safe_news(ticker)}")


if __name__ == "__main__":
    main()
