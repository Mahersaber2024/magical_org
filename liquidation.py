import asyncio
import html
import json
import logging
import os
import re
import statistics
import time

from bs4 import BeautifulSoup

log = logging.getLogger("liquidation")

URL = os.getenv("COINGLASS_URL", "https://www.coinglass.com/LiquidationHeatMap/{coin}")
PROXY = os.getenv("COINGLASS_PROXY", "").strip()
EMAIL = os.getenv("COINGLASS_EMAIL", "").strip()
PASSWORD = os.getenv("COINGLASS_PASSWORD", "")
COINS = ("BTC", "ETH", "SOL", "XRP", "BNB", "DOGE")
CACHE_TTL = 60
FORCE_MIN_AGE = 20
STALE_MAX_AGE = 900
NAV_TIMEOUT_MS = 45_000


def _env_num(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "").strip() or default)
    except ValueError:
        return default


QUOTE = (os.getenv("LIQ_QUOTE", "USDT").strip().upper() or "USDT")
EXCHANGE = os.getenv("LIQ_EXCHANGE", "Binance").strip() or "Binance"
PAIRS = {c: f"{c}{QUOTE}" for c in COINS}

TOP_N = int(_env_num("LIQ_TOP_N", 80))
MAX_DIST = _env_num("LIQ_MAX_DIST", 0)


RANGES = {"12h": "12 hour", "24h": "24 hour", "48h": "48 hour", "3d": "3 day", "1w": "1 week",
          "2w": "2 week", "1m": "1 month", "3m": "3 month", "6m": "6 month", "1y": "1 year", "2y": "2 year"}
DEFAULT_RANGE = "24h"
TIMEZONE = os.getenv("LIQ_TZ", "America/New_York").strip()   # the site shows chart times in this zone
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0.0.0 Safari/537.36")

_lock = asyncio.Lock()
_cache: dict = {}

_WAIT_JS = ("() => document.querySelectorAll('[data-lv=\"true\"] [class*=\"Rail_lp\"]').length >= 2"
            " && document.querySelectorAll('[class*=\"Rail_statRow\"]').length >= 1")


class LiqError(Exception):
    pass


class NeedLogin(LiqError):
    pass


STATE_FILE = os.getenv("COINGLASS_STATE", "").strip() or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "coinglass_state.json")
_GATE_JS = "() => /sign in to view/i.test(document.body.innerText || '')"
_NEED_LOGIN_MSG = ("این بازه در CoinGlass فقط بعد از ورود به حساب باز می‌شود. COINGLASS_EMAIL و COINGLASS_PASSWORD "
                   "را در فایل .env بگذار و سرویس را ریستارت کن.")

_UNAVAILABLE: set = set()
_RANGE_MODEL: dict = {}


def ranges() -> dict:
    return {k: v for k, v in RANGES.items() if k not in _UNAVAILABLE} or dict(RANGES)


def pair_label(coin: str) -> str:
    return PAIRS.get((coin or "").upper(), (coin or "").upper())


_UNITS = {"": 1.0, "K": 1e3, "M": 1e6, "B": 1e9, "T": 1e12}


def _amount(text: str):
    m = re.search(r"(\d[\d,]*\.?\d*)\s*([KMBT]?)", (text or "").replace(" ", ""), re.I)
    if not m:
        return None
    return float(m.group(1).replace(",", "")) * _UNITS[m.group(2).upper()]


def _pct(text: str):
    m = re.search(r"([+-]?\d+(?:\.\d+)?)\s*%", text or "")
    return float(m.group(1)) if m else None


def _cls(prefix: str):
    return re.compile(r"(^|\s)" + re.escape(prefix))


def _levels(block) -> list:
    out = []
    for lp in block.find_all(class_=_cls("Rail_lp")):
        la = lp.find_next_sibling(class_=_cls("Rail_la"))
        if la is None:
            continue
        ld = la.find(class_=_cls("Rail_ld"))
        price = _amount(lp.get_text())
        pct = _pct(ld.get_text()) if ld else None
        first = la.find(string=True, recursive=False)
        amt = _amount(first or "")
        if price is None or pct is None or amt is None:
            continue
        out.append({"price": price, "pct": pct, "amount": amt})
    return out


def _overview(rail) -> dict:
    o = {}
    top = rail.find(class_=_cls("Rail_stTop"))
    if top and top.find("b"):
        o["total"] = _amount(top.find("b").get_text())
    ls = rail.find(class_=_cls("Rail_stLs"))
    if ls:
        for div in ls.find_all("div", recursive=False):
            k = div.find(class_=_cls("Rail_k"))
            b = div.find("b")
            if not k or not b:
                continue
            label = k.get_text(" ", strip=True).lower()
            i = b.find("i")
            share = _pct(i.get_text()) if i else None
            val = _amount(b.find(string=True, recursive=False) or "")
            if "long" in label:
                o["longs"], o["longs_share"] = val, share
            elif "short" in label:
                o["shorts"], o["shorts_share"] = val, share
    for row in rail.find_all(class_=_cls("Rail_statRow")):
        k = row.find(class_=_cls("Rail_k"))
        v = row.find(class_=_cls("Rail_v"))
        if not k or not v:
            continue
        label = k.get_text(" ", strip=True).lower()
        text = v.get_text(" ", strip=True)
        if "liquidated in 24h" in label:
            o["liq24"] = _amount(text)
        elif "longs / shorts" in label:
            parts = [x for x in text.split("/")]
            if len(parts) == 2:
                o["liq24_longs"], o["liq24_shorts"] = _amount(parts[0]), _amount(parts[1])
        elif "largest single" in label:
            o["largest"] = _amount(text)
        elif "price step" in label:
            o["step"] = _amount(text)
    return o


