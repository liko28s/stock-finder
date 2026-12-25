import json
import logging
import sys
import time
from datetime import date, datetime
from functools import partial
from pathlib import Path

from .ai import Analyzer, AIAuthError, AIError
from .alphavantage import AlphaVantage
from .calllog import CallLog
from .config import load
from . import chart, feedback, market, prompts, study
from .data import SourceError
from .screener import screen, top_picks, watchlist_pick
from .telegram import Console, NotifyError, Telegram, esc, format_pick
from .validate import ValidationError, validate
from .yahoo import Yahoo

log = logging.getLogger(__name__)


def fetch_with_fallback(ticker, primary, fallback):
    """V4: primary (Yahoo) first, then Alpha Vantage; every failure logged, never silently dropped."""
    try:
        return primary.snapshot(ticker)
    except SourceError as e:
        log.warning("%s: primary source failed (%s), trying fallback", ticker, e)
    if fallback is None:
        raise SourceError(f"{ticker}: primary failed and no fallback configured")
    return fallback.snapshot(ticker)


def build_universe(cfg, primary):
    """Config tickers plus discovered (Yahoo screens), order-preserving dedupe, capped. V1: discovery adds
    candidates only; each still gets a live validated fetch in screen()."""
    u = cfg.universe
    discovered = primary.discover(u["screens"]) if u.get("screens") else []
    seen, out = set(), []
    for t in [*u["tickers"], *discovered]:
        if t not in seen:
            seen.add(t)
            out.append(t)
    if not out:
        raise ValueError("universe is empty: no config tickers and nothing discovered")
    cap = u.get("max_tickers")
    return out[:cap] if cap else out


DIGEST_HOUR = 15  # local; last cron hour. Quiet day => one "still alive" message at/after this hour


def deliver(cfg, pick, verdict, notifier, seen, key, fb_state, quotes):
    """The way a bull/bear message goes out: chart links, send (V3), per-day dedupe, and the
    feedback record that 👍/👎 reactions are matched against. False when sending failed."""
    try:
        if getattr(cfg, "alerts", {}).get("chart_links", True):
            pick["links"] = chart.links(pick, time.time(), quotes)
        message_id = notifier.send_pick(pick, verdict)
    except NotifyError as e:
        log.error("%s: alert failed: %s", pick["ticker"], e)
        return False
    seen[key] = verdict["signal"]
    if fb_state is not None:
        feedback.record(fb_state, message_id, pick["ticker"], verdict["signal"], pick=pick, verdict=verdict)
    return True


def final_verdict(verdict, review):
    """Apply the review (V11): keep / reverse change the signal, none = neutral (no trade). On failure the first
    call stands (V12). The first call is kept under review["initial"] for the message and the log."""
    initial = {k: verdict.get(k) for k in ("signal", "confidence", "reasoning", "model")}
    if not review or "error" in review:
        return {**verdict, "review": {**(review or {"error": "not run"}), "initial": initial}}
    out = {**verdict, "signal": review["signal"], "review": {**review, "initial": initial}}
    if review["action"] != "keep":
        out["scenarios"] = None  # the table was simulated for the first side
    return out


def advisory(analyzer, pick, verdict):
    """Watchlist: the rule's pre-bull is sent whatever the models say; their answers ride along as opinions."""
    t = pick["snapshot"]["technicals"]
    if verdict is None:
        return {"signal": pick["signal"], "confidence": None, "model": None, "cited_metrics": {"rsi": t["rsi"]},
                "reasoning": f"Watchlist rule: RSI {t['rsi']:.1f} is at or below the threshold on a large, steady stock. "
                             "AI analysis unavailable."}
    dec = analyzer.decide(pick, verdict, pick.get("news")) if hasattr(analyzer, "decide") else None
    rv = analyzer.review(pick, verdict, dec) if dec and "error" not in dec and hasattr(analyzer, "review") else None
    initial = {k: verdict.get(k) for k in ("signal", "confidence", "reasoning", "model")}
    out = {**verdict, "signal": pick["signal"], "decision": dec,
           "review": {**(rv or {"error": "not run"}), "initial": initial, "advisory": True}}
    if verdict["signal"] != pick["signal"]:
        out["scenarios"] = None  # simulated for the AI's side, not the rule's
    return out


