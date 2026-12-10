import asyncio
import html
import logging
import os
import re
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import aiohttp
from dotenv import load_dotenv

load_dotenv()
TIMEZONE = os.getenv("TIMEZONE", "Asia/Tehran")
logger = logging.getLogger(__name__)


# ====================== Formatting (Jalali date, prices, R values) ======================

_FA = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
_MONTHS = ["فروردین", "اردیبهشت", "خرداد", "تیر", "مرداد", "شهریور",
           "مهر", "آبان", "آذر", "دی", "بهمن", "اسفند"]
_DAYS = ["دوشنبه", "سه‌شنبه", "چهارشنبه", "پنجشنبه", "جمعه", "شنبه", "یکشنبه"]


def to_fa(s) -> str:
    return str(s).translate(_FA)


def g2j(gy: int, gm: int, gd: int):
    g_d_m = [0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334]
    gy2 = gy + 1 if gm > 2 else gy
    days = (355666 + 365 * gy + (gy2 + 3) // 4 - (gy2 + 99) // 100
            + (gy2 + 399) // 400 + gd + g_d_m[gm - 1])
    jy = -1595 + 33 * (days // 12053)
    days %= 12053
    jy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        jy += (days - 1) // 365
        days = (days - 1) % 365
    if days < 186:
        jm = 1 + days // 31
        jd = 1 + days % 31
    else:
        jm = 7 + (days - 186) // 30
        jd = 1 + (days - 186) % 30
    return jy, jm, jd


def fa_date(dt: datetime = None) -> str:
    dt = dt or datetime.now(ZoneInfo(TIMEZONE))
    jy, jm, jd = g2j(dt.year, dt.month, dt.day)
    return f"{_DAYS[dt.weekday()]} {to_fa(jd)} {_MONTHS[jm - 1]} {to_fa(jy)}"


def fa_datetime(dt: datetime = None) -> str:
    """Jalali date + local time, e.g. 'جمعه ۱۰ مهر ۱۴۰۵ · ساعت ۱۵:۵۸'."""
    dt = dt or datetime.now(ZoneInfo(TIMEZONE))
    return f"{fa_date(dt)}  ·  ساعت {to_fa(dt.strftime('%H:%M'))}"


def fmt_price(x: float) -> str:
    s = f"{x:,.4f}" if abs(x) >= 1 else f"{x:.8f}"
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s


def fmt_rr(rr: float) -> str:
    if abs(rr - round(rr)) < 0.005:
        return f"1:{int(round(rr))}"
    return "1:" + f"{rr:.2f}".rstrip("0").rstrip(".")


def fmt_r(r: float) -> str:
    if abs(r) < 0.005:
        return "0R"
    return f"{r:+.2f}".rstrip("0").rstrip(".") + "R"


def fmt_step(s: float) -> str:
    return (f"{s:.2f}".rstrip("0").rstrip(".")) + "R"


# ====================== Signal parser ======================

_NUM = r"([\d][\d.,'’_ ]*)"
_ENTRY = re.compile(r"^(?:int|entry|ent|en)\s*[:=]?\s*" + _NUM + "$", re.I)
# «Int Market» (also Mkt / Now / M): enter right now at the live price instead of a pending order
# The template line «Int -» (dash left as is) means market. Dash replaced by a number = pending.
# An «Int» with nothing after it is NOT market (error), so it can't happen by accident.
_MARKET = re.compile(r"^(?:int|entry|ent|en)\s*[:=]?\s*(?:market|mkt|mrk|now|m|مارکت|[-–—−]+)$", re.I)
_INT_EMPTY = re.compile(r"^(?:int|entry|ent|en)\s*[:=]?$", re.I)
_TP = re.compile(r"^(?:tp|take\s*profit)\s*[:=]?\s*" + _NUM + "$", re.I)
_SL = re.compile(r"^(?:sl|stop(?:\s*loss)?)\s*[:=]?\s*" + _NUM + "$", re.I)
# optional: «Cancel» alone (empty) = not set
_CANCEL = re.compile(r"^(?:cancel|cnl|cn)\s*[:=]?\s*" + _NUM + "?$", re.I)
# optional: «RiskFree» alone (empty) = not set. Price that moves the stop to Entry.
_RISKFREE = re.compile(r"^(?:risk\s*-?\s*free|rf|ریسک\s*فری)\s*[:=]?\s*" + _NUM + "?$", re.I)

# Persian / Arabic-Indic digits and separators -> ASCII
_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩٫٬", "01234567890123456789.,")
_JUNK = str.maketrans("", "", "`*$_~|\u200c\u200f\u200e\u00a0")

QUOTES = ("USDT", "USDC", "BUSD", "FDUSD")


def _num(s: str) -> float:
    """Parse prices written as 83865.2 / 83,865.20 / 83.865,20 / 83 865.20 / 0,5."""
    s = re.sub(r"[\s'’_]", "", s).strip(".,")
    has_c, has_d = "," in s, "." in s
    if has_c and has_d:
        # the separator that appears last is the decimal point
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif has_c:
        # 83,865 / 1,234,567 -> thousands ; 0,5 / 83,5 -> decimal comma
        if re.fullmatch(r"\d{1,3}(,\d{3})+", s):
            s = s.replace(",", "")
        else:
            s = s.replace(",", ".")
    elif has_d and s.count(".") > 1:
        s = s.replace(".", "")  # 1.234.567
    return float(s)


def normalize_pair(raw: str):
    s = re.sub(r"[^A-Za-z0-9]", "", raw).upper()
    s = s.replace("PERP", "")
    if not s:
        return None, None
    for q in QUOTES:
        if s.endswith(q) and len(s) > len(q):
            return s, s[: -len(q)]
    return s + "USDT", s


# ---------- user-facing error messages (HTML, already escaped) ----------
def _code(v) -> str:
    return f"<code>{html.escape(str(v))}</code>"


def _err_box(title: str, *parts) -> str:
    return f"❌ <b>{html.escape(title)}</b>\n\n" + "\n\n".join(p for p in parts if p)


def _bad(error: str, show_format: bool = False) -> dict:
    return {"error": error, "show_format": show_format}


def _odd_one_out(entry: float, tp: float, sl: float):
    """The value that is ~5x+ off from the other two (which are close to each other): a lost/extra digit."""
    v = {"e": entry, "t": tp, "s": sl}

    def ratio(x, y):
        return max(x, y) / min(x, y) if x > 0 and y > 0 else float("inf")

    for k in v:
        a, b = [x for x in v if x != k]
        if ratio(v[a], v[b]) < 2 and ratio(v[k], v[a]) >= 5 and ratio(v[k], v[b]) >= 5:
            return k
    return None


def _level_rows(entry, tp, sl, flag=None) -> str:
    flag = flag or {}

    def f(label, v, k):
        note = f"  ← {html.escape(flag[k])}" if k in flag else ""
        return f"{'⚠️' if k in flag else '▫️'} <b>{label}</b>  {_code(fmt_price(v))}{note}"

    return "\n".join([f("Entry", entry, "e"), f("TP", tp, "t"), f("SL", sl, "s")])


_ORDER_RULE = "🟢 LONG: <code>SL &lt; Entry &lt; TP</code>\n🔴 SHORT: <code>TP &lt; Entry &lt; SL</code>"


def _order_error(entry: float, tp: float, sl: float) -> dict:
    flag = {}
    if tp == entry:
        flag["t"] = "برابر Entry"
    elif sl == entry:
        flag["s"] = "برابر Entry"
    elif tp > entry and sl > entry:
        flag["t"] = flag["s"] = "بالاتر از Entry"
    else:
        flag["t"] = flag["s"] = "پایین‌تر از Entry"
    if odd := _odd_one_out(entry, tp, sl):
        flag[odd] = "غلط‌تایپی؟"
    return _bad(_err_box("ترتیب قیمت‌ها درست نیست", _level_rows(entry, tp, sl, flag), _ORDER_RULE))


def parse_signal(text: str):
    """A signal dict, or {"error": html, "show_format": bool} when the message can't be accepted."""
    text = text.translate(_DIGITS).translate(_JUNK)
    lines = [l.strip() for l in text.strip().splitlines() if l.strip()]
    symbol = entry = tp = sl = cancel = riskfree = None
    market = int_empty = False
    unknown = []
    for line in lines:
        try:
            if _MARKET.match(line) and (symbol is not None or re.search(r"[^\w\s]|market|mkt|now", line, re.I)):
                market = True  # (a bare first line like «INT» is still read as the symbol)
            elif _INT_EMPTY.match(line) and symbol is not None:
                int_empty = True
            elif m := _RISKFREE.match(line):
                riskfree = _num(m.group(1)) if m.group(1) else None
            elif m := _CANCEL.match(line):
                cancel = _num(m.group(1)) if m.group(1) else None
            elif m := _ENTRY.match(line):
                entry = _num(m.group(1))
            elif m := _TP.match(line):
                tp = _num(m.group(1))
            elif m := _SL.match(line):
                sl = _num(m.group(1))
            elif symbol is None:
                symbol = line
            else:
                unknown.append(line)
        except ValueError:
            return _bad(_err_box("عدد نامعتبر",
                                 f"عدد این خط خراب است: {_code(line)}"), True)
    if int_empty and entry is None and not market:
        return _bad(_err_box("جلوی Int چیزی ننوشتی",
                             "پندینگ: <code>Int 81000</code>\nمارکت: <code>Int -</code>"))
    if not symbol or (entry is None and not market) or tp is None or sl is None:
        def row(ok, label, val):
            return f"{'✅' if ok else '❌'} <b>{label}</b>   {_code(val) if ok else '<i>پیدا نشد</i>'}"
        rows = "\n".join([
            row(bool(symbol), "نماد", symbol),
            row(entry is not None or market, "Int", "مارکت" if market else fmt_price(entry) if entry is not None else ""),
            row(tp is not None, "Tp", fmt_price(tp) if tp is not None else ""),
            row(sl is not None, "Sl", fmt_price(sl) if sl is not None else ""),
        ])
        ign = ("⚠️ این خط‌ها را نشناختم (شاید غلط املایی دارند):\n" + "\n".join("▫️ " + _code(u) for u in unknown)
               if unknown else None)
        return _bad(_err_box("سیگنال ناقص است", rows, ign), True)
    pair, base = normalize_pair(symbol)
    if not pair:
        return _bad(_err_box("نماد نامعتبر است", _code(symbol)), True)
    if market:  # entry = live price (filled in by finalize_market); side comes from TP vs SL
        if tp == sl:
            return _bad(_err_box("TP و SL برابرند", _code(fmt_price(tp))))
        return {"pair": pair, "symbol": base, "side": "LONG" if tp > sl else "SHORT",
                "entry": None, "tp": tp, "sl": sl, "rr": None, "cancel": None,
                "riskfree": riskfree, "market": True}
    if tp > entry > sl:
        side = "LONG"
    elif tp < entry < sl:
        side = "SHORT"
    else:
        return _order_error(entry, tp, sl)
    if cancel is not None and abs(cancel - entry) < 1e-12:
        return _bad(_err_box("Cancel با Entry برابر است",
                             _code(fmt_price(entry))))
    if riskfree is not None and (err := riskfree_check(side, entry, tp, riskfree)):
        return _bad(_err_box("RiskFree درست نیست", html.escape(err)))
    risk = abs(entry - sl)
    rr = round(abs(tp - entry) / risk, 2)
    return {"pair": pair, "symbol": base, "side": side,
            "entry": entry, "tp": tp, "sl": sl, "rr": rr, "cancel": cancel,
            "riskfree": riskfree}


# ====================== Market entry ======================
# A market signal skips Pending: Entry = the live price, the position opens at once.

def finalize_market(d: dict, price: float):
    """Turn draft `d` into a market-entry signal at `price`. Error text, or None (d updated)."""
    side, tp, sl = d["side"], d["tp"], d["sl"]
    if side == "LONG" and not sl < price < tp:
        return f"قیمت فعلی ({fmt_price(price)}) باید بین SL و TP باشد (LONG: SL < قیمت < TP)."
    if side == "SHORT" and not tp < price < sl:
        return f"قیمت فعلی ({fmt_price(price)}) باید بین TP و SL باشد (SHORT: TP < قیمت < SL)."
    rf = d.get("riskfree")
    if rf is not None and (err := riskfree_check(side, price, tp, rf)):
        return err
    d.update(entry=price, price=price, market=True, order="market", cancel=None,
             rr=round(abs(tp - price) / (abs(price - sl) or 1e-12), 2))
    return None


def market_text(t, when: datetime = None):
    """Single post of a market entry (there is no Pending post): details + Opened."""
    long_ = t["side"] == "LONG"
    return (
        f"{'🟢' if long_ else '🔴'} <b>{_head(t)}</b>  ·  Market {'Buy' if long_ else 'Sell'} ⚡\n"
        f"{LINE}\n"
        f"Entry   {fmt_price(t['entry'])}  ·  Market\n"
        f"TP   {fmt_price(t['tp'])}\n"
        f"SL   {fmt_price(t['sl'])}\n"
        + (f"RiskFree   {fmt_price(t['riskfree'])}\n" if t.get("riskfree") is not None else "")
        + f"R/R   {fmt_rr(t['rr'])}\n"
        f"{LINE}\n"
        + (f"Position {t['no']}  ·  Opened✅\n" if t.get("no") else "")
        + f"{fa_datetime(when)}"
    )


def market_open_text(t):
    """Reply under the Pending post when the user taps «Market»: Entry moved to the live price."""
    return (f"Position {t['no']}  ·  Opened✅\n"
            f"Market ⚡  Entry {fmt_price(t['entry'])}  ·  R/R {fmt_rr(t['rr'])}")


# ====================== Cancel level (optional, per signal) ======================
# A pending (not filled yet) is cancelled when price passes the Cancel level.
# Cancel sits on the far side of the market from Entry, e.g. LONG limit:
#   Entry 81,000 < market 82,500 < Cancel 84,000  → price reaches 84,000 first → cancelled.
# Direction = side of Cancel relative to Entry, so it works for limit and stop orders alike.

def cancel_check(entry: float, cancel, price: float):
    """Error text if `cancel` is not usable at market `price`, else None."""
    if cancel is None:
        return None
    if abs(cancel - entry) < 1e-12:
        return "Cancel نباید با Entry برابر باشد."
    if (cancel - price) * (entry - price) >= 0:
        return (f"Cancel باید آن طرف قیمت فعلی ({fmt_price(price)}) باشد، نه بین قیمت و Entry "
                f"(وگرنه قبل از رسیدن به Entry کنسل می‌شود).")
    return None


def cancel_reached(t, price: float) -> bool:
    c = t.get("cancel")
    if c is None:
        return False
    return price >= c if c > t["entry"] else price <= c


# ====================== RiskFree level (optional, per signal) ======================
# When an open position reaches the RiskFree price, the stop moves to Entry (Risk-free🌱).
# It must sit between Entry and TP: LONG Entry < RiskFree < TP | SHORT TP < RiskFree < Entry.

def riskfree_check(side: str, entry: float, tp: float, rf):
    """Error text if `rf` is not between Entry and TP, else None."""
    if rf is None:
        return None
    if side == "LONG" and not entry < rf < tp:
        return "RiskFree باید بین Entry و TP باشد (LONG: Entry < RiskFree < TP)."
    if side == "SHORT" and not tp < rf < entry:
        return "RiskFree باید بین TP و Entry باشد (SHORT: TP < RiskFree < Entry)."
    return None


def riskfree_reached(t, price: float) -> bool:
    rf = t.get("riskfree")
    if rf is None:
        return False
    return price >= rf if t["side"] == "LONG" else price <= rf


# ====================== Live prices (Binance / Bybit public API) ======================

logger = logging.getLogger(__name__)

# Priority order = list order: enabled sources are tried one by one until one answers.
PROVIDERS = [
    {"id": "binance_fut", "name": "Binance Futures",
     "url": "https://fapi.binance.com/fapi/v1/ticker/price",
     "pick": lambda j: j["price"]},
    {"id": "binance_spot", "name": "Binance Spot",
     "url": "https://api.binance.com/api/v3/ticker/price",
     "pick": lambda j: j["price"]},
    {"id": "bybit_linear", "name": "Bybit Linear",
     "url": "https://api.bybit.com/v5/market/tickers?category=linear",
     "pick": lambda j: j["result"]["list"][0]["lastPrice"]},
    {"id": "bybit_spot", "name": "Bybit Spot",
     "url": "https://api.bybit.com/v5/market/tickers?category=spot",
     "pick": lambda j: j["result"]["list"][0]["lastPrice"]},
]

# Default state when the admin has never toggled a source: only the first one is on.
DEFAULT_ON = {"binance_fut"}


def src_on(m: dict, pid: str) -> bool:
    """Is source `pid` on, given the saved map `m` (falls back to the default)."""
    return bool(m.get(pid, pid in DEFAULT_ON))

# Runtime stats per source (in memory, reset on restart or from the admin panel).
STATS = {}
LAST_USED = {"id": None, "pair": None, "ts": 0.0, "ms": None}
_enabled_getter = None  # callable -> dict {provider_id: bool}; set by the bot (stored in settings)


def _blank_stats() -> dict:
    return {"ok": 0, "fail": 0, "price": None, "ms": None, "ts": 0.0,
            "pair": "", "err": "", "last_ok_ts": 0.0}


def reset_stats():
    STATS.clear()
    for p in PROVIDERS:
        STATS[p["id"]] = _blank_stats()
    LAST_USED.update(id=None, pair=None, ts=0.0, ms=None)


reset_stats()


def set_enabled_getter(fn):
    global _enabled_getter
    _enabled_getter = fn


def is_enabled(pid: str) -> bool:
    if _enabled_getter is None:
        return pid in DEFAULT_ON
    try:
        return src_on(_enabled_getter(), pid)
    except Exception:
        return pid in DEFAULT_ON


def provider_name(pid) -> str:
    return next((p["name"] for p in PROVIDERS if p["id"] == pid), "—")


_session = None


async def _sess():
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=6))
    return _session


