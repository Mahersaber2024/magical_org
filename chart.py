"""chart.py: TradingView-style entry snapshot (candles + Long/Short position box).

No TradingView account, no browser: candles come from the public Binance API
(Bybit fallback) and the image is drawn with matplotlib, all on the server.
"""
import asyncio
import io
import logging
from datetime import datetime, timezone

import aiohttp
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Circle, Rectangle
from matplotlib.offsetbox import AnchoredOffsetbox, DrawingArea, HPacker, TextArea
import matplotlib.dates as mdates
from matplotlib.colors import LinearSegmentedColormap

log = logging.getLogger(__name__)

TIMEFRAMES = ["1m", "5m", "15m", "1h", "4h"]
_BYBIT_TF = {"1m": "1", "5m": "5", "15m": "15", "1h": "60", "4h": "240"}
_TF_SEC = {"1m": 60, "5m": 300, "15m": 900, "1h": 3600, "4h": 14400}

# TradingView light theme colours
UP, DOWN = "#089981", "#F23645"
TP_FILL, SL_FILL = "#089981", "#F23645"
GRID, TEXT, BG = "#F0F3FA", "#787B86", "#FFFFFF"


# name, icon colour, icon glyph (TradingView-like legend)
COINS = {
    "BTC": ("Bitcoin", "#F7931A", "B"), "ETH": ("Ethereum", "#627EEA", "Ξ"),
    "BNB": ("BNB", "#F3BA2F", "B"), "SOL": ("Solana", "#9945FF", "S"),
    "XRP": ("XRP", "#23292F", "X"), "DOGE": ("Dogecoin", "#C2A633", "D"),
    "ADA": ("Cardano", "#0033AD", "A"), "TON": ("Toncoin", "#0098EA", "T"),
    "TRX": ("TRON", "#EB0029", "T"), "AVAX": ("Avalanche", "#E84142", "A"),
    "LINK": ("Chainlink", "#2A5ADA", "L"), "DOT": ("Polkadot", "#E6007A", "P"),
    "LTC": ("Litecoin", "#345D9D", "Ł"), "BCH": ("Bitcoin Cash", "#8DC351", "B"),
    "ETC": ("Ethereum Classic", "#328332", "Ξ"), "SHIB": ("Shiba Inu", "#E42D04", "S"),
    "PEPE": ("Pepe", "#4C9540", "P"), "SUI": ("Sui", "#4DA2FF", "S"),
    "ARB": ("Arbitrum", "#28A0F0", "A"), "OP": ("Optimism", "#FF0420", "O"),
    "NEAR": ("NEAR Protocol", "#000000", "N"), "ATOM": ("Cosmos", "#2E3148", "A"),
    "XLM": ("Stellar", "#14B6E7", "S"), "APT": ("Aptos", "#06F7F7", "A"),
    "FIL": ("Filecoin", "#0090FF", "F"), "INJ": ("Injective", "#0082FA", "I"),
    "WIF": ("dogwifhat", "#A8805C", "W"), "NOT": ("Notcoin", "#000000", "N"),
    "MATIC": ("Polygon", "#8247E5", "P"), "POL": ("Polygon", "#8247E5", "P"),
    "UNI": ("Uniswap", "#FF007A", "U"), "AAVE": ("Aave", "#B6509E", "A"),
    "XAU": ("Gold", "#D4AF37", "G"), "PAXG": ("PAX Gold", "#E4CE4D", "G"),
}
QUOTES = {"USDT": "TetherUS", "USDC": "USD Coin", "FDUSD": "First Digital USD",
          "USD": "U.S. Dollar", "BTC": "Bitcoin", "ETH": "Ethereum"}
TF_LABEL = {"1m": "1", "5m": "5", "15m": "15", "1h": "1h", "4h": "4h"}


def _split_pair(pair: str):
    for q in sorted(QUOTES, key=len, reverse=True):
        if pair.endswith(q) and len(pair) > len(q):
            return pair[:-len(q)], q
    return pair, ""


