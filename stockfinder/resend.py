"""Re-send today's alerts through the review step (third call), rebuilt from calls.db: same data, same first call,
same decision-model answer, no refetch. Each gets a new, rateable message; the original alert stays as it was.
Usage: python -m stockfinder.resend [--day YYYY-MM-DD] [--db calls.db] [--console] [--prompts b]"""
import logging
import sys
from datetime import date, datetime

from . import feedback, prompts
from .ai import Analyzer
from .calllog import CallLog
from .config import load
from .evaluate import read
from .run import final_verdict, send_final
from .telegram import Console, Telegram
from .yahoo import Yahoo

log = logging.getLogger(__name__)


def decision_of(row):
    q = row["request"]["questions"]["gain"]["instructions"]["question"]
    return {"question": q, "target": row["context"]["target"], "news": row["context"].get("news"), **row["result"]}


def rebuild(rows, pick_ids):
    """[(pick, verdict)] for the sent picks, from their analysis and decision rows."""
    out = []
    for pid in pick_ids:
        a = next((r for r in rows if r["pick_id"] == pid and r["process"] == "analysis" and r["ok"]), None)
        d = next((r for r in rows if r["pick_id"] == pid and r["process"] == "decision" and r["ok"]), None)
        h = next((r for r in rows if r["pick_id"] == pid and r["process"] == "hedge" and r["ok"]), None)
        if not a or not d:
            log.warning("pick %s: analysis or decision missing from the log, skipped", pid)
            continue
        ctx = a["context"]
        pick = {"ticker": a["ticker"], "signal": ctx["screener_signal"], "trigger": ctx.get("trigger"),
                "snapshot": ctx["snapshot"], "news": ctx.get("news"), "study": ctx.get("study"), "pick_id": pid,
                "trade": ctx.get("trade")}
        dec = decision_of(d)
        if h:
            dec["hedge"] = decision_of(h)
        out.append((pick, {**a["result"], "decision": dec}))
    return out


def resend(cfg, analyzer, notifier, fb_state, db="calls.db", day=None, quotes=None):
    """Returns how many alerts were sent. Dedupe is bypassed (fresh state): these were already sent once today."""
    day = day or str(date.today())
    ids = list(dict.fromkeys(a["pick_id"] for a in fb_state["alerts"] if a.get("pick_id") and _day(a["ts"]) == day))
    sent = 0
    for pick, verdict in rebuild(read(db), ids):
        final = final_verdict(verdict, analyzer.review(pick, verdict, verdict["decision"]))
        sent += send_final(cfg, pick, final, notifier, {}, fb_state, quotes)
    return sent


def _day(ts):
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")


def main(argv=sys.argv[1:], config_path="config.toml", feedback_path="feedback.json"):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    arg = lambda name, default: argv[argv.index(name) + 1] if name in argv else default
    cfg = load(config_path)
    prompts.override(cfg.ai, argv)
    db = arg("--db", "calls.db")
    console = "--console" in argv or not {"tg_token", "tg_chat"} <= cfg.keys.keys()
    out = Console() if console else Telegram(cfg.keys["tg_token"], cfg.keys["tg_chat"])
    fb = feedback.load(feedback_path)
    try:
        n = resend(cfg, Analyzer(cfg.ai, cfg.keys, calls=CallLog(db)), out, fb, db, arg("--day", None), Yahoo())
        print(f"re-sent through the review step: {n} rateable alerts (no-action messages are sent but not counted)")
    finally:
        if not console:
            feedback.save(fb, feedback_path)


if __name__ == "__main__":
    main()