async def _fetch(p: dict, pair: str):
    """One request to one source -> (price | None, ms, error text). Always records stats."""
    s = await _sess()
    url = p["url"] + ("&" if "?" in p["url"] else "?") + f"symbol={pair}"
    st = STATS.setdefault(p["id"], _blank_stats())
    t0 = time.perf_counter()
    price, err = None, ""
    try:
        async with s.get(url) as r:
            if r.status != 200:
                err = f"HTTP {r.status}"
            else:
                price = float(p["pick"](await r.json()))
    except asyncio.TimeoutError:
        err = "Timeout"
    except aiohttp.ClientError:
        err = "Network error"
    except (KeyError, IndexError):
        err = "Symbol not found"
    except (ValueError, TypeError):
        err = "Bad data"
    ms = int((time.perf_counter() - t0) * 1000)
    now = time.time()
    st.update(ms=ms, ts=now, pair=pair)
    if price is not None:
        st.update(ok=st["ok"] + 1, price=price, err="", last_ok_ts=now)
    else:
        st.update(fail=st["fail"] + 1, err=err)
    return price, ms, err


async def get_price(pair: str):
    for p in PROVIDERS:
        if not is_enabled(p["id"]):
            continue
        price, ms, _err = await _fetch(p, pair)
        if price is not None:
            LAST_USED.update(id=p["id"], pair=pair, ts=time.time(), ms=ms)
            return price
    logger.warning("no price for %s", pair)
    return None


