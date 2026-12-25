"""Every model call (request, raw reply, parsed result, model, prompt set, timing, tokens, cost) goes to a local
SQLite file, so models and prompts can be compared later (see evaluate.py). Never stores keys or headers. Logging
must never break an alert: failures are only warned."""
import json
import logging
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime

log = logging.getLogger(__name__)
COLUMNS = ("ts", "run_id", "pick_id", "process", "ticker", "prompt_set", "prompt_hash", "backend", "model", "ok", "error",
           "valid", "secs", "tokens_in", "tokens_out", "cost", "request", "response", "result", "context")
JSON_COLUMNS = ("request", "response", "result", "context")
SCHEMA = f"CREATE TABLE IF NOT EXISTS calls (id INTEGER PRIMARY KEY, {', '.join(COLUMNS)})"


def new_id():
    return uuid.uuid4().hex[:12]


class CallLog:
    def __init__(self, path="calls.db"):
        self.path, self.run_id = path, new_id()

    def write(self, **row):
        row = {"ts": datetime.now().astimezone().isoformat(timespec="seconds"), "run_id": self.run_id, **row}
        try:
            for k in JSON_COLUMNS:
                if row.get(k) is not None:
                    row[k] = json.dumps(row[k], ensure_ascii=False, default=str)
            with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
                db.execute(SCHEMA)
                db.execute(f"INSERT INTO calls ({', '.join(COLUMNS)}) VALUES ({', '.join('?' * len(COLUMNS))})",
                           [row.get(k) for k in COLUMNS])
        except (sqlite3.Error, TypeError, ValueError) as e:
            log.warning("call log write failed (%s: %s)", type(e).__name__, e)
