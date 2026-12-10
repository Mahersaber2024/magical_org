"""strategy.py: «استراتژی اول نقدینگی» (liquidity-gap sweep).

The range is NOT yesterday's candle. It is the EMPTY SPACE between two liquidity clusters of the
CoinGlass heatmap around price: the top of the lower cluster = 0%, the bottom of the upper cluster
= 100%. Levels inside it: 20 / 33 / 50 / 66 / 80 %.

Trades may only be opened inside the window (default 15:30-18:30 Iran time). The side comes
from where price is (above / below 50%) and the trade FOLLOWS the move, it does not fade it:

  above 50% -> LONG : price touches the 80% level -> pending BUY LIMIT at 66% · SL at 33%
                      · TP = end of the UPPER liquidity cluster (the ceiling)
  below 50% -> SHORT: price touches the 20% level -> pending SELL LIMIT at 33% · SL at 66%
                      · TP = end of the LOWER liquidity cluster

The touch is the trigger: the limit order is placed as soon as the level is touched and then waits
for price to pull back to 66% / 33%. If price has already pulled back through the entry when we see
the touch, the entry is missed (state `missed`) and nothing is posted.

TP is not a reward ratio: it is the end of the opposite liquidity cluster, unless that lies beyond
yesterday's High (long) / Low (short): then TP = yesterday's High / Low. "End of the cluster" = its far
side (ST1_TP=far, default); ST1_TP=edge puts it on the near side instead.
The empty space must lie INSIDE yesterday's High / Low. Once price has touched yesterday's High or Low
(today), the day is finished and there is no trade.
Without the heatmap there is no range, so there is no signal.

What counts as liquidity: rows that TOUCH each other. A group of >= MIN_ROWS touching rows (default 5,
setting `st1_min_rows`) is a CLUSTER; anything smaller is a SINGLE. Around the price we take the nearest
group below (-> 0%) and the nearest group above (-> 100%), so there is never liquidity inside the range:
  1. cluster + cluster  -> tradable
  2. cluster + single   -> tradable (the single's edge is the 0% / 100%)
  3. single  + single   -> NOT tradable (state `not_tradable`; still drawn in the test, with a warning)

One trade per pair per day.
"""
import asyncio
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import aiohttp

log = logging.getLogger(__name__)

TZ = ZoneInfo("Asia/Tehran")
FIB = (0, 0.20, 0.33, 0.50, 0.66, 0.80, 1)
# trigger = level price must TOUCH, entry = pending limit order, stop = stop-loss level
TRIGGER_LONG, ENTRY_LONG, STOP_LONG = 0.80, 0.66, 0.33      # price above 50%
TRIGGER_SHORT, ENTRY_SHORT, STOP_SHORT = 0.20, 0.33, 0.66   # price below 50%
_BYBIT = {"5m": "5", "1d": "D"}


def _num(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "").strip() or default)
    except ValueError:
        return default


GAP_STEPS = _num("ST1_GAP_STEPS", 0)      # empty heatmap rows tolerated INSIDE a group: 0 = rows must TOUCH (any empty row splits the group)
MIN_ROWS = int(_num("ST1_MIN_ROWS", 5))   # default minimum touching rows for a cluster (setting st1_min_rows)
MIN_FRAC = _num("ST1_MIN_FRAC", 0)        # 0 = every row that exists counts as liquidity, whatever its volume (only touching matters)
LIQ_TIMEOUT = _num("ST1_LIQ_TIMEOUT", 90)  # seconds to wait for the CoinGlass page
LIQ_TTL = _num("ST1_LIQ_TTL", 600)        # the job reuses a heatmap this many seconds (the test button does not)
TP_MODE = "edge" if os.getenv("ST1_TP", "").strip().lower() == "edge" else "far"