def parse_page(page_html: str) -> dict:
    soup = BeautifulSoup(page_html, "html.parser")
    rail = soup.find("aside", class_=_cls("Rail_rail"))
    if rail is None:
        raise LiqError("ساختار صفحه‌ی CoinGlass تغییر کرده (پنل Key liquidation levels پیدا نشد).")
    blocks = rail.find_all(attrs={"data-lv": "true"})
    levels = [lv for b in blocks for lv in _levels(b)]
    if not levels:
        raise LiqError("سطح‌های لیکوئیدیشن در صفحه خالی بود.")
    shorts = [x for x in levels if x["pct"] > 0]
    longs = [x for x in levels if x["pct"] < 0]
    implied = [x["price"] / (1 + x["pct"] / 100) for x in levels if abs(x["pct"]) > 0.05]
    price = statistics.median(implied) if implied else None
    h1 = soup.find("h1")
    title = h1.get_text(" ", strip=True) if h1 else ""
    title = re.sub(r"\s*Liquidation Heatmap\s*$", "", title, flags=re.I)
    live = soup.find(class_=_cls("Toolbar_live"))
    updated = live.get_text(" ", strip=True).replace("Updated", "").strip() if live else ""
    pair = exchange = ""
    lab = soup.find(class_=_cls("TopBar_pickLab"))
    if lab is not None:
        b = lab.find("b")
        pair = b.get_text(strip=True) if b else ""
        ex = lab.find(class_=_cls("TopBar_pex"))
        exchange = ex.get_text(" ", strip=True) if ex else ""
    if not pair:
        m = re.match(r"\s*(\S+)\s+([A-Z0-9]{5,})\s*$", title)
        if m:
            exchange, pair = m.group(1), m.group(2)
    model = ""
    for li in soup.find_all("li", attrs={"data-index": re.compile(r"^tab-[123]$")}):
        if any(c.startswith("ui_on") for c in (li.get("class") or [])):
            model = li["data-index"][-1]
    return {"title": title, "pair": pair, "exchange": exchange, "model": model, "price": price,
            "updated": updated, "shorts": shorts, "longs": longs, "overview": _overview(rail)}


_RAIL_SIG_JS = "() => (document.querySelector('aside[class*=Rail_rail]') || document.body).innerText"

_HOURS = {"h": 1, "hour": 1, "d": 24, "day": 24, "w": 168, "week": 168,
          "mo": 720, "month": 720, "y": 8760, "year": 8760}
_RANGE_TRIGGER_RX = re.compile(r"^\s*\d+\s*(hour|day|week|month|year)s?\s*$", re.I)


def _hours(label: str):
    m = re.match(r"\s*(\d+)\s*([a-z]+)", label or "", re.I)
    if not m:
        return None
    unit = m.group(2).lower()
    if unit not in _HOURS and unit.endswith("s"):
        unit = unit[:-1]
    k = _HOURS.get(unit)
    return int(m.group(1)) * k if k else None


_OPTS_JS = r"""
() => {
  document.querySelectorAll('[data-liq-opt]').forEach(e => e.removeAttribute('data-liq-opt'));
  const vis = el => { const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const lead = /^\s*\d+\s*[a-zA-Z]+/, strict = /^\s*\d+\s*[a-zA-Z]+\s*$/;
  const popup = '[role=listbox],[role=menu],[role=dialog],[class*=opover],[class*=ropdown],[class*=Menu],[class*=menu]';
  let els = Array.from(document.querySelectorAll('[role="option"]')).filter(e => lead.test((e.textContent || '').trim()));
  if (!els.length)
    els = Array.from(document.querySelectorAll('body *')).filter(e => !e.children.length
          && !e.closest('[data-role="select-trigger"]') && strict.test((e.textContent || '').trim()));
  els = els.filter(vis);
  const inPop = els.filter(e => e.closest(popup));
  if (inPop.length) els = inPop;
  return els.map((e, i) => {
    e.setAttribute('data-liq-opt', String(i));
    const row = e.closest('[role=option]') || e.parentElement || e;
    const w = document.createTreeWalker(e, NodeFilter.SHOW_TEXT);
    let own = '', n;
    while ((n = w.nextNode())) { const t = n.textContent.trim(); if (t) { own = t; break; } }
    const rest = (row.textContent || '').replace(own, '');
    return {i, text: own,
            locked: !!(row.querySelector('[class*=primeTag]') || /\b(prime|vip)\b/i.test(rest))};
  });
}
"""

_MODEL_ON_JS = r"""
() => {
  const on = Array.from(document.querySelectorAll('li[data-index^="tab-"]'))
    .find(li => /^tab-[123]$/.test(li.dataset.index) && /ui_on/.test(li.className));
  return on ? on.dataset.index : 'tab-1';
}
"""


async def _settle(page, extra_ms: int = 350) -> None:
    try:
        await page.wait_for_function(_WAIT_JS, timeout=15000)
    except Exception:
        pass
    await page.wait_for_timeout(extra_ms)


async def _dismiss_overlays(page) -> None:
    for sel in ('aside[aria-label="CoinGlass Legend"] button[aria-label="Close"]',
                'button:has-text("Accept all")', 'button:has-text("Got it")', 'button:has-text("I agree")'):
        try:
            loc = page.locator(sel).first
            if await loc.count() and await loc.is_visible():
                await loc.click(timeout=1500)
        except Exception:
            pass


async def _ensure_pair(page, coin: str) -> None:
    want = PAIRS[coin]
    try:
        tab = page.locator('li[data-index="tab-pair"]').first
        if await tab.count():
            on = await tab.evaluate("el => /ui_on/.test(el.className) || el.getAttribute('aria-selected') === 'true'")
            if not on:
                await tab.click(timeout=6000)
                await _settle(page, 400)
        cur = await page.evaluate("() => { const b = document.querySelector('[class*=\"TopBar_pickLab\"] b');"
                                  " return b ? b.textContent.trim() : ''; }")
        if cur.upper() == want:
            return
        log.info("liquidation: page shows pair %r, want %r - opening the picker", cur, want)
        await page.locator('[class*="TopBar_pickBtn"]').first.click(timeout=3000)
        box = page.locator("input:visible").last
        await box.fill(want, timeout=6000)
        await page.wait_for_timeout(600)
        row = page.locator("li, [role='option'], tr, [role='row']").filter(
            has_text=re.compile(r"(^|\b)" + re.escape(want) + r"(\b|$)", re.I)).filter(
            has_text=re.compile(re.escape(EXCHANGE), re.I)).first
        await row.click(timeout=6000)
        await _settle(page, 400)
    except Exception as ex:
        log.warning("liquidation pair select failed (%s): %s: %s", want, type(ex).__name__, ex)


async def _open_range(page) -> list:
    trig = page.locator('[aria-label="Range"] [data-role="select-trigger"], [aria-label="Range"] [role="combobox"]').first
    if not await trig.count():
        trig = page.locator("[role='combobox'], button, [role='button']").filter(has_text=_RANGE_TRIGGER_RX).first
    try:
        await trig.click(timeout=6000)
    except Exception:
        await trig.click(timeout=6000, force=True)
    await page.wait_for_timeout(200)
    opts = await page.evaluate(_OPTS_JS)
    if not opts:
        await page.wait_for_timeout(700)
        opts = await page.evaluate(_OPTS_JS)
    return opts


