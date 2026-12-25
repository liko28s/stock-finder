import pytest
import requests

from stockfinder.config import load
from stockfinder.etoro import EToro, EToroError, ReadOnlyViolation, from_keys


class Resp:
    def __init__(self, body, status=200, headers=None):
        self.body, self.status_code, self.headers = body, status, headers or {}

    def json(self):
        if self.body is ValueError:
            raise ValueError("no json")
        return self.body


class Http:
    """Fake requests: routes by URL substring, records every call (method, url, headers)."""
    def __init__(self, routes):
        self.routes, self.log = routes, []

    def get(self, url, headers=None, timeout=None):
        self.log.append(("GET", url, headers))
        for key, val in self.routes.items():
            if key in url:
                r = val.pop(0) if isinstance(val, list) and len(val) > 1 else (val[0] if isinstance(val, list) else val)
                if isinstance(r, Exception):
                    raise r
                return r
        return Resp({}, 404)


def client(routes, **kw):
    return EToro("pub", "usr", http=Http(routes), sleep=lambda s: None, **kw)


ROUTES = {"/instruments/SPY": Resp({"instrumentId": 1001, "assetClass": "ETF"}),
          "/instruments/AAPL": Resp({"instrumentID": 27, "assetClass": "Stocks"}),
          "/instruments/BTC": Resp({"instrumentId": 100000, "assetClass": "Crypto"}),
          "rates": Resp({"rates": [{"instrumentID": 1001, "bid": 719.0, "ask": 719.2, "date": "t1"},
                                   {"instrumentId": 27, "Bid": 250.0, "Ask": 250.1}]})}


def test_only_market_data_paths_are_allowed_and_no_write_methods_exist():
    c = client(ROUTES)
    for bad in ("/api/v1/trading/info/real/pnl", "/api/v2/trading/execution/orders", "/api/v1/market-data/../trading/x", "/"):
        with pytest.raises(ReadOnlyViolation):
            c.get(bad)
    assert c.http.log == []  # nothing left the process
    assert not any(hasattr(c, m) for m in ("post", "put", "patch", "delete", "create_order", "close_position"))


def test_every_request_is_a_get_with_both_keys_and_a_request_id():
    c = client(ROUTES)
    c.quotes(["SPY", "AAPL"])
    assert c.http.log and all(m == "GET" for m, _, _ in c.http.log)
    h = c.http.log[-1][2]
    assert h["x-api-key"] == "pub" and h["x-user-key"] == "usr" and len(h["x-request-id"]) == 36
    assert c.http.log[-1][1].endswith("/api/v1/market-data/instruments/rates?instrumentIds=1001,27")  # comma not encoded


def test_quotes_parse_both_field_spellings_and_map_back_to_symbols():
    q = client(ROUTES).quotes(["spy", "AAPL"])
    assert q["SPY"] == {"bid": 719.0, "ask": 719.2, "ts": "t1"} and q["AAPL"]["ask"] == 250.1


def test_a_quote_without_bid_and_ask_is_an_error_never_a_guess():
    c = client({**ROUTES, "rates": Resp({"rates": [{"instrumentId": 1001, "lastPrice": 719.1}]})})
    with pytest.raises(EToroError, match="no bid/ask for SPY"):
        c.quotes(["SPY"])
    crossed = client({**ROUTES, "rates": Resp([{"instrumentId": 1001, "bid": 720, "ask": 719}])})
    with pytest.raises(EToroError):
        crossed.quotes(["SPY"])


def test_tradable_is_stock_or_etf_only_and_unknown_symbols_are_not():
    c = client(ROUTES)
    assert c.tradable("SPY") and c.tradable("AAPL")
    assert not c.tradable("BTC") and not c.tradable("NOPE")


def test_429_waits_retry_after_then_succeeds_and_gives_up_after_three():
    sleeps = []
    ok = client({**ROUTES, "/instruments/SPY": [Resp({}, 429, {"Retry-After": "7"}), Resp({"instrumentId": 1})]})
    ok.sleep = sleeps.append
    assert ok.instrument("SPY")[0] == 1 and sleeps == [7.0]
    bad = client({"/instruments/SPY": [Resp({}, 429)] * 3})
    with pytest.raises(EToroError, match="429"):
        bad.get("/api/v1/instruments/SPY")


def test_http_errors_network_errors_and_bad_json_raise_etoro_error():
    for r in (Resp({}, 500), Resp(ValueError), requests.ConnectionError("x")):
        with pytest.raises(EToroError):
            client({"/instruments/": r}).get("/api/v1/instruments/SPY")


def test_client_stays_under_the_rate_limit():
    t, sleeps = [0.0], []
    c = EToro("a", "b", http=Http({"/instruments/": Resp({"instrumentId": 1})}), sleep=sleeps.append, clock=lambda: t[0], per_minute=3)
    for _ in range(4):
        c.get("/api/v1/instruments/X")
    assert sleeps == [60.0]  # 4th call waits for the window


def test_from_keys_needs_both_keys():
    assert from_keys({}) is None and from_keys({"etoro_api": "a"}) is None
    assert from_keys({"etoro_api": "a", "etoro_user": "b"}).keys == ("a", "b")


def test_config_reads_the_keys_from_env_only(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text('[universe]\ntickers=["A"]\n[thresholds]\n[ai]\nbackend="ollama"\n')
    k = load(str(p), env={"ETORO_API_KEY": "k1", "ETORO_USER_KEY": "k2"}).keys
    assert (k["etoro_api"], k["etoro_user"]) == ("k1", "k2")