def _legend(ax, pair: str, tf: str, source: str, last, th: dict = None):
    """'(icon) Bitcoin / TetherUS · 15 · BINANCE  ●  O… H… L… C…' in the top-left corner."""
    base, quote = _split_pair(pair)
    name, colour, glyph = COINS.get(base, (base, "#787B86", base[:1]))
    da = DrawingArea(18, 18, 0, 0)
    da.add_artist(Circle((9, 9), 9, fc=colour, ec="none"))
    da.add_artist(plt.Text(9, 8.5, glyph, ha="center", va="center", color="white",
                           fontsize=10, fontweight="bold"))
    dot = DrawingArea(16, 16, 0, 0)
    dot.add_artist(Circle((8, 8), 7.5, fc="#089981", alpha=0.18, ec="none"))
    dot.add_artist(Circle((8, 8), 4, fc="#22AB94", ec="none"))
    title = f"{name} / {QUOTES.get(quote, quote)}" if quote else name
    title += f" · {TF_LABEL.get(tf, tf)} · {source}"
    th = th or THEMES["light"]
    _, o, h, l, c = last
    vcol = th["up"] if c >= o else th["down"]
    parts = [da, TextArea(title, textprops=dict(fontsize=12.5, color=th["fg"])), dot]
    for k, v in (("O", o), ("H", h), ("L", l), ("C", c)):
        parts.append(HPacker(children=[
            TextArea(k, textprops=dict(fontsize=11, color=th["fg"])),
            TextArea(_fmt(v), textprops=dict(fontsize=11, color=vcol))], pad=0, sep=1))
    box = AnchoredOffsetbox(loc="upper left", child=HPacker(children=parts, align="center",
                                                            pad=0, sep=7),
                            frameon=False, pad=0.3, borderpad=0.9)
    ax.add_artist(box)


# ---------------------------------------------------------------- data
async def get_klines(session: aiohttp.ClientSession, pair: str, tf: str = "15m", limit: int = 90):
    """(source, [(open_time_utc, o, h, l, c), ...]). Binance spot -> futures -> Bybit."""
    for base in ("https://api.binance.com/api/v3/klines", "https://fapi.binance.com/fapi/v1/klines"):
        try:
            async with session.get(base, params={"symbol": pair, "interval": tf, "limit": limit}) as r:
                if r.status == 200:
                    j = await r.json()
                    if j:
                        return "BINANCE", [(datetime.fromtimestamp(k[0] / 1000, timezone.utc),
                                 float(k[1]), float(k[2]), float(k[3]), float(k[4])) for k in j]
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, IndexError):
            pass
    for cat in ("linear", "spot"):
        try:
            async with session.get("https://api.bybit.com/v5/market/kline",
                                   params={"category": cat, "symbol": pair,
                                           "interval": _BYBIT_TF.get(tf, "15"), "limit": limit}) as r:
                if r.status == 200:
                    rows = (await r.json())["result"]["list"]
                    if rows:
                        return "BYBIT", [(datetime.fromtimestamp(int(k[0]) / 1000, timezone.utc),
                                 float(k[1]), float(k[2]), float(k[3]), float(k[4]))
                                for k in reversed(rows)]
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, KeyError, IndexError):
            pass
    log.warning("no klines for %s", pair)
    return None, None


# ---------------------------------------------------------------- drawing
def _fmt(x: float) -> str:
    if x >= 1000:
        return f"{x:,.1f}"
    if x >= 1:
        return f"{x:,.4f}".rstrip("0").rstrip(".")
    return f"{x:.8f}".rstrip("0").rstrip(".")


def _tag(ax, y, text, color):
    """Coloured price tag on the right axis, like TradingView."""
    ax.annotate(text, xy=(1, y), xycoords=("axes fraction", "data"), xytext=(4, 0),
                textcoords="offset points", va="center", ha="left", fontsize=10, color="white",
                fontweight="bold", annotation_clip=False,
                bbox=dict(boxstyle="square,pad=0.3", fc=color, ec=color))