def send_final(cfg, pick, verdict, notifier, seen, fb_state, quotes):
    """Alert for a final pre-bull/pre-bear; a "no action" review goes out as a plain message without 👍/👎 or a
    feedback record (nothing to rate). Either way this screener signal counts as handled today. True if an alert."""
    tk = pick["ticker"]
    if verdict["signal"] in ("pre-bull", "pre-bear"):
        ok = deliver(cfg, pick, verdict, notifier, seen, tk, fb_state, quotes)
    else:
        ok = False
        try:
            notifier.send_text(format_pick(tk, verdict["signal"], verdict["reasoning"], verdict.get("confidence"),
                                           pick["snapshot"].get("source"), verdict.get("model"), None, None, False,
                                           verdict.get("decision"), pick, verdict.get("review")))
        except NotifyError as e:
            log.error("%s: no-action message failed: %s", tk, e)
            return False
    seen[tk] = pick["signal"]  # dedupe on what the screener flagged, so a reversed call isn't re-reviewed every scan
    return ok


def open_state(state_path="alerts_state.json"):
    state = Path(state_path)
    seen = json.loads(state.read_text()) if state.exists() else {}
    if seen.get("_day") != str(date.today()):  # dedupe is per-day: a still-valid pick re-alerts each morning
        seen.clear()
        seen["_day"] = str(date.today())
    return seen


def watchlist(cfg, fetch, taken):
    """Watchlist picks (own slots, after the screener's top picks); tickers the screener already picked are skipped."""
    wl = getattr(cfg, "watchlist", {}) or {}
    if not wl.get("enabled"):
        return []
    out = []
    for t in wl.get("tickers", []):
        if t in taken:
            continue
        try:
            snap = fetch(t)
        except SourceError as e:
            log.warning("watchlist %s skipped: %s", t, e)
            continue
        if pick := watchlist_pick(t, snap, wl):
            out.append(pick)
    if out:
        log.info("watchlist picks: %s", ", ".join(p["ticker"] for p in out))
    return out


def mc_gate(cfg):
    return cfg.market.get("gate", False)


def market_view(cfg, primary, notifier, seen):
    """SPY regime for gating stock calls. Sends one message when the regime or a shock/reversal changes (once per
    state per day, even if Telegram fails nothing else breaks). None = layer off or data down: no gating."""
    mc = getattr(cfg, "market", None)
    if not mc or not mc.get("enabled"):
        return None
    sym = mc.get("symbol", "SPY")
    try:
        mk = market.regime(primary.closes(sym), mc)
    except SourceError as e:
        log.warning("market layer skipped: %s", e)
        return None
    key = f"{mk['state']}|{len(mk['events'])}"
    if seen.get("_market") != key:
        try:
            notifier.send_text(market.message(sym, mk))
            seen["_market"] = key
        except NotifyError as e:
            log.error("market message failed: %s", e)
    return mk


