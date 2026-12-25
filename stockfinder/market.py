"""Market layer: SPY trend regime + reversal/shock detection. Single stocks trade with the index, not against it."""
from .data import SourceError, sma

# regime -> (suggested index exposure, text)
ADVICE = {"uptrend": (100, "trend up: stay long the index, buy dips"),
          "pullback": (75, "above 200d, below 50d: hold core, no adds until 50d is regained"),
          "rebound": (50, "below 200d, above 50d: bounce in a weak trend, half size, tight stop"),
          "downtrend": (0, "trend down: exit/avoid longs, cash or shorts only")}


def regime(closes, cfg):
    """Read a daily close series (oldest first). Raises SourceError when too short for the 200d average."""
    if len(closes) < 201:
        raise SourceError(f"market: need 201 closes, got {len(closes)}")
    c = closes[-1]
    s50, s200 = sma(closes, 50), sma(closes, 200)
    state = {(True, True): "uptrend", (False, True): "pullback", (True, False): "rebound",
             (False, False): "downtrend"}[(c > s50, c > s200)]
    ret1d = (c / closes[-2] - 1) * 100
    bounce = (c / min(closes[-10:]) - 1) * 100       # rally off the 10-day low
    dip = (c / max(closes[-60:]) - 1) * 100          # distance below the 60-day high (<= 0)
    events = []
    if abs(ret1d) >= cfg.get("shock_pct", 2.0):
        events.append(f"{ret1d:+.2f}% today")
    if bounce >= cfg.get("bounce_pct", 2.5) and dip <= -cfg.get("dip_pct", 4.0):
        events.append(f"REVERSAL: +{bounce:.2f}% off the 10d low, still {dip:.1f}% under the 60d high")
    drop = (1 - c / max(closes[-10:])) * 100         # slide off the 10-day high
    if drop >= cfg.get("drop_pct", 2.5):
        events.append(f"REVERSAL DOWN: -{drop:.2f}% off the 10d high")
    exposure, why = ADVICE[state]
    return {"state": state, "close": c, "sma50": s50, "sma200": s200, "ret1d": ret1d, "bounce": bounce, "dip": dip,
            "events": events, "exposure": exposure, "why": why}



def gate(signal, mk):
    """False when a stock call fights the index trend: longs in a downtrend, shorts in an uptrend."""
    return not (mk and ((signal == "pre-bull" and mk["state"] == "downtrend") or
                        (signal == "pre-bear" and mk["state"] == "uptrend")))


def message(sym, mk):
    ev = "".join(f"\n• ⚡ {e}" for e in mk["events"])
    return (f"🌐 <b>Market {sym}: {mk['state'].upper()}</b>\n• Close {mk['close']:.2f} (50d {mk['sma50']:.2f}, "
            f"200d {mk['sma200']:.2f})\n• Index exposure (risk control, not a profit signal): {mk['exposure']}%\n• {mk['why']}{ev}")