def _place_tags(ax, fig, tags):
    """Right-axis price tags that never overlap: sorted top to bottom, each one is pushed
    down just enough to clear the one above (the price tag also holds the countdown)."""
    H, CD, GAP = 21, 17, 2  # tag height, countdown height, gap (pixels)
    pt = 72 / fig.dpi
    items = []
    for y, text, color, cd in tags:
        py = ax.transData.transform((0, y))[1]
        items.append([py, py, text, color, cd, y])
    items.sort(key=lambda it: -it[0])
    floor = None  # lowest pixel used so far
    for it in items:
        top = it[1] + H / 2
        if floor is not None and top > floor - GAP:
            it[1] -= top - (floor - GAP)
        floor = it[1] - H / 2 - (CD if it[4] else 0)
    for py0, py, text, color, cd, y in items:
        off = (py - py0) * pt
        kw = dict(xy=(1, y), xycoords=("axes fraction", "data"), textcoords="offset points",
                  va="center", ha="left", color="white", annotation_clip=False)
        ax.annotate(text, xytext=(4, off), fontsize=10, fontweight="bold",
                    bbox=dict(boxstyle="square,pad=0.3", fc=color, ec=color), **kw)
        if cd:
            ax.annotate(cd, xytext=(4, off - CD * pt), fontsize=9.5,
                        bbox=dict(boxstyle="square,pad=0.3", fc=color, ec=color), **kw)


def _label(ax, x, y, text, color, va):
    ax.text(x, y, text, ha="center", va=va, fontsize=9.5, color="white", fontweight="bold",
            zorder=6, bbox=dict(boxstyle="round,pad=0.35", fc=color, ec="white", lw=1))


LIQ_CMAP = LinearSegmentedColormap.from_list(
    "liq", ["#3B1E78", "#2F57D8", "#12B5A4", "#B6E04A", "#FFD84A"])
GOLD = "#FFD84A"


def _amt(v: float) -> str:
    for lim, suf in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if abs(v) >= lim:
            return f"${v / lim:.1f}{suf}"
    return f"${v:.0f}"


def _mid_line(ax, y, xa, xb, text, line_col, text_col, lw, alpha, ls=(0, (3, 3))):
    """A short level line with its label sitting in the middle of the line (the line breaks around the
    text; no box, no background)."""
    xm = (xa + xb) / 2
    g = (xb - xa) * (0.0095 * len(text) + 0.01)     # half-gap: grows with the label length
    ax.hlines(y, xa, xm - g, color=line_col, lw=lw, ls=ls, alpha=alpha, zorder=0.9)
    ax.hlines(y, xm + g, xb, color=line_col, lw=lw, ls=ls, alpha=alpha, zorder=0.9)
    ax.text(xm, y, text, fontsize=7.4, color=text_col, va="center", ha="center", zorder=5,
            fontweight="normal")


def _draw_fib(ax, fib: dict, th: dict, side: str, xl: float, xr: float, x_last: float = None, gap: float = 0.0):
    """The empty space between two liquidity clusters: 0% = top of the lower cluster, 100% = bottom of
    the upper one. TradingView-style: short thin lines in the empty area to the right of the last
    candle, each with its label (percent only, no price) on the LEFT of the line."""
    lo, hi = float(fib["low"]), float(fib["high"])
    f = tuple(fib.get("fr") or (0, 0.20, 0.33, 0.50, 0.66, 0.80, 1))
    if x_last is None:
        x_last = xl + (xr - xl) * 0.62
    R = (xr - gap) - x_last                       # free area right of the candles (left of the liquidity bars)
    xa, xb = x_last + R * 0.50, x_last + R * 0.94
    for x in f:
        y = lo + (hi - lo) * x
        key = x in (0.20, 0.80)
        col = th.get("key", th["down"]) if key else th["fib"]
        ax.hlines(y, xa, xb, color=col, lw=0.9 if key else 0.8, alpha=0.9 if key else 0.8, zorder=0.9)
        ax.text(xa - R * 0.025, y, f"{x * 100:.0f}%", fontsize=9, color=col if key else th["fg"],
                va="center", ha="right", zorder=5)