async def probe_all(pair: str) -> list:
    """Query EVERY source (even disabled ones) at once, for the admin panel's live test."""
    res = await asyncio.gather(*(_fetch(p, pair) for p in PROVIDERS))
    return [{"id": p["id"], "name": p["name"], "price": r[0], "ms": r[1], "err": r[2]}
            for p, r in zip(PROVIDERS, res)]


# ====================== Channel post templates ======================

e = html.escape

LINE = "──────────────"


def _head(t):
    return f"{e(t['symbol'])} {t['side']}"


def order_type(side: str, entry: float, price: float) -> str:
    """'limit' if Entry is on the better side of the market, else 'stop'."""
    if side == "LONG":
        return "limit" if entry <= price else "stop"
    return "limit" if entry >= price else "stop"


def _pending_kind(t):
    """(emoji, label): colour by direction while still pending: blue = Buy, orange = Sell."""
    emoji = "🔵" if t["side"] == "LONG" else "🟠"
    kind = t.get("order")
    if kind not in ("limit", "stop"):
        return emoji, "Pending"
    side = "Buy" if t["side"] == "LONG" else "Sell"
    return emoji, f"Pending {side} {kind.capitalize()}"


def pending_text(t, when: datetime = None):
    """`when`: keep the original post time when the post is edited later."""
    emoji, label = _pending_kind(t)
    return (
        f"{emoji} <b>{_head(t)}</b>  ·  {label}\n"
        f"{LINE}\n"
        f"Entry   {fmt_price(t['entry'])}\n"
        f"TP   {fmt_price(t['tp'])}\n"
        f"SL   {fmt_price(t['sl'])}\n"
        + (f"Cancel   {fmt_price(t['cancel'])}\n" if t.get("cancel") is not None else "")
        + (f"RiskFree   {fmt_price(t['riskfree'])}\n" if t.get("riskfree") is not None else "")
        + f"R/R   {fmt_rr(t['rr'])}\n"
        f"{LINE}\n"
        f"{fa_datetime(when)}"
    )


