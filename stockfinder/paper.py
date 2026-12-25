"""Paper account (V21): a simulated 1000 USD that trades the screener's oversold-long rule on eToro bid/ask, pays the
fixed fee on every open and close, and is judged against SPY bought and held on the same quotes. Simulation only:
no order endpoint is ever called (see etoro.py) and nothing here touches a broker.

Fills: buy at the ask, sell at the observed bid (a stop that gapped is filled at the worse bid, never at the stop).
Equity of both the account and the SPY benchmark is shown net of the closing fee, so they compare like for like."""
import json
import logging
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

from .etoro import EToroError, from_keys
from .screener import NY
from .telegram import NotifyError, esc

log = logging.getLogger(__name__)
STATE, LEDGER = "paper_state.json", "paper_ledger.jsonl"
MIN_POSITION = 50.0  # USD: below this the fixed fee is a silly share of the trade


def new_state(start=1000.0):
    return {"start": start, "cash": start, "positions": [], "closed": [], "bench": None, "since": None,
            "last_scan": 0.0, "day": None, "opened_today": [], "summary_week": None}


def load_state(path=STATE, start=1000.0):
    p = Path(path)
    return json.loads(p.read_text()) if p.exists() else new_state(start)


def save_state(state, path=STATE):
    Path(path).write_text(json.dumps(state, indent=1))


def appender(path=LEDGER):
    def add(event):  # append-only: one JSON object per line, never rewritten
        with open(path, "a") as f:
            f.write(json.dumps(event) + "\n")
    return add


def in_session(ts):
    """US regular session, Mon-Fri 9:30-16:00 New York. ponytail: holidays count as sessions (no quote = no fill)."""
    d = datetime.fromtimestamp(ts, NY)
    return d.weekday() < 5 and 570 <= d.hour * 60 + d.minute < 960


def add_weekdays(ts, n):
    """Close (16:00 NY) of the n-th weekday after ts. ponytail: holidays ignored."""
    d = datetime.fromtimestamp(ts, NY).replace(hour=16, minute=0, second=0, microsecond=0)
    while n > 0:
        d += timedelta(days=1)
        n -= d.weekday() < 5
    return d.timestamp()


def open_position(state, symbol, q, yahoo_close, now, size_usd, fee, tp, sl, days, add):
    """Buy at the ask. Returns the position, or None when cash cannot cover a worthwhile position plus the fee."""
    size = min(size_usd, state["cash"] - fee)
    if size < MIN_POSITION:
        return None
    pos = {"symbol": symbol, "qty": size / q["ask"], "size": size, "entry": q["ask"], "ts": now, "fee_open": fee,
           "stop": q["ask"] * (1 - sl / 100), "target": q["ask"] * (1 + tp / 100), "deadline": add_weekdays(now, days),
           "yahoo_close": yahoo_close}
    state["cash"] -= size + fee
    state["positions"].append(pos)
    add({"type": "open", "ts": now, **pos})
    return pos


def exit_reason(pos, bid, now):
    if bid <= pos["stop"]:
        return "stop"
    if bid >= pos["target"]:
        return "target"
    return "time" if now >= pos["deadline"] else None


def close_position(state, pos, bid, reason, now, fee, add):
    """Sell at the bid. Net pnl includes both fees."""
    state["positions"].remove(pos)
    state["cash"] += pos["qty"] * bid - fee
    pnl = pos["qty"] * bid - fee - pos["size"] - pos["fee_open"]
    trade = {"symbol": pos["symbol"], "entry": pos["entry"], "exit": bid, "reason": reason, "pnl": pnl,
             "pct": pnl / pos["size"] * 100, "fees": pos["fee_open"] + fee, "ts_open": pos["ts"], "ts": now,
             "gap_pct": (pos["entry"] / pos["yahoo_close"] - 1) * 100 if pos.get("yahoo_close") else None}
    state["closed"].append(trade)
    add({"type": "close", **trade})
    return trade


def equity(state, bids, fee):
    """Cash plus open positions at the bid, net of the fee each would pay to close."""
    return state["cash"] + sum(p["qty"] * bids[p["symbol"]] - fee for p in state["positions"])


def bench_open(state, q, now, fee, add):
    """SPY held from day one: all the cash (minus the buy fee) at the first ask."""
    state["bench"] = {"shares": (state["start"] - fee) / q["ask"], "entry": q["ask"], "ts": now, "fee": fee}
    state["since"] = now
    add({"type": "bench_open", "ts": now, **state["bench"]})


