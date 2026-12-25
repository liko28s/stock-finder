"""Read-only eToro market-data client for the paper account. Simulation only: this class has no way to send an
order. It exposes GET and nothing else, and refuses any path outside market data / instrument lookup (V21).
Keys are added by the owner to .env (ETORO_API_KEY, ETORO_USER_KEY); this module never reads or writes .env.

Docs (builders.etoro.com, api-portal.etoro.com) name the endpoints but not every response field, so the parsers accept
the shapes seen in the docs and in a working sibling client, and fail loudly instead of guessing a price. Run
`python -m stockfinder.etoro probe` once with real keys to see the raw answers and confirm the field names."""
import json
import logging
import sys
import time
import uuid
from collections import deque

import requests

log = logging.getLogger(__name__)
BASE = "https://public-api.etoro.com"
ALLOWED = ("/api/v1/market-data/", "/api/v1/instruments/")  # the whole surface this module may touch
STOCK_CLASSES = ("stock", "etf")  # assetClass substrings kept; CFD-only, crypto, FX, etc. are not simulated


class EToroError(Exception):
    """Request failed or the answer is unusable."""


class ReadOnlyViolation(EToroError):
    """Something tried to leave the read-only market-data surface."""


class EToro:
    def __init__(self, api_key, user_key, http=requests, sleep=time.sleep, clock=time.monotonic, per_minute=55):
        self.keys, self.http, self.sleep, self.clock = (api_key, user_key), http, sleep, clock
        self.per_minute, self.calls, self._ids = per_minute, deque(), {}

    def _wait(self):  # documented limit: 60 GET/min per key, 1-minute rolling window
        now = self.clock()
        while self.calls and now - self.calls[0] >= 60:
            self.calls.popleft()
        if len(self.calls) >= self.per_minute:
            self.sleep(60 - (now - self.calls[0]))
        self.calls.append(self.clock())

    def get(self, path):
        """GET on an allowed market-data path. The query string goes inside `path` (eToro rejects %2C in id lists)."""
        if not path.startswith(ALLOWED) or ".." in path:
            raise ReadOnlyViolation(f"blocked, not a market-data path: {path.split('?')[0]}")
        headers = {"x-api-key": self.keys[0], "x-user-key": self.keys[1], "x-request-id": str(uuid.uuid4())}
        for attempt in range(3):
            self._wait()
            try:
                r = self.http.get(BASE + path, headers=headers, timeout=15)
            except requests.RequestException as e:
                raise EToroError(f"eToro request failed: {type(e).__name__}") from e
            if r.status_code == 429 and attempt < 2:
                self.sleep(min(float(r.headers.get("Retry-After", 5)), 60))
                continue
            if r.status_code != 200:
                raise EToroError(f"eToro HTTP {r.status_code} on {path.split('?')[0]}")
            try:
                return r.json()
            except ValueError as e:
                raise EToroError("eToro answered with non-JSON") from e
        raise EToroError("eToro rate limit (429) persisted")

    def instrument(self, symbol):
        """(instrumentId, assetClass) for a symbol; EToroError when eToro does not know it."""
        symbol = symbol.upper()
        if symbol not in self._ids:
            d = self.get(f"/api/v1/instruments/{symbol}")
            d = d.get("instrument", d) if isinstance(d, dict) else {}
            iid = d.get("instrumentId", d.get("instrumentID"))
            if iid is None:
                raise EToroError(f"eToro: no instrument id for {symbol}")
            self._ids[symbol] = (int(iid), str(d.get("assetClass") or ""))
        return self._ids[symbol]

    def tradable(self, symbol):
        """True for a stock/ETF eToro lists. Unknown symbol or a non-stock class = False. ponytail: no explicit
        'tradable' flag in the docs; assetClass is the only signal, confirm its labels with `probe`."""
        try:
            cls = self.instrument(symbol)[1].lower()
        except EToroError:
            return False
        return not cls or any(s in cls for s in STOCK_CLASSES)

    def quotes(self, symbols):
        """{symbol: {"bid", "ask", "ts"}} from one rates call. A symbol without a real bid AND ask is an error:
        a fill is never invented from a last price."""
        ids = {self.instrument(s)[0]: s.upper() for s in symbols}
        if not ids:
            return {}
        data = self.get("/api/v1/market-data/instruments/rates?instrumentIds=" + ",".join(map(str, ids)))
        rows = data if isinstance(data, list) else data.get("rates", [])
        out = {}
        for row in rows:
            sym = ids.get(row.get("instrumentID", row.get("instrumentId")))
            bid, ask = row.get("bid", row.get("Bid")), row.get("ask", row.get("Ask"))
            if sym and isinstance(bid, (int, float)) and isinstance(ask, (int, float)) and 0 < bid <= ask:
                out[sym] = {"bid": float(bid), "ask": float(ask), "ts": row.get("date") or row.get("timestamp")}
        missing = set(ids.values()) - out.keys()
        if missing:
            raise EToroError(f"eToro: no bid/ask for {', '.join(sorted(missing))}")
        return out


def from_keys(keys, **kw):
    """Client from config.keys, or None when the owner has not added the eToro keys yet."""
    return EToro(keys["etoro_api"], keys["etoro_user"], **kw) if {"etoro_api", "etoro_user"} <= keys.keys() else None


def probe(client, symbol="SPY"):
    """Print the raw answers of the two read calls so the field names can be confirmed (and saved as fixtures)."""
    iid = client.instrument(symbol)
    print("instrument:", json.dumps(client.get(f"/api/v1/instruments/{symbol}"), indent=1)[:1500])
    print("rates:", json.dumps(client.get(f"/api/v1/market-data/instruments/rates?instrumentIds={iid[0]}"), indent=1)[:1500])
    print("parsed:", client.quotes([symbol]), "tradable:", client.tradable(symbol))


if __name__ == "__main__":
    from .config import load
    c = from_keys(load().keys)
    if c is None or "probe" not in sys.argv:
        sys.exit("usage: python -m stockfinder.etoro probe   (needs ETORO_API_KEY and ETORO_USER_KEY in .env)")
    probe(c, *(a for a in sys.argv[2:3]))