# Replies carry no date: they are short status lines under the original post.

def open_text(t):
    return f"Position {t['no']}  ·  Opened✅"


def cancel_text(t):
    return f"Position {t['no']}  ·  Cancelled🚫"


def cancel_level_text(t):
    """Reply when price passed the Cancel level before the pending was filled."""
    return (f"Position {t['no']}  ·  Cancelled🚫\n"
            f"<i>Price passed Cancel {fmt_price(t['cancel'])}</i>")


def reward_text(t, step):
    return f"Position {t['no']}  ·  {fmt_step(step)} in Profit🔥"


def tp_marks(r) -> str:
    """One ✅ per full R reached (2R -> ✅✅, 3.5R -> ✅✅✅), at least one, max 30."""
    try:
        n = int(float(r) + 1e-9)
    except (TypeError, ValueError):
        n = 1
    return "✅" * max(1, min(30, n))


def tp_text(t):
    return f"Position {t['no']}  ·  Take Profit  ·  <b>{fmt_r(t['result_r'])}</b>{tp_marks(t['result_r'])}"


def sl_text(t):
    if (t.get("result_r") or 0) > 0.005:  # stop was moved into profit and got hit
        return f"Position {t['no']}  ·  Stop in Profit  ·  <b>{fmt_r(t['result_r'])}</b>✅"
    return f"Position {t['no']}  ·  Stop Loss  ·  <b>{fmt_r(t['result_r'])}</b>❌"