async def _try_range(page, want_h: int):
    opts = await _open_range(page)
    for o in opts:
        if _hours(o["text"]) == want_h:
            if o["locked"]:
                await page.keyboard.press("Escape")
                return "locked", opts
            await page.locator(f'[data-liq-opt="{o["i"]}"]').first.click(timeout=6000)
            return "ok", opts
    await page.keyboard.press("Escape")
    return "missing", opts


async def _switch_model(page, tab: str) -> bool:
    li = page.locator(f'li[data-index="{tab}"]').first
    if not await li.count():
        return False
    if await li.locator('[class*="primeTag"]').count():
        return False
    await li.click(timeout=6000)
    await _settle(page, 400)
    return True


async def _select_range(page, rng: str) -> None:
    label = RANGES[rng]
    want_h = _hours(label)
    seen, locked_seen = [], False
    try:
        before = await page.evaluate(_RAIL_SIG_JS)
        current = await page.evaluate(_MODEL_ON_JS)
        order = [m for m in ([_RANGE_MODEL.get(rng)] + [current, "tab-1", "tab-2", "tab-3"]) if m]
        tried = []
        for tab in order:
            if tab in tried:
                continue
            tried.append(tab)
            if tab != current:
                if not await _switch_model(page, tab):
                    continue
                current = tab
            status, opts = await _try_range(page, want_h)
            seen += [o["text"] for o in opts if o["text"] not in seen]
            if status == "locked":
                locked_seen = True
                continue
            if status == "ok":
                _RANGE_MODEL[rng] = current
                _UNAVAILABLE.discard(rng)
                await page.wait_for_timeout(500)
                if await page.evaluate(_GATE_JS):
                    raise NeedLogin(_NEED_LOGIN_MSG)
                if await page.locator('[class*="Toolbar_primeContent"], [class*="Toolbar_primeModal"]').count():
                    await page.keyboard.press("Escape")
                    raise _Locked()
                try:
                    await page.wait_for_function(
                        "(b) => { const a = document.querySelector('aside[class*=Rail_rail]');"
                        " return ((a || document.body).innerText) !== b; }", arg=before, timeout=10000)
                except Exception:
                    pass
                await _settle(page)
                return
    except _Locked:
        locked_seen = True
    except LiqError:
        raise
    except Exception as ex:
        log.warning("liquidation range select failed (%s): %s: %s", rng, type(ex).__name__, ex)
        raise LiqError(f"انتخاب بازه‌ی {label} روی صفحه‌ی CoinGlass ناموفق بود؛ بازه‌ی دیگری امتحان کن.")
    if locked_seen:
        _UNAVAILABLE.add(rng)
        raise LiqError(f"بازه‌ی {label} در CoinGlass فقط برای اشتراک Prime باز است؛ بازه‌ی دیگری امتحان کن.")
    if seen:
        _UNAVAILABLE.add(rng)
        raise LiqError(f"بازه‌ی {label} روی صفحه‌ی CoinGlass وجود ندارد. بازه‌های موجود: " + "، ".join(seen))
    log.warning("liquidation: Range dropdown opened but no options were found (%s)", rng)
    raise LiqError(f"انتخاب بازه‌ی {label} روی صفحه‌ی CoinGlass ناموفق بود؛ بازه‌ی دیگری امتحان کن.")


class _Locked(Exception):
    pass


IDLE_CLOSE = int(_env_num("LIQ_IDLE_CLOSE", 600))
MAX_PAGES = 2
_BLOCK_RX = re.compile(r"googletagmanager|google-analytics|doubleclick|googlesyndication|adservice|hotjar|"
                       r"clarity\.ms|facebook\.net|twitter\.com|tiktok|sentry|segment\.|intercom|crisp\.chat", re.I)

_pw = None
_browser = None
_pages: dict = {}
_idle_handle = None


async def _close_all() -> None:
    global _pw, _browser, _pages
    for ent in list(_pages.values()):
        try:
            await ent["ctx"].close()
        except Exception:
            pass
    _pages = {}
    if _browser is not None:
        try:
            await _browser.close()
        except Exception:
            pass
    _browser = None
    if _pw is not None:
        try:
            await _pw.stop()
        except Exception:
            pass
    _pw = None


async def _idle_close() -> None:
    async with _lock:
        if _pages and time.time() - max(e["ts"] for e in _pages.values()) >= IDLE_CLOSE - 1:
            log.info("liquidation: idle, closing the browser")
            await _close_all()


def _schedule_idle() -> None:
    global _idle_handle
    if _idle_handle is not None:
        _idle_handle.cancel()
    loop = asyncio.get_running_loop()
    _idle_handle = loop.call_later(IDLE_CLOSE + 1, lambda: asyncio.ensure_future(_idle_close()))


async def _ensure_browser():
    global _pw, _browser
    if _browser is not None and _browser.is_connected():
        return _browser
    await _close_all()
    from playwright.async_api import async_playwright
    _pw = await async_playwright().start()
    launch = dict(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
    if PROXY:
        launch["proxy"] = {"server": PROXY}
    try:
        _browser = await _pw.chromium.launch(**launch)
    except Exception as ex:
        await _close_all()
        if "Executable doesn't exist" in str(ex) or "playwright install" in str(ex):
            raise LiqError("Chromium نصب نیست. روی سرور اجرا کن: playwright install --with-deps chromium")
        raise LiqError(f"اجرای مرورگر ناموفق بود: {str(ex)[:120]}")
    return _browser


async def _slim(route):
    req = route.request
    if req.resource_type in ("image", "media", "font") or _BLOCK_RX.search(req.url):
        await route.abort()
    else:
        await route.continue_()


COOKIES_FILE = os.getenv("COINGLASS_COOKIES", "").strip() or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "coinglass_cookies.json")
_SAMESITE = {"lax": "Lax", "strict": "Strict", "none": "None", "no_restriction": "None"}


def _clean_domain(d) -> str:
    return re.sub(r"^\[([^\]]+)\]\(.*\)$", r"\1", str(d).strip())        # un-mangle "[host](url)"