def summary(state, bids, bench_bid, fee, now, window=(20, 12)):
    """Account vs SPY, net of fees. Window ends at `window` trades or weeks, whichever comes first; at its end the
    strategy is kept only when it had at least that many trades and returned at least what SPY did."""
    eq = equity(state, bids, fee)
    b = state["bench"]
    bench = b["shares"] * bench_bid - fee if b else state["start"]
    ret, bret = (eq / state["start"] - 1) * 100, (bench / state["start"] - 1) * 100
    cl = state["closed"]
    weeks = (now - state["since"]) / 604800 if state["since"] else 0.0
    gaps = [t["gap_pct"] for t in cl if t.get("gap_pct") is not None] + \
           [(p["entry"] / p["yahoo_close"] - 1) * 100 for p in state["positions"] if p.get("yahoo_close")]
    need_n, need_w = window
    done = len(cl) >= need_n or weeks >= need_w
    verdict = ("KEEP: at least SPY after fees" if len(cl) >= need_n and ret >= bret else
               "SWITCH OFF: not better than SPY after fees, or too few trades") if done else \
        f"window open: {len(cl)}/{need_n} trades, {weeks:.1f}/{need_w} weeks"
    return {"equity": eq, "bench": bench, "ret": ret, "bench_ret": bret, "edge": ret - bret, "trades": len(cl),
            "wins": sum(t["pnl"] > 0 for t in cl), "fees": sum(t["fees"] for t in cl) + sum(p["fee_open"] for p in state["positions"]),
            "open": len(state["positions"]), "gap": sum(gaps) / len(gaps) if gaps else None, "weeks": weeks,
            "verdict": verdict}


def fmt_summary(s):
    gap = "n/a" if s["gap"] is None else f"{s['gap']:+.2f}%"
    return (f"📒 <b>Paper account vs SPY</b> (simulation)\n• Account: {s['equity']:.2f} USD ({s['ret']:+.2f}%)\n"
            f"• SPY held: {s['bench']:.2f} USD ({s['bench_ret']:+.2f}%)\n• Difference: {s['edge']:+.2f} points\n"
            f"• Closed trades: {s['trades']} ({s['wins']} won), open {s['open']}\n• Fees paid: {s['fees']:.2f} USD\n"
            f"• eToro ask vs Yahoo close at entry: {gap}\n• {esc(s['verdict'])}")


def fmt_open(p, fee):
    return (f"🧪 <b>PAPER BUY {esc(p['symbol'])}</b> (copy by hand if you want)\n• About {p['size']:.0f} USD at ask {p['entry']:.2f}\n"
            f"• Target {p['target']:.2f} · Stop {p['stop']:.2f}\n• Time exit {datetime.fromtimestamp(p['deadline'], NY):%a %d %b}\n"
            f"• Fees {2 * fee:.2f} USD round trip\nSimulation only, nothing was ordered.")


def fmt_close(t):
    return (f"🧪 <b>PAPER SELL {esc(t['symbol'])}</b> ({esc(t['reason'])})\n• Bid {t['exit']:.2f} (bought {t['entry']:.2f})\n"
            f"• Net {t['pnl']:+.2f} USD ({t['pct']:+.2f}%) after {t['fees']:.2f} USD fees\nSimulation only.")


def tell(notifier, text):
    try:
        notifier.send_text(text)
    except NotifyError as e:
        log.error("paper message failed: %s", e)


def default_picks(cfg, primary):
    """Oversold longs from the screener (reversion family only), best first. Imported lazily: run.py is heavy."""
    from .run import build_universe
    from .screener import screen, top_picks, watchlist_pick
    fetch = primary.snapshot
    picks = top_picks(screen(build_universe(cfg, primary), fetch, cfg.thresholds), cfg.thresholds.get("max_picks"))
    wl = getattr(cfg, "watchlist", {}) or {}
    if wl.get("enabled"):
        for t in wl.get("tickers", []):
            try:
                p = watchlist_pick(t, fetch(t), wl)
            except Exception as e:  # one broken ticker never stops the scan
                log.warning("paper watchlist %s skipped: %s", t, e)
                continue
            if p:
                picks.append(p)
    return [p for p in picks if p["signal"] == "pre-bull" and p.get("family") == "reversion"]