def be_text(t):
    return f"Position {t['no']}  ·  Break-even⚖️"


def be_set_text(t):
    return f"Position {t['no']}  ·  Risk-free🌱"


def riskfree_text(t):
    """Reply when price reached the signal's RiskFree level: SL moved to Entry."""
    return (f"Position {t['no']}  ·  Risk-free🌱\n"
            f"<i>Price reached RiskFree {fmt_price(t['riskfree'])} · SL → Entry</i>")


def manual_text(t):
    return f"Position {t['no']}  ·  Closed at <b>{fmt_r(t['result_r'])}</b>✋"


def final_text(t):
    return {"tp": tp_text, "sl": sl_text, "be": be_text, "manual": manual_text}[t["outcome"]](t)


# ---------- edits (✏️ from the trade list) ----------

def risk_of(t) -> float:
    """1R in price units. Fixed when the position opens (risk0), so moving the stop of an
    open position later does not change how R is measured."""
    return float(t.get("risk0") or abs(t["entry"] - t["sl"]) or 1e-12)


def stop_r(t, sl=None) -> float:
    """Where the stop sits, in R (-1R = original stop, 0R = Entry, >0 = profit locked)."""
    d = 1 if t["side"] == "LONG" else -1
    return d * ((t["sl"] if sl is None else sl) - t["entry"]) / risk_of(t)