def run(cfg, primary, fallback, analyzer, notifier, last_signals=None, fb_state=None, debug=False, now=None, enrich=None):
    """last_signals: ticker -> last alerted signal, mutated in place. T12: skip re-notifying the same
    ticker+signal across repeated monitor runs. fb_state: feedback state; each sent alert is recorded so
    👍/👎 reactions can be matched back to it. debug: also push every non-alert outcome + run summary.
    enrich: called on each pick that gets an AI call, to attach news and the bull/bear study (study.enrich)."""
    seen = last_signals if last_signals is not None else {}

    def tell(level, msg, *args):
        log.log(level, msg, *args)
        if debug:
            try:
                notifier.send_text(f"🛠 <b>Debug</b>\n{esc(msg % args)}")
            except NotifyError as e:
                log.error("debug message failed: %s", e)

    tickers = build_universe(cfg, primary)
    fetched = {}

    def fetch(t):  # one live fetch per ticker per run, shared by the screener and the watchlist
        if t not in fetched:
            fetched[t] = fetch_with_fallback(t, primary, fallback)
        return fetched[t]

    mk = market_view(cfg, primary, notifier, seen)
    picks = screen(tickers, fetch, cfg.thresholds)
    if mk and mc_gate(cfg):
        kept = [p for p in picks if market.gate(p["signal"], mk)]
        for p in picks:
            if p not in kept:
                log.info("%s: %s against the %s index trend, no alert", p["ticker"], p["signal"], mk["state"])
        picks = kept
    picks = top_picks(picks, cfg.thresholds.get("max_picks"))
    picks += [p for p in watchlist(cfg, fetch, {p["ticker"] for p in picks}) if not mk or not mc_gate(cfg)
              or market.gate(p["signal"], mk)]
    sent = 0
    for pick in picks:
        tk = pick["ticker"]
        if seen.get(tk) == pick["signal"]:  # already alerted this signal: don't spend an AI call to re-confirm
            tell(logging.INFO, "%s: %s already alerted, skipping", tk, pick["signal"])
            continue
        if enrich:
            enrich(pick)
        try:
            verdict = validate(analyzer.analyze(pick), pick["snapshot"])
        except AIAuthError as e:  # whole backend unusable: say so loudly once, stop burning calls
            log.error("AI backend unusable, aborting AI stage: %s", e)
            try:
                notifier.send_text("⚠️ <b>stock-finder: AI backend unusable</b>\n\nNo alerts this run.\n\n"
                                   f"<b>Reason:</b> {esc(e)}")
            except NotifyError:
                pass
            break
        except (AIError, ValidationError) as e:
            if pick.get("trigger") != "watchlist":
                tell(logging.WARNING, "%s: no alert, AI verdict unusable: %s", tk, e)
                continue
            log.warning("%s: watchlist alert without AI analysis: %s", tk, e)
            verdict = None
        if pick.get("trigger") == "watchlist":  # the rule decides; AI, decision model and review only advise
            sent += send_final(cfg, pick, advisory(analyzer, pick, verdict), notifier, seen, fb_state, primary)
            continue
        if verdict["signal"] != pick["signal"]:
            tell(logging.INFO, "%s: AI verdict %s disagrees with screener %s, no alert", tk, verdict["signal"], pick["signal"])
            continue
        rules = pick.get("study")
        if rules and rules["position"] * (1 if verdict["signal"] == "pre-bull" else -1) < 0:  # flat never contradicts
            tell(logging.INFO, "%s: AI verdict %s contradicts the backtest rule signal, no alert", tk, verdict["signal"])
            continue
        if seen.get(tk) == verdict["signal"]:
            tell(logging.INFO, "%s: %s already alerted, skipping duplicate", tk, verdict["signal"])
            continue
        if hasattr(analyzer, "decide"):  # only for picks that will be sent; never blocks the alert
            first = {**verdict, "rule_signal": rules["rule_signal"]} if rules else verdict
            verdict = {**verdict, "decision": analyzer.decide(pick, first, pick.get("news"))}
            dec = verdict["decision"]
            if dec and "error" not in dec and hasattr(analyzer, "review"):
                verdict = final_verdict(verdict, analyzer.review(pick, verdict, dec))
        sent += send_final(cfg, pick, verdict, notifier, seen, fb_state, primary)
    stats = analyzer.summary() if hasattr(analyzer, "summary") else ""
    line = f"scanned {len(tickers)}, screened {len(picks)}, alerted {sent}"
    tell(logging.INFO, "%s", line)
    if stats:
        tell(logging.INFO, "AI stats:\n%s", stats)
    now = now or datetime.now()
    if now.hour >= DIGEST_HOUR and not debug and seen.get("_digest") != str(now.date()) \
            and not any(not k.startswith("_") for k in seen):  # no alerts today -> daily heartbeat
        try:
            usage = "".join(f"\n• {esc(s)}" for s in stats.splitlines())
            notifier.send_text("🗞 <b>Daily digest</b>\n\nNo alerts today.\n\n🎯 <b>Last scan</b>\n"
                               f"• Scanned: {len(tickers)}\n• Screened: {len(picks)}\n• Alerted: {sent}"
                               + (f"\n\n🧠 <b>AI usage</b>{usage}" if usage else ""))
            seen["_digest"] = str(now.date())
        except NotifyError as e:
            log.error("digest failed: %s", e)
    return sent


def main(config_path="config.toml", state_path="alerts_state.json", feedback_path="feedback.json"):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = load(config_path)
    prompts.override(cfg.ai, sys.argv)
    av = AlphaVantage(cfg.keys["alphavantage"]) if "alphavantage" in cfg.keys else None
    seen = open_state(state_path)
    fb = feedback.load(feedback_path)
    yahoo, analyzer = Yahoo(), Analyzer(cfg.ai, cfg.keys, calls=CallLog())
    console = "--console" in sys.argv or not {"tg_token", "tg_chat"} <= cfg.keys.keys()
    if console:
        log.info("console mode: printing alerts here (set TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID for Telegram)")
    out = Console() if console else Telegram(cfg.keys["tg_token"], cfg.keys["tg_chat"])
    enrich = partial(study.enrich, yahoo=yahoo, enabled=cfg.alerts.get("study", True), trade=cfg.trade)
    try:
        feedback.label(fb, yahoo, cfg.trade)  # price-path outcomes (V19): no Telegram needed
        if not console:  # reactions/post-mortems need Telegram
            feedback.sync(fb, out, cfg.feedback.get("review_after_days", 5), yahoo, analyzer)
        return run(cfg, yahoo, av, analyzer, out, seen, fb, debug="--debug" in sys.argv, enrich=enrich)
    finally:  # persist even if a later ticker raises
        Path(state_path).write_text(json.dumps(seen))
        feedback.save(fb, feedback_path)


if __name__ == "__main__":
    main()