def _load_cookies() -> list:
    """Cookies exported from a logged-in browser (JSON list from a cookie-export extension) -> Playwright format."""
    if not os.path.exists(COOKIES_FILE):
        return []
    try:
        with open(COOKIES_FILE, encoding="utf8") as f:
            raw = json.load(f)
    except Exception as ex:
        log.warning("liquidation: cannot read %s: %s", COOKIES_FILE, ex)
        return []
    out = []
    for c in raw if isinstance(raw, list) else []:
        try:
            domain = _clean_domain(c["domain"])
            ck = {"name": c["name"], "value": c["value"], "domain": domain, "path": c.get("path") or "/",
                  "secure": bool(c.get("secure")), "httpOnly": bool(c.get("httpOnly")),
                  "sameSite": _SAMESITE.get(str(c.get("sameSite")).lower(), "Lax")}
            if ck["sameSite"] == "None":
                ck["secure"] = True
            if c.get("expirationDate") and not c.get("session"):
                ck["expires"] = float(c["expirationDate"])
            out.append(ck)
        except Exception:
            continue
    return out


def parse_cookies(text: str) -> list:
    """Cookie export JSON (list, or {"cookies": [...]}) or a 'name=value; name2=value2' header -> list of dicts."""
    t = re.sub(r"^\s*```\w*\s*|\s*```\s*$", "", text or "").strip()
    try:
        data = json.loads(t)
    except ValueError:
        data = None
    if isinstance(data, dict):
        data = data.get("cookies") or [data]
    if not isinstance(data, list):
        t = re.sub(r"^\s*cookie\s*:\s*", "", t, flags=re.I)
        data = [{"name": k, "value": v.strip(), "domain": ".coinglass.com", "path": "/", "secure": True}
                for k, v in re.findall(r"([^=;\s]+)=([^;]*)", t)]
    out = []
    for c in data:
        if not isinstance(c, dict) or not c.get("name") or c.get("value") in (None, ""):
            continue
        c = dict(c, domain=_clean_domain(c.get("domain") or ".coinglass.com"))
        if "coinglass" in c["domain"]:
            out.append(c)
    if not out:
        raise LiqError("کوکی معتبری برای coinglass.com پیدا نشد. خروجی JSON افزونه‌ی Cookie را کامل بفرست.")
    return out


def cookies_status() -> dict:
    cks = _load_cookies()
    exp = [c["expires"] for c in cks if c.get("expires")]
    return {"count": len(cks), "names": [c["name"] for c in cks], "expires": min(exp) if exp else None}


async def reset_session() -> None:
    """Drop the open browser pages and cached results so the next fetch starts with the current cookies."""
    async with _lock:
        await _close_all()
        _cache.clear()
        _UNAVAILABLE.clear()
        _RANGE_MODEL.clear()
        try:
            os.remove(STATE_FILE)
        except OSError:
            pass


async def save_cookies(text: str) -> dict:
    cks = parse_cookies(text)
    tmp = COOKIES_FILE + ".tmp"
    with open(tmp, "w", encoding="utf8") as f:
        json.dump(cks, f)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, COOKIES_FILE)
    await reset_session()
    return cookies_status()


async def clear_cookies() -> None:
    try:
        os.remove(COOKIES_FILE)
    except OSError:
        pass
    await reset_session()


def _ctx_args() -> dict:
    args = dict(user_agent=UA, locale="en-US", viewport={"width": 1440, "height": 900})
    if TIMEZONE:
        args["timezone_id"] = TIMEZONE
    if os.path.exists(STATE_FILE):
        args["storage_state"] = STATE_FILE
    return args