def window(now: datetime, start_hm: str, end_hm: str):
    """(start, end) of today's trade window as aware datetimes in Iran time."""
    d = now.astimezone(TZ)
    sh, sm = (int(x) for x in start_hm.split(":"))
    eh, em = (int(x) for x in end_hm.split(":"))
    return (d.replace(hour=sh, minute=sm, second=0, microsecond=0),
            d.replace(hour=eh, minute=em, second=0, microsecond=0))


async def _klines(session: aiohttp.ClientSession, pair: str, interval: str, limit: int):
    """[(open_time_utc, o, h, l, c), ...] oldest -> newest. Binance spot -> futures -> Bybit."""
    for base in ("https://api.binance.com/api/v3/klines", "https://fapi.binance.com/fapi/v1/klines"):
        try:
            async with session.get(base, params={"symbol": pair, "interval": interval,
                                                 "limit": limit}) as r:
                if r.status == 200:
                    j = await r.json()
                    if j:
                        return [(datetime.fromtimestamp(k[0] / 1000, timezone.utc), float(k[1]),
                                 float(k[2]), float(k[3]), float(k[4])) for k in j]
        except Exception:
            pass
    for cat in ("linear", "spot"):
        try:
            async with session.get("https://api.bybit.com/v5/market/kline",
                                   params={"category": cat, "symbol": pair,
                                           "interval": _BYBIT[interval], "limit": limit}) as r:
                if r.status == 200:
                    rows = (await r.json())["result"]["list"]
                    if rows:
                        return [(datetime.fromtimestamp(int(k[0]) / 1000, timezone.utc), float(k[1]),
                                 float(k[2]), float(k[3]), float(k[4])) for k in reversed(rows)]
        except Exception:
            pass
    log.warning("strategy: no klines for %s %s", pair, interval)
    return None


_DAY_CACHE = {}  # pair -> (timestamp, result)
DAY_TTL = 45.0   # seconds: the daily candle only needs a refresh now and then, not on every 15 s check


async def prev_day(session, pair: str):
    """High / Low of the last CLOSED daily candle (UTC day, as on TradingView). Cached for DAY_TTL s."""
    hit = _DAY_CACHE.get(pair)
    if hit and time.time() - hit[0] < DAY_TTL:
        return hit[1]
    res = await _prev_day(session, pair)
    if res:
        _DAY_CACHE[pair] = (time.time(), res)
        return res
    return hit[1] if hit else None


async def _prev_day(session, pair: str):
    rows = await _klines(session, pair, "1d", 4)
    if not rows:
        return None
    today = datetime.now(timezone.utc).date()
    done = [r for r in rows if r[0].date() < today]
    if not done:
        return None
    r = done[-1]
    cur = [x for x in rows if x[0].date() >= today]     # today's forming candle: how far price went already
    return {"date": r[0].date().isoformat(), "high": r[2], "low": r[3],
            "today_high": cur[-1][2] if cur else None, "today_low": cur[-1][3] if cur else None,
            "open": cur[-1][1] if cur else None}


async def since(session, pair: str, start_utc: datetime):
    """5m candles from the one that contains `start_utc` until now."""
    rows = await _klines(session, pair, "5m", 80)
    if not rows:
        return None
    return [r for r in rows if r[0] + timedelta(minutes=5) > start_utc]


def _r(x: float) -> float:
    """7 significant digits: clean exchange-like prices (103333.3, 0.1234567)."""
    return float(f"{x:.7g}")


def liq_coin(pair: str):
    """BTCUSDT -> BTC when the heatmap source supports the coin, else None."""
    base = pair.upper()
    for q in ("USDT", "USDC", "FDUSD", "USD"):
        if base.endswith(q) and len(base) > len(q):
            base = base[:-len(q)]
            break
    try:
        import liquidation
    except Exception:
        return None
    return base if base in liquidation.COINS else None


STALE_MAX = _num("ST1_LIQ_STALE", 1800)   # seconds a heatmap stays usable when the refresh keeps failing
_LIQ_CACHE = {}  # pair -> {"ts": last attempt, "data": heatmap | None, "data_ts": when `data` was read, "err": text}