def _draw_day(ax, day: dict, th: dict, candles: list, xl: float, xr: float, d_open: float = None):
    """TradingView-style daily levels. PDH / PDL (previous UTC day High / Low): thin line from the start
    of the previous day to the price scale, the name in the middle of the line. Open D1 (today's
    open): thin line from the first candle of today to the price scale, italic blue name at its right
    end. No prices on the labels (the scale already shows the area)."""
    n = len(candles)
    utc = lambda c: c[0].astimezone(timezone.utc).date().isoformat()
    last_d = utc(candles[-1])
    pd = day.get("date")
    if not pd:
        days = sorted({utc(c) for c in candles})
        pd = next((d for d in reversed(days) if d < last_d), None)
    i_prev = next((i for i, c in enumerate(candles) if utc(c) == pd), 0) if pd else 0
    i_today = next((i for i, c in enumerate(candles) if utc(c) == last_d), None)
    xs = max(xl, i_prev - 0.5)
    for key, name, col in (("high", "PDH", th["fg"]), ("low", "PDL", th.get("pdl", th["fg"]))):
        v = day.get(key)
        if v is None:
            continue
        y = float(v)
        ax.hlines(y, xs, xr, color=col, lw=0.9, zorder=3.5)
        ax.text((xs + xr) / 2, y, name, fontsize=9, color=th["fg"], va="center", ha="center",
                zorder=5, bbox=dict(boxstyle="square,pad=0.25", fc=th["bg"], ec="none"))
    if d_open is not None and i_today is not None:
        y = float(d_open)
        ax.hlines(y, max(xl, i_today - 0.5), xr, color=th["fg"], lw=0.9, zorder=3.5)
        ax.text(xr - 0.4, y, "Open D1", fontsize=10, fontstyle="italic", color=th["open_lbl"],
                va="center", ha="right", zorder=5,
                bbox=dict(boxstyle="square,pad=0.25", fc=th["bg"], ec="none"))


def _draw_liq(ax, liq: dict, th: dict, xl: float, xr: float, y0: float, y1: float, margin: float,
              side: str = "LONG"):
    """CoinGlass-style liquidity: only the profile of bars on the right edge. No bands across the chart,
    no cluster frames, no $ labels."""
    rows = [r for r in liq.get("rows", []) if r[1] > y0 and r[0] < y1]
    if not rows:
        return
    mx = max(r[2] for r in rows) or 1.0
    maxlen = margin * 0.92
    for lo, hi, a in rows:
        k = (a / mx) ** 0.6
        ax.add_patch(Rectangle((xr - maxlen * k, lo), maxlen * k, hi - lo, fc=LIQ_CMAP(k), alpha=0.95,
                               ec="none", zorder=1.1))


def _draw_window(ax, candles: list, win, th: dict, n: int):
    """Shade the candles that fall inside the trade window (15:30-18:30 Iran by default)."""
    try:
        a = datetime.fromisoformat(win[0])
        b = datetime.fromisoformat(win[1])
    except Exception:
        return
    idx = [i for i, c in enumerate(candles) if a <= c[0] < b]
    if not idx:
        return
    i0, i1 = idx[0] - 0.5, idx[-1] + 0.5
    ax.axvspan(i0, i1, facecolor=th["band"], alpha=0.045, edgecolor="none", zorder=0.3)
    for x in (i0, i1):
        ax.axvline(x, color=th["fib"], lw=0.6, ls=(0, (2, 3)), alpha=0.5, zorder=0.35)