async def test_login() -> dict:
    """Open the heatmap with the saved cookies in a throw-away browser context and check the account is signed in."""
    if not _load_cookies() and not os.path.exists(STATE_FILE):
        raise LiqError("کوکی ثبت نشده است.")
    async with _lock:
        br = await _ensure_browser()
        ctx = await br.new_context(**_ctx_args())
        try:
            await ctx.add_cookies(_load_cookies())
            page = await ctx.new_page()
            try:
                await page.goto(URL.format(coin="BTC"), wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
                await page.wait_for_function(_WAIT_JS, timeout=NAV_TIMEOUT_MS)
            except Exception:
                title = ""
                try:
                    title = await page.title()
                except Exception:
                    pass
                if re.search(r"just a moment|attention required|cloudflare|access denied", title, re.I):
                    raise LiqError("CoinGlass مرورگر سرور را بلاک کرد (چالش Cloudflare).")
                raise LiqError("صفحه‌ی CoinGlass در زمان مجاز لود نشد.")
            await _dismiss_overlays(page)
            await page.wait_for_timeout(1500)
            signin = 0
            for sel in ('button:has-text("Sign in")', 'a:has-text("Sign in")', 'button:has-text("Log in")',
                        'a:has-text("Log in")', 'button:has-text("Login")', 'a:has-text("Login")'):
                signin += await page.locator(sel).locator("visible=true").count()
            gate, note = None, ""
            try:
                await _select_range(page, "1w")
                gate = False
            except NeedLogin:
                gate = True
            except LiqError as ex:
                note = str(ex)
            return {"signin_button": signin > 0, "gate": gate, "note": note,
                    "ok": signin == 0 and gate is not True}
        finally:
            await ctx.close()


async def _do_login() -> None:
    email = EMAIL
    secret = PASSWORD
    if not email or not secret:
        raise NeedLogin(_NEED_LOGIN_MSG)
    br = await _ensure_browser()
    ctx = await br.new_context(user_agent=UA, locale="en-US", viewport={"width": 1440, "height": 900},
                               **({"timezone_id": TIMEZONE} if TIMEZONE else {}))
    page = await ctx.new_page()
    pwd = page.locator('input[type="password"]:visible').first
    shot = os.path.join(os.path.dirname(STATE_FILE), "liq_login_fail.png")
    try:
        await page.goto(URL.format(coin="BTC"), wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
        await page.wait_for_timeout(2500)
        await _dismiss_overlays(page)
        if not await pwd.count():
            for sel in ('button:has-text("Sign in")', 'a:has-text("Sign in")', 'button:has-text("Log in")',
                        'a:has-text("Log in")', 'button:has-text("Login")', 'a:has-text("Login")'):
                loc = page.locator(sel).locator("visible=true").first
                if await loc.count():
                    await loc.click(timeout=4000)
                    break
            await page.wait_for_timeout(1500)
        if not await pwd.count():
            await page.goto("https://www.coinglass.com/login", wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
            await page.wait_for_timeout(2500)
        box = page.locator('input[type="email"]:visible, input[name="email" i]:visible, input[placeholder*="mail" i]:visible, '
                           'input[autocomplete="username"]:visible, input[type="text"]:visible').first
        await box.fill(email, timeout=8000)
        await pwd.fill(secret, timeout=8000)
        await pwd.press("Enter")
        try:
            await page.wait_for_selector('input[type="password"]', state="hidden", timeout=15000)
        except Exception:
            raise LiqError("ورود به CoinGlass ناموفق بود (رمز اشتباه، کپچا یا کد تأیید؟). "
                           "اسکرین‌شات: liq_login_fail.png")
        await page.wait_for_timeout(2000)
        await ctx.storage_state(path=STATE_FILE)
        try:
            os.chmod(STATE_FILE, 0o600)
        except OSError:
            pass
        log.info("liquidation: signed in to CoinGlass, session saved")
    except LiqError:
        try:
            await page.screenshot(path=shot)
        except Exception:
            pass
        raise
    except Exception as ex:
        try:
            await page.screenshot(path=shot)
        except Exception:
            pass
        log.warning("liquidation login failed: %s: %s", type(ex).__name__, ex)
        raise LiqError("ورود خودکار به CoinGlass ناموفق بود (فرم لاگین پیدا نشد). اسکرین‌شات: liq_login_fail.png")
    finally:
        await ctx.close()


async def _open_page(coin: str, step) -> dict:
    from playwright.async_api import TimeoutError as PWTimeout
    br = await _ensure_browser()
    ctx = await br.new_context(**_ctx_args())
    try:
        cookies = _load_cookies()
        if cookies:
            await ctx.add_cookies(cookies)
        await ctx.route("**/*", _slim)
        page = await ctx.new_page()
        try:
            await page.goto(URL.format(coin=coin), wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
            await page.wait_for_function(_WAIT_JS, timeout=NAV_TIMEOUT_MS)
        except PWTimeout:
            title = ""
            try:
                title = await page.title()
            except Exception:
                pass
            if re.search(r"just a moment|attention required|cloudflare|access denied", title, re.I):
                raise LiqError("CoinGlass مرورگر سرور را بلاک کرد (چالش Cloudflare). "
                               "از IP دیگر یا COINGLASS_PROXY در .env استفاده کن.")
            raise LiqError("صفحه‌ی CoinGlass در زمان مجاز لود نشد؛ کمی بعد دوباره امتحان کن.")
        await _dismiss_overlays(page)
        step(35)
        await _ensure_pair(page, coin)
    except BaseException:
        await ctx.close()
        raise
    ent = {"page": page, "ctx": ctx, "rng": DEFAULT_RANGE, "ts": time.time()}
    _pages[coin] = ent
    while len(_pages) > MAX_PAGES:
        old = min((k for k in _pages if k != coin), key=lambda k: _pages[k]["ts"])
        try:
            await _pages.pop(old)["ctx"].close()
        except Exception:
            pass
    return ent


async def _drop(coin: str) -> None:
    ent = _pages.pop(coin, None)
    if ent:
        try:
            await ent["ctx"].close()
        except Exception:
            pass


async def _refresh(page) -> None:
    btn = page.locator('button[aria-label="Refresh"]').first
    if not await btn.count():
        await page.reload(wait_until="domcontentloaded")
        await _settle(page, 300)
        return
    before = await page.evaluate(_RAIL_SIG_JS)
    await btn.click(timeout=4000)
    try:
        await page.wait_for_function(
            "(b) => { const a = document.querySelector('aside[class*=Rail_rail]');"
            " return ((a || document.body).innerText) !== b; }", arg=before, timeout=2500)
    except Exception:
        pass
    await _settle(page, 300)


# The side panel lists only the key levels. Every level of the chart is shown by its hover box
# (a few price rows around the mouse), so the mouse is swept down the newest column.
_TIP_JS = r"""
() => {
  const tip = document.querySelector('[class*="ChartArea_tip"]');
  if (!tip || tip.hidden) return null;
  const grid = tip.querySelector('[class*="ChartArea_ng__"]');
  if (!grid) return null;
  const heads = Array.from(grid.querySelectorAll('[class*="ChartArea_ngh"]'));
  const col = heads.findIndex(h => /ChartArea_on__/.test(h.className));
  if (col < 0) return null;
  const rows = [];
  let cells = [];
  for (const el of grid.children) {
    if (/ChartArea_ngc/.test(el.className)) cells.push(el.textContent.trim());
    else if (/ChartArea_ngp/.test(el.className)) {
      rows.push([el.textContent.trim(), cells[col] || '']);
      cells = [];
    }
  }
  return rows;
}
"""
SWEEP_PX = 5
# CoinGlass groups neighbouring price rows in the hover box when the chart is short:
# x = ceil(6 / px_per_row). With x > 1 every hover row is the SUM of x bins and its label is the
# group's lower edge; with x == 1 every row is one bin and its label is the bin CENTER. A taller
# viewport gives x == 1, which is the only way to get the real bin edges.
CHART_HEIGHTS = (800, 1100, 1400, 1800, 2300, 3000)
_STEP_JS = r"""
() => {
  const tip = document.querySelector('[class*="ChartArea_tip"]');
  if (!tip || tip.hidden) return null;
  const h = tip.querySelector('[class*="ChartArea_th2"]');
  return h && h.lastElementChild ? h.lastElementChild.textContent : null;
}
"""


_COL_JS = r"""
() => {
  const tip = document.querySelector('[class*="ChartArea_tip"]');
  if (!tip || tip.hidden) return null;
  const th = tip.querySelector('[class*="ChartArea_th__"]'), th2 = tip.querySelector('[class*="ChartArea_th2"]');
  const m = th && th.firstElementChild ? th.firstElementChild.textContent.match(/\d{1,2}:\d{2}/) : null;
  const first = th2 && th2.firstElementChild ? th2.firstElementChild.textContent : '';
  return {time: m ? m[0] : '', latest: /^\s*latest/i.test(first)};
}
"""
_CHART_H_JS = """
(h) => {
  let s = document.getElementById('liq-h');
  if (!s) { s = document.createElement('style'); s.id = 'liq-h'; document.head.appendChild(s); }
  s.textContent = h ? '[class*="ChartArea_single"]{height:' + h + 'px !important}' : '';
}
"""


async def _set_chart_height(page, h, width: int, base_h: int) -> None:
    """The site caps the chart at ~800px, so its CSS height is overridden (and the viewport made to fit it)."""
    await page.evaluate(_CHART_H_JS, h)
    await page.set_viewport_size({"width": width, "height": (h + 500) if h else base_h})
    await page.wait_for_timeout(600)


async def _locate_column(page):
    """Hover the newest chart column. Returns (canvas box, x) or (None, None)."""
    canvas = page.locator('canvas[class*="ChartArea_ov"]').first
    # leave room above the canvas: the site's sticky top bar would otherwise cover (and hide) its first rows
    await canvas.evaluate("el => { el.scrollIntoView({block: 'start'}); window.scrollBy(0, -170); }")
    await page.wait_for_timeout(150)
    box = await canvas.bounding_box()
    mid = box["y"] + box["height"] / 2
    for back in range(4, 200, 4):          # from the right edge, past the price axis
        px = box["x"] + box["width"] - back
        await page.mouse.move(px, mid)
        await page.wait_for_timeout(30)
        if await page.evaluate(_TIP_JS):
            for extra in range(1, 9):       # the newest column is the rightmost one: nudge right until the box says so
                info = await page.evaluate(_COL_JS)
                if info and info["latest"]:
                    break
                await page.mouse.move(px + extra, mid)
                await page.wait_for_timeout(30)
                if not await page.evaluate(_TIP_JS):
                    await page.mouse.move(px + extra - 1, mid)
                    break
                px += 1
            return box, px
    return None, None


async def _fit_height(page, width: int, base_h: int) -> tuple:
    """Grow the chart until the hover box shows single price bins (the step stops shrinking).
    Returns (height, stable); stable is only True when the chart really got taller and the step stayed put."""
    prev = None
    for h in CHART_HEIGHTS:
        await _set_chart_height(page, h, width, base_h)
        box, _ = await _locate_column(page)
        if box is None:
            continue
        st = _amount(await page.evaluate(_STEP_JS) or "")
        if not st:
            continue
        grew = box["height"] >= h * 0.9
        log.info("liquidation: chart height %d (real %d) -> hover price step %s", h, box["height"], st)
        if not grew:
            return h, False                 # the override did not take effect: cannot tell
        if prev is not None and st >= prev[1] * 0.99:
            return prev[0], True            # same step at a taller chart: it is the real bin
        prev = (h, st)
    return (prev[0] if prev else CHART_HEIGHTS[0]), False


async def _read_chart(page) -> tuple:
    """({price: amount}, step, stable) for every level of the newest chart column; ({}, None, None, "", None) on failure; the last item is the (lowest, highest) row label seen."""
    found: dict = {}
    seen: set = set()
    vp = page.viewport_size or {"width": 1440, "height": 900}
    try:
        height, stable = await _fit_height(page, vp["width"], vp["height"])
        await _set_chart_height(page, height, vp["width"], vp["height"])
        box, x = await _locate_column(page)
        if box is None:
            log.warning("liquidation: the chart hover box did not appear")
            return {}, None, None, "", None
        step = _amount(await page.evaluate(_STEP_JS) or "")
        info = await page.evaluate(_COL_JS)
        col_time = info["time"] if info and info.get("latest") else ""
        if info and not info.get("latest"):
            log.warning("liquidation: could not hover the newest column (read %s)", info.get("time"))
            col_time = ""
        async def sweep(y: float) -> None:
            while y < box["y"] + box["height"]:
                await page.mouse.move(x, y)
                await page.wait_for_timeout(30)
                for price_text, amount_text in await page.evaluate(_TIP_JS) or []:
                    price, amount = _amount(price_text), _amount(amount_text)
                    if price:
                        seen.add(price)
                    if price and amount:
                        found[price] = amount
                y += SWEEP_PX

        await sweep(box["y"] + 1)
        rows = sorted(seen)
        if step and any(b - a > step * 1.5 for a, b in zip(rows, rows[1:])):    # a row was skipped: scan again, offset
            log.info("liquidation: gap in the swept rows, scanning again")
            await sweep(box["y"] + 3)
        await page.mouse.move(0, 0)
    except Exception as ex:
        log.warning("liquidation chart read failed: %s: %s", type(ex).__name__, ex)
        return {}, None, None, "", None
    finally:
        try:
            await _set_chart_height(page, 0, vp["width"], vp["height"])
        except Exception:
            pass
    rows = sorted(seen)
    if not step:
        step = min((b - a for a, b in zip(rows, rows[1:]) if b - a > 0), default=None)
    return found, step, stable, col_time, ((min(rows), max(rows)) if rows else None)


def _label_is_center(chart: dict, panel: list, step, stable) -> bool:
    """Hover labels are bin CENTERS only when one hover row = one bin, which is proven only when a taller
    chart did not shrink the step any more. (Panel prices are not on the chart's grid, so they prove nothing.)"""
    if not stable:
        log.warning("liquidation: could not get single-bin rows; zone edges are approximate (2-bin groups)")
    return bool(stable)


def _merge_chart(data: dict, chart: dict, step=None, stable=None, col_time: str = "", rows=None) -> None:
    """Chart rows -> data. The panel's amounts are more precise, so they win where the rows coincide."""
    if step:
        data["step"] = step
    data["col_time"] = col_time
    data["full"] = bool(chart) and bool(data.get("price")) and bool(step)
    if not data["full"]:
        return
    ref = data["price"]
    panel = data["shorts"] + data["longs"]
    center = _label_is_center(chart, panel, step, stable)
    data["center"] = center
    if rows:                                       # the price range the chart covers (outer row edges)
        data["span"] = (rows[0] - step / 2, rows[1] + step / 2) if center else (rows[0], rows[1] + step)
    log.info("liquidation: %d rows, step %.4g, labels are %s", len(chart), step, "centers" if center else "lower edges")
    # The panel's prices are NOT on the chart's row grid (they drift by up to half a row), so panel levels
    # are never added as rows - that would fill the empty rows. They only refine the amount of a chart row
    # when their (rounded) amount matches it.
    levels = []
    for price, amount in chart.items():
        hit = next((x for x in panel if abs(price - x["price"]) < step
                    and abs(x["amount"] - amount) <= 0.05 * max(x["amount"], amount)), None)
        levels.append({"price": price, "pct": (price / ref - 1) * 100, "amount": hit["amount"] if hit else amount})
    data["shorts"] = [x for x in levels if x["pct"] > 0]
    data["longs"] = [x for x in levels if x["pct"] < 0]


async def _render_page(coin: str, rng: str = DEFAULT_RANGE, on_step=None) -> tuple:
    try:
        import playwright.async_api
    except ImportError:
        raise LiqError("پکیج playwright نصب نیست. دستور نصب: pip install playwright && playwright install chromium")

    def step(p: int):
        if on_step:
            try:
                on_step(p)
            except Exception:
                pass

    login_tried = False
    for attempt in (0, 1, 2):
        ent = None
        try:
            step(10)
            ent = _pages.get(coin)
            fresh = ent is None or ent["page"].is_closed()
            if fresh:
                ent = await _open_page(coin, step)
            step(55)
            if ent["rng"] != rng:
                await _select_range(ent["page"], rng)
                ent["rng"] = rng
            elif not fresh:
                await _refresh(ent["page"])
            step(80)
            if await ent["page"].evaluate(_GATE_JS):
                raise NeedLogin(_NEED_LOGIN_MSG)
            html_ = await ent["page"].content()
            chart = await _read_chart(ent["page"])
            ent["ts"] = time.time()
            _schedule_idle()
            step(92)
            return html_, chart
        except NeedLogin:
            if ent is not None and coin in _pages:
                ent["rng"] = None
            if login_tried or not EMAIL:
                raise
            login_tried = True
            step(45)
            await _do_login()
            for k in list(_pages):
                await _drop(k)
            continue
        except LiqError:
            if ent is not None and coin in _pages:
                ent["rng"] = None
                try:
                    await ent["page"].keyboard.press("Escape")
                except Exception:
                    pass
            raise
        except Exception as ex:
            log.warning("liquidation render failed (attempt %d): %s: %s", attempt + 1, type(ex).__name__, ex)
            await _drop(coin)
            if attempt == 2:
                raise
            await _close_all()


def busy() -> bool:
    return _lock.locked()


def peek(coin: str, force: bool = False, rng: str = DEFAULT_RANGE):
    hit = _cache.get(((coin or "BTC").upper(), rng if rng in RANGES else DEFAULT_RANGE))
    if hit and time.time() - hit["ts"] < (FORCE_MIN_AGE if force else CACHE_TTL):
        return hit
    return None


async def get(coin: str, force: bool = False, rng: str = DEFAULT_RANGE, on_step=None) -> dict:
    coin = (coin or "BTC").upper()
    if coin not in COINS:
        raise LiqError("نماد پشتیبانی نمی‌شود.")
    if rng not in RANGES:
        rng = DEFAULT_RANGE
    key = (coin, rng)
    now = time.time()
    hit = _cache.get(key)
    if hit and now - hit["ts"] < (FORCE_MIN_AGE if force else CACHE_TTL):
        return hit
    async with _lock:
        hit = _cache.get(key)
        if hit and time.time() - hit["ts"] < (FORCE_MIN_AGE if force else CACHE_TTL):
            return hit
        try:
            if on_step:
                on_step(5)
            page_html, (chart, step, stable, col_time, rows) = await _render_page(coin, rng, on_step)
            data = parse_page(page_html)
            _merge_chart(data, chart, step, stable, col_time, rows)
        except LiqError:
            raise
        except Exception as ex:
            log.warning("liquidation fetch failed: %s: %s", type(ex).__name__, ex)
            if hit and time.time() - hit["ts"] < STALE_MAX_AGE:
                return dict(hit, stale=True)
            raise LiqError("دریافت دیتا از CoinGlass ناموفق بود.")
        data["coin"] = coin
        data["range"] = rng
        data["ts"] = time.time()
        _cache[key] = data
        return data


def fmt_amt(v) -> str:
    if v is None:
        return "—"
    for lim, suf in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if abs(v) >= lim:
            return f"{v / lim:.1f}{suf}"
    return f"{v:.0f}"


def fmt_price(v) -> str:
    if v is None:
        return "—"
    return f"{v:,.0f}" if v >= 100 else f"{v:,.4f}".rstrip("0").rstrip(".")


def _zones(levels: list, step: float, center: bool = True) -> list:
    """Chart rows -> zones. Only touching rows with the same amount share a zone, so a 6.8M row and a
    16M row stay separate and every empty row stays empty."""
    out, cur = [], []
    for lv in sorted(levels, key=lambda x: x["price"]):
        prev = cur[-1] if cur else None
        if prev and (lv["price"] - prev["price"] > step * 1.5
                     or abs(lv["amount"] - prev["amount"]) > 0.03 * max(lv["amount"], prev["amount"])):
            out.append(cur)
            cur = []
        cur.append(lv)
    if cur:
        out.append(cur)
    off = step / 2 if center else 0               # center label -> row's lower edge
    u = 1 if step >= 2 else 0
    return [{"lo": z[0]["price"] - off, "hi": z[-1]["price"] - off + step - u,
             "mid": (z[0]["price"] + z[-1]["price"]) / 2 if center else (z[0]["price"] + z[-1]["price"] + step) / 2,
             "amount": sum(x["amount"] for x in z), "n": len(z)} for z in out]


def _span(lo: float, hi: float, rev: bool = False) -> str:
    """Above the price a range reads low–high; below the price it reads high–low (walking away from the price)."""
    a, b = (hi, lo) if rev else (lo, hi)
    return f"{fmt_price(a)} – {fmt_price(b)}"


def _block(zones: list, mark: str, price, step: float, mx: float, best, above: bool) -> str:
    """One side as its own code block: zones and the empty gaps between them, highest price first."""
    u = 1 if step >= 2 else 0
    zs = sorted(zones, key=lambda z: -z["lo"])
    items = []                                   # (kind, lo, hi, zone)
    if not above and price and zs:               # empty space between the price and the nearest zone below
        if price - zs[0]["hi"] > step * 0.5:
            items.append(("gap", zs[0]["hi"] + u, price, None))
    for i, z in enumerate(zs):
        items.append(("zone", z["lo"], z["hi"], z))
        nxt = zs[i + 1] if i + 1 < len(zs) else None
        if nxt and z["lo"] - nxt["hi"] > step * 0.5:
            items.append(("gap", nxt["hi"] + u, z["lo"] - u, None))
    if above and price and zs:                   # empty space between the nearest zone above and the price
        if zs[-1]["lo"] - price > step * 0.5:
            items.append(("gap", price, zs[-1]["lo"] - u, None))
    w = max(len(_span(lo, hi, not above)) for _, lo, hi, _ in items)
    lines = [f"  {'RANGE':<{w}} {'MID':>7} {'DIST':>7} {'POWER':>6}", "─" * (w + 32)]
    tail, i = {}, 0                              # a run of touching zones gets a bracket and its total liquidity
    while i < len(items):
        j = i
        while j < len(items) and items[j][0] == "zone":
            j += 1
        if j - i >= 2:
            tot = fmt_amt(sum(it[3]["amount"] for it in items[i:j]))
            mid = i + (j - i - 1) // 2 if j - i > 2 else j - 1
            for k in range(i, j):
                mark_ = "┐" if k == i else "┘" if k == j - 1 else "│"
                cnt = f"| {j - i}" if j - i >= 3 else ""     # 3 or more touching zones: add how many
                tail[k] = mark_ + (f" {tot}{cnt}" if k == mid else "")
        i = max(j, i + 1)
    for idx, (kind, lo, hi, z) in enumerate(items):
        rng = _span(lo, hi, not above)
        if kind == "gap":
            lines.append(f"  {rng:<{w}} " + "~ ~ ~ ~ empty ~ ~ ~ ~")    # 21 chars, stays inside the MID + DIST + POWER columns (22)
            continue
        edge = z["lo"] if above else z["hi"]
        dist = f"{(edge / price - 1) * 100:+.2f}%" if price else ""
        lines.append(f"{mark} {rng:<{w}} {fmt_price(z['mid']):>7} {dist:>7} {fmt_amt(z['amount']):>6}" + (f" {tail[idx]}" if idx in tail else "") + (" ★" if z is best else ""))
    return "<pre>" + html.escape("\n".join(lines)) + "</pre>"


def _rebase(levels: list, price: float, above: bool) -> list:
    """Distances from the live price; levels the price has already crossed are dropped."""
    return [dict(x, pct=(x["price"] / price - 1) * 100) for x in levels
            if (x["price"] > price if above else x["price"] < price)]


def _top(levels: list) -> list:
    if MAX_DIST > 0:
        levels = [x for x in levels if abs(x["pct"]) <= MAX_DIST]
    return sorted(levels, key=lambda x: -x["amount"])[:TOP_N]


def _render(d: dict, live_price: float, n_zones: int) -> str:
    """live_price: the bot's own market price; without it the price implied by the page is shown."""
    shorts, longs = d["shorts"], d["longs"]
    if live_price:
        shorts, longs = _rebase(shorts, live_price, True), _rebase(longs, live_price, False)
    o = d.get("overview", {})
    ref = live_price or d.get("price")
    step = d.get("step") or o.get("step") or ((ref or 100) * 0.001)
    center = d.get("center", True)
    shorts = sorted(_zones(shorts, step, center), key=lambda z: z["lo"])[:n_zones]       # nearest zones to the price
    longs = sorted(_zones(longs, step, center), key=lambda z: -z["hi"])[:n_zones]
    if MAX_DIST > 0 and ref:
        shorts = [z for z in shorts if (z["lo"] / ref - 1) * 100 <= MAX_DIST]
        longs = [z for z in longs if (1 - z["hi"] / ref) * 100 <= MAX_DIST]
    allv = shorts + longs
    mx = max((z["amount"] for z in allv), default=0)
    best = max(allv, key=lambda z: z["amount"]) if allv else None
    pair = d.get("pair") or pair_label(d["coin"])
    t = [f"◆ <b>لیکوئیدیشن {html.escape(pair)}</b>"]
    if d.get("exchange"):
        t[0] += f" · {html.escape(d['exchange'])}"
    rl = f"◷ Range: <b>{RANGES.get(d.get('range'), RANGES[DEFAULT_RANGE])}</b>"
    if d.get("model"):
        rl += f" · Model {d['model']}"
    if d.get("span"):
        rl += f" | {fmt_price(d['span'][0])} ⇨ {fmt_price(d['span'][1])}"
    t.append(rl)
    if shorts:
        t.append("\n" + _block(shorts, "▲", ref, step, mx, best, True))
    if live_price:
        t.append(f"◉ قیمت جاری: <b>{fmt_price(live_price)}</b>" + (f" | {d['col_time']}" if d.get("col_time") else ""))
    elif d.get("price"):
        t.append(f"◉ قیمت جاری: <b>≈ {fmt_price(d['price'])}</b>" + (f" | {d['col_time']}" if d.get("col_time") else ""))
    t.append(SPLIT)                              # where the message is cut in two when it is too long
    if longs:
        t.append(_block(longs, "▼", ref, step, mx, best, False))
    s = []
    if o.get("longs_share") is not None and o.get("shorts_share") is not None:
        s.append(f"◷ <b>Open</b>  ▼ Longs {fmt_amt(o.get('longs'))} ({o['longs_share']:.0f}%)"
                 f"  ▲ Shorts {fmt_amt(o.get('shorts'))} ({o['shorts_share']:.0f}%)")
    if o.get("liq24") is not None:
        s.append(f"⚡ <b>Liquidated 24h</b>  ▼ ${fmt_amt(o.get('liq24_longs'))}  ▲ ${fmt_amt(o.get('liq24_shorts'))}")
    if s:
        t.append("\n".join(s))
    warn = []
    if d.get("full") is False:
        warn.append("△ نمودار خوانده نشد؛ فقط سطح‌های اصلی پنل نمایش داده شده.")
    if d.get("stale"):
        warn.append("△ دریافت جدید ناموفق بود؛ این نتیجه‌ی قبلی است.")
    if warn:
        t.append("<i>" + " ".join(warn) + "</i>")
    return "\n".join(t)


SPLIT = "\f"


def render(d: dict, live_price: float = None) -> str:
    """Telegram allows 4096 characters. When everything does not fit in one message it is split in two
    (shorts + price | longs + summary), separated by SPLIT, so no zone has to be dropped. Only if even one
    half is too long are the zones farthest from the price dropped."""
    n = TOP_N
    text = _render(d, live_price, n)
    while n > 2 and any(len(x) > 3900 for x in text.split("\n" + SPLIT + "\n")):
        n -= 2
        text = _render(d, live_price, n)
    if len(text.replace(SPLIT, "")) <= 3900:
        return text.replace("\n" + SPLIT + "\n", "\n")
    return text