_FIELD = {"entry": "Entry", "tp": "TP", "sl": "SL", "cancel": "Cancel", "riskfree": "RiskFree"}


def _fp(x) -> str:
    return "—" if x is None else fmt_price(x)


def _stop_note(old_r: float, new_r: float) -> str:
    if abs(new_r) < 0.005:
        return "Stop at Entry · Risk-free🌱"
    if new_r > 0:
        return f"Stop in profit · {fmt_r(new_r)} locked🔒"
    if new_r > old_r:
        return f"Smaller stop🔻 · risk {fmt_r(new_r)}"
    return f"Bigger stop🔺 · risk {fmt_r(new_r)}"


def edit_pending_text(t, changes, old_rr):
    """Reply under a pending post that was corrected. changes = [(field, old, new), ...]"""
    rows = [f"{_FIELD[f]}   {_fp(o)} → <b>{_fp(n)}</b>" for f, o, n in changes]
    if abs(old_rr - t["rr"]) > 0.004:
        rows.append(f"R/R   {fmt_rr(old_rr)} → <b>{fmt_rr(t['rr'])}</b>")
    return (f"Position {t['no']}  ·  Edited✏️\n"
            f"<i>Corrected due to a previous mistake</i>\n"
            f"{LINE}\n" + "\n".join(rows))