def render(t: dict, candles: list, tf: str = "15m", price: float = None, brand: str = "",
           start: datetime = None, badge: tuple = None, source: str = "BINANCE",
           labels: bool = False, ahead: int = 0) -> bytes:
    """PNG bytes of the chart. The position box starts at the candle of `start`
    (activation / signal time; default = last candle). `badge` = (text, colour) top-right.
    `ahead` > 0 (pending orders): the box starts that many candles AFTER the last candle,
    in empty space, so it is clear price has not reached Entry yet (`start` is ignored).
    Auto-trading trades (t["fib"]) get the modern dark theme with the liquidity-gap levels, the trade
    window and the liquidity heatmap (t["liq"])."""
    side, entry, tp, sl = t["side"], float(t["entry"]), float(t["tp"]), float(t["sl"])
    fib = t.get("fib")  # auto-trading: liquidity-gap range (0, 20, 33, 50, 66, 80, 100 %)
    th = THEMES["gray" if (fib and ST1_DARK) else "light"]
    UP_, DOWN_ = th["up"], th["down"]
    price = float(price if price is not None else candles[-1][4])
    n = len(candles)
    w = 0.62  # candle body width in index units
    box_len = max(18, n // 4)           # minimum position box width (candles)
    x0 = n - 1
    if start is not None:
        x0 = 0
        for i, c in enumerate(candles):
            if c[0] <= start:
                x0 = i
    if ahead > 0:
        x0 = n - 1 + ahead
    x1 = max(x0 + box_len, n - 1 + 6)

    fig, ax = plt.subplots(figsize=(12.5, 8.2), dpi=DPI)
    fig.patch.set_facecolor(th["bg"])
    ax.set_facecolor(th["bg"])

    margin = max(8, n * 0.12)           # empty right margin (also where the liquidity profile sits)
    xl, xr = 1.5, x1 + margin + (n * 0.18 if t.get("fib") else 0)

    for i, (_, o, h, l, c) in enumerate(candles):
        col = UP_ if c >= o else DOWN_
        ax.vlines(i, l, h, color=col, lw=1, zorder=2)
        ax.add_patch(Rectangle((i - w / 2, min(o, c)), w, max(abs(c - o), 1e-12),
                               fc=col, ec=col, lw=0.6, zorder=3))

    # position box (green = profit zone, red = loss zone)
    ax.add_patch(Rectangle((x0, min(entry, tp)), x1 - x0, abs(tp - entry),
                           fc=TP_FILL, alpha=0.18, ec="none", zorder=1))
    ax.add_patch(Rectangle((x0, min(entry, sl)), x1 - x0, abs(sl - entry),
                           fc=SL_FILL, alpha=0.18, ec="none", zorder=1))
    # progress since entry (TradingView style): the box stays anchored at the entry candle and
    # the part between Entry and the current price, up to the last candle, is filled darker:
    # green while in profit, red while in loss. A dashed line joins entry -> current price.
    cur_x = n - 1
    if cur_x > x0 and t.get("opened_at"):  # pending / cancelled orders were never in the trade
        lo_b, hi_b = min(tp, sl), max(tp, sl)
        p_clip = min(max(price, lo_b), hi_b)
        in_profit = (p_clip - entry) * (1 if side == "LONG" else -1) > 0
        if abs(p_clip - entry) > 0:
            ax.add_patch(Rectangle((x0, min(entry, p_clip)), cur_x - x0, abs(p_clip - entry),
                                   fc=TP_FILL if in_profit else SL_FILL, alpha=0.30,
                                   ec="none", zorder=1.5))
        ax.plot([x0, cur_x], [entry, p_clip], color=th["text"], lw=1, ls=(0, (4, 3)), zorder=4)
    ax.hlines(entry, x0, x1, color=th["entry"], lw=0.8, alpha=0.9, zorder=4)  # soft grey, thin like TP/SL
    ax.hlines([tp], x0, x1, color=TP_FILL, lw=0.8, alpha=0.6, zorder=4)
    ax.hlines([sl], x0, x1, color=SL_FILL, lw=0.8, alpha=0.6, zorder=4)

    risk = float(t.get("risk0") or abs(entry - sl)) or 1e-12  # 1R fixed at open
    tp_pct = abs(tp - entry) / entry * 100
    sl_pct = abs(sl - entry) / entry * 100
    rr = abs(tp - entry) / risk
    pnl_r = (1 if side == "LONG" else -1) * (price - entry) / risk
    xm = (x0 + x1) / 2
    top_is_tp = tp > entry
    if labels:  # Target / Stop / Entry boxes (⚙ setting, off by default)
        _label(ax, xm, tp, f"Target: {_fmt(tp)} ({tp_pct:.2f}%)", TP_FILL,
               "bottom" if top_is_tp else "top")
        _label(ax, xm, sl, f"Stop: {_fmt(sl)} ({sl_pct:.2f}%)", SL_FILL,
               "top" if top_is_tp else "bottom")
        _label(ax, xm, entry, f"{side.title()} @ {_fmt(entry)}\nRisk/reward ratio: {rr:.2f}",
               UP_ if pnl_r >= 0 else DOWN_, "center")

    # live price line + tags
    ax.axhline(price, color=th["text"], lw=0.8, ls=(0, (1, 2)), zorder=1)
    pcol = UP_ if candles[-1][4] >= candles[-1][1] else DOWN_
    # time left until the current candle closes, shown under the price tag (TradingView style)
    cd = None
    left = (candles[-1][0].timestamp() + _TF_SEC.get(tf, 900)) - datetime.now(timezone.utc).timestamp()
    if 0 < left <= _TF_SEC.get(tf, 900):
        h_, r_ = divmod(int(left), 3600)
        cd = f"{h_}:{r_ // 60:02d}:{r_ % 60:02d}" if h_ else f"{r_ // 60:02d}:{r_ % 60:02d}"
    tags = [(tp, _fmt(tp), TP_FILL, None), (sl, _fmt(sl), SL_FILL, None),
            (entry, _fmt(entry), th["entry"], None), (price, _fmt(price), pcol, cd)]

    lo = min(min(c[3] for c in candles), tp, sl, entry, price)
    hi = max(max(c[2] for c in candles), tp, sl, entry, price)
    if fib:
        lo, hi = min(lo, float(fib["low"])), max(hi, float(fib["high"]))
    day = t.get("day")
    d_open = None
    if fib and day:
        d_open = day.get("open")
        if d_open is None:   # fallback: first candle of today's UTC day, if it is on the chart
            last_d = candles[-1][0].astimezone(timezone.utc).date()
            first = next((c for c in candles if c[0].astimezone(timezone.utc).date() == last_d), None)
            if first is not None and first is not candles[0]:
                d_open = first[1]
        for v in (float(day["low"]), float(day["high"]), None if d_open is None else float(d_open)):
            if v is not None:
                lo, hi = min(lo, v), max(hi, v)
    # tight vertical scale: only what matters (candles, Entry/SL/TP, the 0-100 range) + a small margin;
    # yesterday's High/Low are drawn only when they fall inside that range
    pad = (hi - lo) * 0.07 or abs(hi) * 0.001
    y0, y1 = lo - pad * 1.2, hi + pad * 2.2     # extra room on top for the legend
    ax.set_ylim(y0, y1)
    # empty right margin after the box, like TradingView's space before the price scale
    # left: candles run off the edge (no white gap), right: empty margin like TradingView
    ax.set_xlim(xl, xr)

    # auto-trading overlays: levels, liquidity heatmap (no trade-window box)
    if fib:
        _draw_fib(ax, fib, th, side, xl, xr, n - 1, margin)
        if day:
            _draw_day(ax, day, th, candles, xl, xr, d_open)
    liq = t.get("liq")
    if liq:
        _draw_liq(ax, liq, th, xl, xr, y0, y1, margin, side)
    # axes styling
    ax.yaxis.tick_right()
    ax.yaxis.set_major_formatter(plt.FuncFormatter(lambda v, _: _fmt(v)))
    ax.grid(False)  # clean chart, no grid lines
    ax.set_axisbelow(True)
    for s in ax.spines.values():
        s.set_visible(False)
    ax.tick_params(colors=th["text"], labelsize=th.get("tick", 9), length=0)
    step = max(1, n // 6)
    ticks = list(range(max(12, step // 2), n, step))  # first label fully inside the chart
    ax.set_xticks(ticks)
    ax.set_xticklabels([candles[i][0].strftime("%d %b %H:%M") for i in ticks])

    _legend(ax, t["pair"], tf, source, candles[-1], th)
    if t.get("warn"):   # e.g. test of a setup that is not tradable: red banner at the top
        ax.text(0.5, 0.925, t["warn"], transform=ax.transAxes, ha="center", va="center", fontsize=13,
                fontweight="bold", color="white", zorder=20,
                bbox=dict(boxstyle="round,pad=0.5", fc="#F6465D", ec="#F6465D"))
    if badge and not fib:
        ax.text(0.985, 0.025, badge[0], transform=ax.transAxes, ha="right", va="bottom", fontsize=11,
                fontweight="bold", color="white",
                bbox=dict(boxstyle="round,pad=0.4", fc=badge[1], ec=badge[1]))
    if brand:
        ax.text(0.5, 0.5, brand, transform=ax.transAxes, ha="center", va="center",
                fontsize=42, color=th["brand"], alpha=0.05, fontweight="bold")

    # axes flush with the left/top edges; room only for the price scale and time axis
    fig.subplots_adjust(left=0, right=0.905, top=1, bottom=0.06)
    _place_tags(ax, fig, tags)
    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor=th["bg"])
    plt.close(fig)
    return _frame(buf.getvalue(), th)


DPI = 200  # sharp output (2000 x 1240 px)
FRAME_BG = "#E0E3EB"      # outside the chart card (TradingView window frame)
FRAME_BORDER = "#D1D4DC"  # 1px card border
RADIUS, MARGIN = 16, 10

ST1_DARK = True  # auto-trading charts use the modern dark theme (False = same light look as manual trades)
THEMES = {
    "light": dict(bg=BG, fg="#131722", text=TEXT, up=UP, down=DOWN, frame=FRAME_BG, border=FRAME_BORDER,
                  entry="#787B86", fib="#9598A1", band="#000000", pill="#FFFFFF", brand="#131722",
                  open_lbl="#1E3A9F"),
    # TradingView grey look (auto-trading charts): grey canvas, green / navy candles, thin black levels
    "gray": dict(bg="#C8C8C8", fg="#131722", text="#131722", up="#388E3C", down="#262B36",
                 frame="#131313", border="#2A2A2A", entry="#5E6272", fib="#4A4F5E", band="#000000",
                 pill="#FFFFFF", brand="#131722", open_lbl="#1A2F9E", pdl="#3A35C8", key="#D32F3F",
                 tick=11),
    "dark": dict(bg="#0B0F17", fg="#E6E9F2", text="#8791A7", up="#2EBD85", down="#F6465D",
                 frame="#04060A", border="#222A3D", entry="#6C7A99", fib="#8791A7", band="#FFFFFF",
                 pill="#141A28", brand="#FFFFFF", open_lbl="#5B8DEF"),
}


def _frame(png: bytes, th: dict = None) -> bytes:
    """Put the chart on a card with rounded TOP corners, like a TradingView window.
    Corners are drawn on a solid frame colour (not transparency), because Telegram
    converts photos to JPEG and transparent corners would turn black."""
    from PIL import Image, ImageDraw
    th = th or THEMES["light"]
    MARGIN, RADIUS = round(10 * DPI / 120), round(16 * DPI / 120)   # card frame scales with the resolution
    chart_img = Image.open(io.BytesIO(png)).convert("RGB")
    w, h = chart_img.size
    W, H = w + 2 * MARGIN, h + MARGIN
    out = Image.new("RGB", (W, H), th["frame"])
    k = 4  # supersampling for smooth anti-aliased corners

    def card_mask(inset: int) -> Image.Image:
        m = Image.new("L", (w * k, (h + RADIUS) * k), 0)
        ImageDraw.Draw(m).rounded_rectangle(
            (inset * k, inset * k, (w - inset) * k - 1, (h + RADIUS) * k), radius=RADIUS * k, fill=255)
        return m.resize((w, h + RADIUS), Image.LANCZOS).crop((0, 0, w, h))

    out.paste(Image.new("RGB", (w, h), th["border"]), (MARGIN, MARGIN), card_mask(0))
    out.paste(chart_img, (MARGIN, MARGIN), card_mask(1))
    res = io.BytesIO()
    out.save(res, format="PNG", optimize=True)
    return res.getvalue()


async def snapshot(session, t: dict, tf: str = "15m", price: float = None, brand: str = "",
                   start: datetime = None, badge: tuple = None, labels: bool = False,
                   ahead: int = 0):
    """Fetch candles and render in a worker thread. Returns PNG bytes or None."""
    limit = 90
    if ahead > 0:
        start = None  # pending box floats after the last candle, no need for older candles
    if start is not None:  # make sure the activation candle is on the chart (max 300 candles)
        back = (datetime.now(timezone.utc) - start).total_seconds() / _TF_SEC.get(tf, 900)
        limit = int(min(300, max(90, back + 20)))
    d = t.get("day") or {}
    if d.get("date") and t.get("fib"):   # auto-trading: the view starts at the previous day, like TradingView
        try:
            ps = datetime.fromisoformat(d["date"]).replace(tzinfo=timezone.utc)
            back = (datetime.now(timezone.utc) - ps).total_seconds() / _TF_SEC.get(tf, 900)
            limit = int(min(600, max(limit, back + 10)))
        except Exception:
            pass
    source, candles = await get_klines(session, t["pair"], tf, limit)
    if not candles:
        return None
    try:
        return await asyncio.to_thread(render, t, candles, tf, price, brand, start, badge,
                                       source, labels, ahead)
    except Exception:
        log.exception("chart render failed for %s", t.get("pair"))
        return None
