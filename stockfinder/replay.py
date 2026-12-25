"""Paired A/B: send the exact data of already logged decision calls through several prompt sets, so only the prompt
differs. Usage: python -m stockfinder.replay [--sets a,b] [--db calls.db]
Re-running skips what is already done. Scoring keeps the original date; compare with `python -m stockfinder.evaluate`.
ponytail: decision calls only (free models); analysis prompts can be replayed the same way if a set ever changes them."""
import json
import logging
import sys

from . import decision, prompts
from .ai import Analyzer
from .calllog import CallLog
from .config import load
from .evaluate import read


def replay(analyzer, rows, sets):
    """One call per (pick, set) that hasn't run with this prompt text and trade yet. Returns how many were made."""
    ok = [r for r in rows if r["process"] == "decision" and r["ok"] and r["pick_id"]]
    done = {(r["pick_id"], r["prompt_hash"], json.dumps(r["context"].get("target"), sort_keys=True)) for r in ok}
    sources = {}
    for r in ok:
        if "first_analysis" not in ((r["request"] or {}).get("state") or {}):
            continue  # full-state rows only (set b and experiments withhold parts)
        sources.setdefault(r["pick_id"], r)  # first successful call holds the original data
    made = 0
    for pick_id, src in sources.items():
        state = src["request"]["state"]
        data = {k: state[k] for k in ("fundamentals", "technicals")}
        goal = analyzer.target(data["technicals"], state["first_analysis"].get("signal"))
        for name in sets:
            analyzer.prompt_set = name
            key = (pick_id, prompts.version(name, *decision.TEMPLATES), json.dumps(goal, sort_keys=True))
            if key in done:
                continue
            analyzer.judge(state["ticker"], data, state["first_analysis"], state["latest_news"], pick_id,
                           {"first_model": src["context"].get("first_model"), "replay_of": src["id"],
                            "asof": src["context"].get("asof") or src["ts"]})
            done.add(key)
            made += 1
    return made


def main(argv=sys.argv[1:], config_path="config.toml"):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    arg = lambda name, default: argv[argv.index(name) + 1] if name in argv else default
    sets, db = arg("--sets", "a,b").split(","), arg("--db", "calls.db")
    for name in sets:
        prompts.path("decision.json", name)  # unknown set fails before any call
    cfg = load(config_path)
    if not cfg.ai.get("decision_models", True) or "openrouter" not in cfg.keys:
        sys.exit("replay needs ai.decision_models and OPENROUTER_API_KEY")
    print(f"replayed {replay(Analyzer(cfg.ai, cfg.keys, calls=CallLog(db)), read(db), sets)} decision calls")


if __name__ == "__main__":
    main()