def edit_open_text(t, changes, old_rr, old_stop_r):
    """Reply under an open position whose SL / TP was moved."""
    rows = []
    for f, o, n in changes:
        line = f"{_FIELD[f]}   {_fp(o)} → <b>{_fp(n)}</b>"
        if f == "sl":
            line += f"\n<i>{_stop_note(old_stop_r, stop_r(t))}</i>"
        elif f == "tp":
            grew = abs(n - t["entry"]) > abs(o - t["entry"])
            line += (f"\n<i>{'Target extended🔺' if grew else 'Target reduced🔻'}"
                     f" · R/R {fmt_rr(old_rr)} → {fmt_rr(t['rr'])}</i>")
        rows.append(line)
    title = " / ".join(_FIELD[c[0]] for c in changes) + " Updated"
    return f"Position {t['no']}  ·  {title}✏️\n{LINE}\n" + "\n".join(rows)


HEAVY = "━━━━━━━━━━━━━━"


def _bar(pct: float, n: int = 10) -> str:
    k = max(0, min(n, round(pct / 100 * n)))
    return "▰" * k + "▱" * (n - k)


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def summary_text(trades, title: str = "Performance Report", limit: int = 40):
    rows = sorted(trades, key=lambda x: x["id"])
    n = len(rows)
    total = 0.0
    wins = losses = be = 0
    counts = {}
    rs = []
    lines = []
    for t in rows:
        r = t["result_r"] or 0.0
        rs.append(r)
        total += r
        if r > 0.005:
            wins += 1
            mark = "🟢"
        elif r < -0.005:
            losses += 1
            mark = "🔴"
        else:
            be += 1
            mark = "⚪️"
        for st in t["rewards_hit"]:
            counts[st] = counts.get(st, 0) + 1
        if len(lines) < limit:
            hit = " · ".join(fmt_step(st) for st in sorted(t["rewards_hit"]))
            extra = f"   🏆 {hit}" if hit else ""
            no = t.get("no", t["id"])
            lines.append(f"{mark} <code>#{no}</code> {e(t['symbol'])} {t['side']}  ·  <b>{fmt_r(r)}</b>{extra}")
    if n > limit:
        lines.append(f"… +{n - limit} more")

    head = "🔥" if total > 0.005 else ("📉" if total < -0.005 else "⚖️")
    wr = wins / n * 100
    out = [
        f"📊 <b>{e(title.upper())}</b>",
        f"<i>{fa_date()}</i>",
        HEAVY,
        "<blockquote>" + "\n".join(lines) + "</blockquote>",
        HEAVY,
        f"{head} Net Result   <b>{fmt_r(total)}</b>",
        f"🎯 Win Rate   {_bar(wr)}  <b>{round(wr)}%</b>",
        f"✅ {_plural(wins, 'Win', 'Wins')}  ·  ❌ {_plural(losses, 'Loss', 'Losses')}  ·  ➖ {be} BE",
        f"📈 Avg {fmt_r(total / n)}  ·  🥇 Best {fmt_r(max(rs))}  ·  🥀 Worst {fmt_r(min(rs))}",
    ]
    if counts:
        rw = " · ".join(f"{fmt_step(st)}×{c}" for st, c in sorted(counts.items()))
        out.append(f"🎁 Rewards   {rw}")
    out.append(HEAVY)
    return "\n".join(out)