def liq_status(pair: str) -> dict:
    """{"has": bool, "age": seconds since the heatmap was read (None = never), "err": last error text}."""
    h = _LIQ_CACHE.get(pair)
    if not h:
        return {"has": False, "age": None, "err": ""}
    return {"has": bool(h["data"]), "age": (time.time() - h["data_ts"]) if h["data"] else None, "err": h["err"]}


def liq_due(pair: str, every: float) -> bool:
    """True when the heatmap of `pair` should be read again (never read, or older than `every` seconds;
    a failed attempt is retried after min(every, 120) s)."""
    h = _LIQ_CACHE.get(pair)
    if not h:
        return True
    return time.time() - h["ts"] >= (every if h["data"] and not h["err"] else min(every, 120))


async def fetch_liq(pair: str, fresh: bool = False, on_step=None, ttl: float = None, cache_only: bool = False):
    """(heatmap | None, error text). Never raises.
    ttl        seconds a heatmap is reused (default LIQ_TTL); the job passes the interval set in the bot.
    fresh      skip the cache and read CoinGlass now (the test button, the refresh job).
    cache_only never touch CoinGlass: answer from what was read before (the 15 s signal check uses this, so a
               slow CoinGlass page can never delay a signal).
    When a refresh fails the last good heatmap stays in use for STALE_MAX seconds."""
    ttl = LIQ_TTL if ttl is None else ttl
    hit = _LIQ_CACHE.get(pair)
    if not fresh and hit:
        if cache_only or time.time() - hit["ts"] < (ttl if hit["data"] and not hit["err"] else min(300, ttl)):
            return hit["data"], hit["err"]
    if cache_only:
        return None, "هیت‌مپ هنوز دریافت نشده"
    coin = liq_coin(pair)
    if not coin:
        err, data = "نقدینگی برای این نماد در CoinGlass پشتیبانی نمی‌شود", None
    else:
        try:
            import liquidation
            d = await asyncio.wait_for(liquidation.get(coin, on_step=on_step), LIQ_TIMEOUT)
            data, err = (d, "") if d.get("full") else (None, "نمودار هیت‌مپ کامل خوانده نشد")
        except Exception as ex:  # LiqError, timeout, playwright missing ...
            log.warning("strategy: heatmap for %s failed: %s: %s", pair, type(ex).__name__, ex)
            data, err = None, str(ex) or type(ex).__name__
    now = time.time()
    if data:
        _LIQ_CACHE[pair] = {"ts": now, "data": data, "data_ts": now, "err": ""}
    elif hit and hit["data"] and now - hit["data_ts"] < STALE_MAX:   # keep the last good one, remember why
        _LIQ_CACHE[pair] = {"ts": now, "data": hit["data"], "data_ts": hit["data_ts"], "err": err}
    else:
        _LIQ_CACHE[pair] = {"ts": now, "data": None, "data_ts": 0.0, "err": err}
    h = _LIQ_CACHE[pair]
    return h["data"], h["err"]


def heat_rows(liq: dict) -> list:
    """[(lo, hi, amount), ...] sorted by price. One row = one heatmap row (any side of the price)."""
    step = liq.get("step") or 0
    if step <= 0:
        return []
    off = step / 2 if liq.get("center", True) else 0
    seen = {}
    for x in list(liq.get("shorts", [])) + list(liq.get("longs", [])):
        lo = x["price"] - off
        seen[round(lo / step)] = (lo, lo + step, float(x["amount"]))
    return [seen[k] for k in sorted(seen)]


