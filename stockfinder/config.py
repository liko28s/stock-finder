import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

REQUIRED = {}
# V15: the one trade every layer scores (study rules + backtest, decision question, outcome labels). Old configs kept
# these keys under [ai]; they still count, [trade] wins.
TRADE_DEFAULTS = {"take_profit_pct": 4.0, "stop_loss_pct": 8.0, "stop_loss_atr": 2.0, "decision_horizon_days": 5,
                  "cost_bps": 5.0, "short_bps": 3.0}
OPTIONAL = {"alphavantage": "ALPHAVANTAGE_API_KEY", "tg_token": "TELEGRAM_BOT_TOKEN", "tg_chat": "TELEGRAM_CHAT_ID",
            "etoro_api": "ETORO_API_KEY", "etoro_user": "ETORO_USER_KEY"}


@dataclass
class Config:
    universe: dict
    thresholds: dict
    ai: dict
    keys: dict = field(repr=False)
    feedback: dict = field(default_factory=dict)
    alerts: dict = field(default_factory=dict)  # V6: never in repr/logs
    watchlist: dict = field(default_factory=dict)
    trade: dict = field(default_factory=lambda: dict(TRADE_DEFAULTS))
    account: dict = field(default_factory=dict)
    market: dict = field(default_factory=dict)
    paper: dict = field(default_factory=dict)


def _dotenv(path=".env"):
    p = Path(path)
    if not p.exists():
        return {}
    pairs = (l.split("=", 1) for l in p.read_text().splitlines() if "=" in l and not l.startswith("#"))
    return {k.strip(): v.strip() for k, v in pairs if v.strip()}


def load(path="config.toml", env=None) -> Config:
    if env is None:
        env = {**_dotenv(), **os.environ}
    raw = tomllib.loads(Path(path).read_text())
    ai = raw.get("ai", {})
    required = dict(REQUIRED)
    if ai.get("backend", "openrouter") == "openrouter":
        required["openrouter"] = "OPENROUTER_API_KEY"
    keys = {n: env[v] for n, v in required.items() if v in env}
    for n, v in required.items():
        if n not in keys:
            raise KeyError(v)
    keys.update({n: env[v] for n, v in OPTIONAL.items() if v in env})
    trade = {**TRADE_DEFAULTS, **{k: ai[k] for k in TRADE_DEFAULTS if k in ai}, **raw.get("trade", {})}
    ai["trade"] = trade  # the analyzer's decision question reads the same dict
    ai["account"] = raw.get("account", {})  # position size + fees in each alert's break-even
    return Config(raw.get("universe", {}), raw.get("thresholds", {}), ai, keys, raw.get("feedback", {}), raw.get("alerts", {}),
                  raw.get("watchlist", {}), trade, ai["account"], raw.get("market", {}), raw.get("paper", {}))