def run(cfg, etoro, primary, notifier, state, add, now=None, picks_fn=default_picks):
    """One cron tick: exits first, then (at most every scan_every_min) entries. Does nothing outside the session."""
    now = time.time() if now is None else now
    pc, fee = cfg.paper, cfg.account.get("fee_per_side_usd", 1.0)
    if not in_session(now):
        return
    day = str(datetime.fromtimestamp(now, NY).date())
    if state["day"] != day:
        state["day"], state["opened_today"] = day, []
    bench_sym = pc.get("benchmark", "SPY")
    try:
        q = etoro.quotes([bench_sym, *{p["symbol"] for p in state["positions"]}])
    except EToroError as e:
        log.error("paper: no quotes, skipping this tick: %s", e)
        return
    if state["bench"] is None:
        bench_open(state, q[bench_sym], now, fee, add)
    for pos in list(state["positions"]):
        why = exit_reason(pos, q[pos["symbol"]]["bid"], now)
        if why:
            tell(notifier, fmt_close(close_position(state, pos, q[pos["symbol"]]["bid"], why, now, fee, add)))
    free = pc.get("max_open", 2) - len(state["positions"])
    if free > 0 and state["cash"] >= MIN_POSITION + fee and now - state["last_scan"] >= pc.get("scan_every_min", 120) * 60:
        state["last_scan"] = now
        held = {p["symbol"] for p in state["positions"]} | set(state["opened_today"])
        for pick in sorted(picks_fn(cfg, primary), key=lambda p: p["score"], reverse=True):
            sym = pick["ticker"]
            if free <= 0 or sym in held:
                continue
            if not etoro.tradable(sym):
                log.info("paper: %s not tradable on eToro, skipped", sym)
                continue
            try:
                pq = etoro.quotes([sym])[sym]
            except EToroError as e:
                log.warning("paper: %s skipped: %s", sym, e)
                continue
            t = {**cfg.trade, **pick.get("trade", {})}
            pos = open_position(state, sym, pq, pick["snapshot"]["technicals"]["close"], now, pc.get("size_usd", 500.0), fee,
                                t["take_profit_pct"], t["stop_loss_pct"], t["decision_horizon_days"], add)
            if pos:
                free -= 1
                state["opened_today"].append(sym)
                tell(notifier, fmt_open(pos, fee))
    d = datetime.fromtimestamp(now, NY)
    week = f"{d.isocalendar()[0]}-{d.isocalendar()[1]}"
    if d.weekday() == 4 and d.hour >= 15 and state["summary_week"] != week:
        bids = {p["symbol"]: q[p["symbol"]]["bid"] for p in state["positions"] if p["symbol"] in q}
        if len(bids) == len(state["positions"]):
            state["summary_week"] = week
            tell(notifier, fmt_summary(summary(state, bids, q[bench_sym]["bid"], fee, now,
                                               (pc.get("verdict_trades", 20), pc.get("verdict_weeks", 12)))))


def main(argv=None, config_path="config.toml"):
    from .config import load
    from .telegram import Console, Telegram
    from .yahoo import Yahoo
    argv = sys.argv[1:] if argv is None else argv
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = load(config_path)
    if not cfg.paper.get("enabled"):
        sys.exit("paper account is off: set [paper] enabled = true in config.toml")
    etoro = from_keys(cfg.keys)
    if etoro is None:
        sys.exit("add ETORO_API_KEY and ETORO_USER_KEY (read-only market data) to .env, see .env.example")
    out = Console() if "--console" in argv or not {"tg_token", "tg_chat"} <= cfg.keys.keys() else Telegram(cfg.keys["tg_token"], cfg.keys["tg_chat"])
    state = load_state(start=cfg.paper.get("start_usd", 1000.0))
    try:
        if "summary" in argv:
            fee = cfg.account.get("fee_per_side_usd", 1.0)
            syms = {p["symbol"] for p in state["positions"]}
            q = etoro.quotes([cfg.paper.get("benchmark", "SPY"), *syms])
            s = summary(state, {k: q[k]["bid"] for k in syms}, q[cfg.paper.get("benchmark", "SPY")]["bid"], fee, time.time(),
                        (cfg.paper.get("verdict_trades", 20), cfg.paper.get("verdict_weeks", 12)))
            print(fmt_summary(s).replace("<b>", "").replace("</b>", ""))
        else:
            run(cfg, etoro, Yahoo(), out, state, appender())
    finally:
        save_state(state)


if __name__ == "__main__":
    main()