def clusters(rows: list, step: float, gap_steps: float = None, min_frac: float = None) -> list:
    """Group heatmap rows into groups of TOUCHING rows. Rows weaker than `min_frac` of the strongest row
    are noise. Two groups are split by an empty stretch wider than `gap_steps` rows (default 0).
    -> [{"lo", "hi", "amount", "peak", "n"}] sorted by price (`n` = number of rows in the group)."""
    gap_steps = GAP_STEPS if gap_steps is None else gap_steps
    min_frac = MIN_FRAC if min_frac is None else min_frac
    if not rows:
        return []
    mx = max(r[2] for r in rows)
    keep = [r for r in rows if r[2] >= mx * min_frac]
    out, cur, last = [], None, None
    for lo, hi, a in keep:
        idx = round(lo / step)       # row index on the grid: label rounding (0.7912 vs 0.79124) must not split a group
        if cur and idx - last <= 1 + gap_steps:
            cur["hi"] = max(cur["hi"], hi)
            cur["amount"] += a
            cur["peak"] = max(cur["peak"], a)
            cur["n"] += 1
        else:
            cur = {"lo": lo, "hi": hi, "amount": a, "peak": a, "n": 1}
            out.append(cur)
        last = idx
    return out


def _compact(rows: list, limit: int = 140) -> list:
    """The rows kept on the trade (for the chart): merged into at most `limit` bars."""
    if len(rows) <= limit:
        return [[round(lo, 8), round(hi, 8), round(a, 2)] for lo, hi, a in rows]
    k = -(-len(rows) // limit)
    out = []
    for i in range(0, len(rows), k):
        g = rows[i:i + k]
        out.append([round(g[0][0], 8), round(g[-1][1], 8), round(max(x[2] for x in g), 2)])
    return out


def find_gap(cl: list, ref: float, lim_lo: float = None, lim_hi: float = None):
    """Index i of the nearest group BELOW `ref` such that cl[i + 1] is the nearest group ABOVE it.
    The empty space between them is the range, so no liquidity lies inside it. None when `ref` sits
    inside a group, when one side has no liquidity at all, or when the space is not fully inside
    [lim_lo, lim_hi] (yesterday's Low / High)."""
    below = [i for i, c in enumerate(cl) if c["hi"] <= ref]
    above = [i for i, c in enumerate(cl) if c["lo"] >= ref]
    if not below or not above:
        return None
    i = below[-1]
    if above[0] != i + 1:          # price is inside a group
        return None
    lo, hi = cl[i]["hi"], cl[i + 1]["lo"]
    if hi <= lo:
        return None
    if (lim_lo is not None and lo < lim_lo) or (lim_hi is not None and hi > lim_hi):
        return None
    return i


def evaluate(candles: list, price: float, liq: dict = None, day: dict = None, min_rows: int = None) -> dict:
    """The strategy state from the heatmap (range), the candles since the window opened and the
    live price.
    state: signal | waiting_touch | missed | late | flat | no_liq | no_gap | range_done | not_tradable.
    `min_rows` = touching rows needed for a cluster (default MIN_ROWS)."""
    min_rows = max(1, int(min_rows or MIN_ROWS))
    if not liq:
        return {"state": "no_liq"}
    step = liq.get("step") or 0
    rows = heat_rows(liq)
    cl = clusters(rows, step) if rows and step > 0 else []
    start_price = candles[0][1] if candles else price
    lowest = min([c[3] for c in candles] + [price])
    highest = max([c[2] for c in candles] + [price])
    if day:    # once price has touched yesterday's High or Low (today), the day's move is done: no trade
        up = max(highest, day.get("today_high") or 0)
        dn = min(lowest, day.get("today_low") or float("inf"))
        if up >= day["high"] or dn <= day["low"]:
            return {"state": "range_done", "day": day, "touched": "high" if up >= day["high"] else "low"}
    i = find_gap(cl, price, day["low"] if day else None, day["high"] if day else None)   # CURRENT price: 0% below it, 100% above it
    if i is None:
        return {"state": "no_gap"}
    lower, upper = cl[i], cl[i + 1]
    kinds = ("cluster" if lower["n"] >= min_rows else "single",
             "cluster" if upper["n"] >= min_rows else "single")
    g_lo, g_hi = lower["hi"], upper["lo"]
    rng = g_hi - g_lo
    lv = {f: _r(g_lo + rng * f) for f in FIB}
    out = {"levels": lv, "start_price": start_price, "price": price, "low": g_lo, "high": g_hi,
           "min_rows": min_rows, "below": {"kind": kinds[0], "n": lower["n"]},
           "above": {"kind": kinds[1], "n": upper["n"]},
           "near": {"below": [c["n"] for c in reversed(cl[max(0, i - 2):i + 1])],
                    "above": [c["n"] for c in cl[i + 1:i + 4]], "rows": len(rows), "gap": GAP_STEPS},
           "scenario": "both" if kinds == ("cluster", "cluster") else
                       "none" if kinds == ("single", "single") else "one"}
    if price > lv[0.5]:
        side, trigger, entry, sl = "LONG", lv[TRIGGER_LONG], lv[ENTRY_LONG], lv[STOP_LONG]
        tp = _r(upper["hi"]) if TP_MODE == "far" else lv[1]
        tp_src = "liq" if TP_MODE == "far" else "edge"
        if day and entry < day["high"] < tp:      # cluster ends above yesterday's High: TP = High
            tp, tp_src = _r(day["high"]), "day"
        touched, pulled, late, tp_i = highest >= trigger, price <= entry, price >= tp, i + 1
    elif price < lv[0.5]:
        side, trigger, entry, sl = "SHORT", lv[TRIGGER_SHORT], lv[ENTRY_SHORT], lv[STOP_SHORT]
        tp = _r(lower["lo"]) if TP_MODE == "far" else lv[0]
        tp_src = "liq" if TP_MODE == "far" else "edge"
        if day and tp < day["low"] < entry:       # cluster ends below yesterday's Low: TP = Low
            tp, tp_src = _r(day["low"]), "day"
        touched, pulled, late, tp_i = lowest <= trigger, price >= entry, price <= tp, i
    else:
        out["state"] = "flat"
        return out
    tp_i = tp_i if tp_src != "day" else None
    info = {"src": tp_src, "step": step, "tp_cluster": tp_i, "rows": _compact(rows),
            "clusters": [[round(c["lo"], 8), round(c["hi"], 8), round(c["amount"], 2), 1 if k == tp_i else 0, c["n"]]
                         for k, c in enumerate(cl)]}
    out.update(side=side, trigger=trigger, entry=entry, sl=sl, tp=tp, touched=touched,
               tp_src=tp_src, liq=info, day=day,
               rr=round(abs(tp - entry) / abs(entry - sl), 2))
    out["state"] = ("late" if late else "waiting_touch" if not touched
                    else "missed" if pulled else "signal")
    if out["scenario"] == "none":      # single liquidity on both sides: shown in the test, never traded
        out["state"] = "not_tradable"
    return out


async def check(session, pair: str, now: datetime, start_hm: str, end_hm: str, price: float,
                fresh: bool = False, min_rows: int = None, on_step=None, ttl: float = None,
                cache_only: bool = False) -> dict:
    """Everything the job (and the admin test button) needs for one pair.
    fresh=True (test button): a new heatmap instead of the cached one.
    cache_only=True (signal job): use the heatmap the refresh job already read, never wait for CoinGlass."""
    start, end = window(now, start_hm, end_hm)
    out = {"pair": pair, "start": start, "end": end, "inside": start <= now < end,
           "price": price, "ev": None, "liq_err": "", "candles": []}
    t0 = time.perf_counter()
    liq, err = await fetch_liq(pair, fresh, on_step, ttl, cache_only)
    t1 = time.perf_counter()
    out["liq_err"] = err
    day = await prev_day(session, pair)
    t2 = time.perf_counter()
    out["day"] = day
    candles = []
    if now >= start:
        candles = await since(session, pair, start.astimezone(timezone.utc)) or []
    t3 = time.perf_counter()
    out["candles"] = candles
    out["ev"] = evaluate(candles, price, liq, day, min_rows)
    out["timing"] = {"liq": t1 - t0, "day": t2 - t1, "candles": t3 - t2, "total": t3 - t0}
    return out
