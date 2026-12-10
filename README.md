# magical_org – Telegram Signal Poster

A Telegram bot with an inline admin panel for publishing trading signals. Send a signal to the bot, and the bot posts it to your channel, tracks the live price, and replies in the channel at every stage of the trade. No user account or session is needed: just make the bot an admin of your channel.

## Quick Install

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/Mahersaber2024/magical_org/main/magical_org.sh)
```

The installer installs the bot in `/opt/magical_org` and opens a menu. Select `1) Install`. The installer will:

1. Install system dependencies such as Python 3.10+ and `python3-venv`.
2. Download the repository to `/opt/magical_org`.
3. Create a Python virtual environment and install the packages from `requirements.txt` (plus Chromium for the liquidation page).
4. Ask for the bot token, admin IDs, timezone and (optional) your CoinGlass login, then write them to `.env`.
5. **Install and configure PostgreSQL by itself**: no questions. It creates the role `magical` and the database `magical_org` with a random password and writes `DATABASE_URL` to `.env`.
6. Connect to the database, create the tables and print a short report (`python store.py check`). The service is only started when this works.
7. Create and start the `magical_org` systemd service.

Without a terminal (automation) pass the answers as variables; anything optional is skipped:

```bash
BOT_TOKEN=123456:ABC ADMIN_IDS=12345 bash magical_org.sh install
```

To use an existing or managed PostgreSQL instead of installing one locally:

```bash
DATABASE_URL=postgresql://user:pass@host:5432/db bash magical_org.sh install
```

The systemd service runs the bot from `/opt/magical_org`.

After installation, verify that the service is running:

```bash
systemctl status magical_org
```

> The installer must run as `root` on a Linux server with `systemd` (Debian / Ubuntu are fully automatic; RHEL-like systems with `dnf` work for PostgreSQL and Python, but Chromium for the heatmap may need a manual install). The repository must be public and `magical_org.sh` must be in the root of the `main` branch.

## Installation Path

The default installation path is:

```text
/opt/magical_org
```

Project files, the Python virtual environment and `.env` are stored in this directory. The data lives in PostgreSQL (see below).

## Manual Installation

```bash
sudo apt-get update
sudo apt-get install -y python3 python3-venv python3-pip

git clone https://github.com/Mahersaber2024/magical_org.git
cd magical_org

python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt

# PostgreSQL 13+ must be running, with an empty UTF8 database and a role that owns it (the installer does this for you):
#   sudo -u postgres createuser magical -P && sudo -u postgres createdb -O magical -E UTF8 magical_org
# The bot creates / upgrades its own tables on start.

cat > .env <<'ENV'
BOT_TOKEN=123456:ABC-your-bot-token
ADMIN_IDS=12345,67890
TIMEZONE=Asia/Tehran
DATABASE_URL=postgresql://magical:change-me@127.0.0.1:5432/magical_org
ENV

python3 store.py check      # optional: tests the connection and creates the tables
python3 magical_org.py
```

## Configuration

`.env` is created by the installer. To change the token or the admins later, use `6) Change token / admins` in the installer menu, or edit the file and restart the service.

| Key | Description | Default |
| --- | --- | --- |
| `BOT_TOKEN` | Bot token from [@BotFather](https://t.me/BotFather) | – |
| `ADMIN_IDS` | Owner Telegram user IDs, comma separated | – |
| `TIMEZONE` | Timezone for the Jalali date shown in posts | `Asia/Tehran` |
| `DATABASE_URL` | PostgreSQL connection URL: `postgresql://user:password@host:5432/dbname` (libpq `PG*` variables also work when empty) | – |
| `DB_SYNC` | `1` = write to PostgreSQL inside every save (slower; default is a background writer) | off |
| `COINGLASS_EMAIL` / `COINGLASS_PASSWORD` | CoinGlass login, needed by the liquidity heatmap of the auto-trading strategy | – |
| `COINGLASS_PROXY` | Optional proxy for the liquidation page, e.g. `http://user:pass@host:port` | – |

## Service Management

```bash
systemctl start magical_org
systemctl stop magical_org
systemctl restart magical_org
systemctl status magical_org
```

View logs:

```bash
journalctl -u magical_org -f
```

The installer script offers the same actions:

```bash
bash /opt/magical_org/magical_org.sh restart
bash /opt/magical_org/magical_org.sh status     # service + database report
bash /opt/magical_org/magical_org.sh logs
bash /opt/magical_org/magical_org.sh dburl postgresql://user:pass@host:5432/db   # switch database (empty = local automatic)
```

Changing the token / admins from the menu keeps every other key in `.env` (CoinGlass login, `DB_SYNC`, tuning values).

## Update

Run the installer again and select `2) Update`, or:

```bash
bash /opt/magical_org/magical_org.sh update
```

Updating keeps your `.env` and the PostgreSQL database, reinstalls the Python packages and checks the database before restarting. An install that still uses `data.db` gets PostgreSQL set up automatically on the first update; the old SQLite data is not imported.

## Uninstall

Run the installer and select `7) Uninstall`, or:

```bash
bash /opt/magical_org/magical_org.sh uninstall
```

You can choose whether to delete only the service or everything in `/opt/magical_org` (including `.env`). The PostgreSQL database itself is never dropped by the installer.

## Price Sources

Admin panel → `◈ منابع قیمت` (owners only). Live prices come from Binance Spot / Binance Futures / Bybit Linear / Bybit Spot. Each source can be switched on or off (at least one must stay on), sources are tried in the listed order, and the page shows the last price, latency, success/failure counts and the source currently in use. `⟲ تست زنده` queries all sources at once and shows each price with its deviation from the median. The on/off state is stored in the database; the statistics are in memory only. Chart candles (`chart.py`) always use Binance klines and are not affected by these switches.

## Bot Commands

- `/menu` – Same as `/start`.
- `/start` – Open the admin panel. A «منو» button appears on Telegram's keyboard; tap it any time to open the main menu.
- `/help` – Show help.

All other operations are available through the inline menu.

## Admin Panel

The main menu has these buttons:

| Button | What it does |
| --- | --- |
| 📋 Active Trades | Live list with current price and R, cancel pending or close open trades |
| 📈 Stats | Total R, win rate, best/worst trade, per-channel results |
| 📊 Report Post | Post a performance summary of closed trades to a channel |
| 📺 Channels | Add, test (bot admin/post permission) or remove channels |
| ⚙️ Settings | Reward steps, break-even rule, price check interval, auto report |
| 🛡 Admin Panel | Manage admins, system status, backup, purge history, restart |
| ❓ Help | Usage guide |

Destructive actions (delete, cancel, close, restart) ask for confirmation.

### Admin roles

- **Owners** are the IDs in `ADMIN_IDS` of `.env`. They can add or remove admins, download backups, purge history and restart the bot.
- **Admins** are added from the bot (🛡 Admin Panel → 👥 Admins → ➕). They can use the bot but cannot manage other admins.
- Anyone else who sends `/start` sees their own Telegram ID, which they can give to an owner.

## Usage

1. Send `/start`.
2. Add the bot to your channel as an **administrator** with permission to post messages.
3. **Channels → Add channel**: send the channel `@username`, `-100…` ID or `t.me` link. The bot checks that it can post there.
4. Send a signal:

```text
btc
Int81000
Tp87000
Sl80000
Cancel84000
RiskFree83000
```

`Cancel` is optional (leave it empty or drop the line to disable). It must sit on the far side of the market from Entry, otherwise the bot rejects the signal.

`RiskFree` is optional too (leave it empty or drop the line to disable). It must sit between Entry and TP (LONG: Entry < RiskFree < TP, SHORT: TP < RiskFree < Entry). When an open position reaches it, the stop moves to Entry and the bot replies **Risk-free🌱 · Price reached RiskFree …**. Edit it from the trade list (pending or open, until it fires); `RiskFree0` removes it.

5. A preview appears (Risk/Reward is calculated automatically). Choose the channel and the signal is posted.

## Trade Lifecycle

- 🟡 **Pending** is posted.
- Price reaches Entry → **Position Opened** (reply to the Pending post).
- Cancel from Active Trades → **Pending Order Cancelled** (reply to the same post).
- Price passes the signal's `Cancel` level before Entry is hit → **Cancelled · Price passed Cancel …** (reply to the Pending post; a waiting signal that was never posted is dropped silently). Edit it from the trade list like Int/Tp/Sl, `Cancel0` removes it.
- Open position reaches the signal's `RiskFree` level → **Risk-free🌱** (SL moved to Entry; a later return to Entry closes at 0R).
- Price reaches a reward step (configurable) → **Reward 1R reached — In Profit**.
- Price reaches TP or SL → result post with the final R.
- **Report Post** → summary with each trade result, total R, win rate and collected rewards.

## Database

Channels, open positions, trade history, admins and settings are stored in **PostgreSQL**. The installer can set up a local server for you (role `magical`, database `magical_org`, random password in `.env`) or take the URL of an existing / managed server. Nothing is lost when the bot restarts, crashes or is updated.

How it works: the bot keeps its state in memory and queues only the changed rows for one background writer (one transaction per change), so the bot never waits for the database. The writer reconnects by itself and retries, so a database restart loses nothing. Trades have typed, indexed columns (status, pair, side, times) next to a JSONB copy of the full object; tables are created and upgraded automatically (`schema_info`). The admin status page shows the database size, ping and write queue.

## Auto Report

**Settings → 📅 Auto Report** posts a daily report to every channel at a time you choose (in `TIMEZONE`):

- **Time**: pick a preset or send any `HH:MM`.
- **Condition**: *Always* (whenever trades were closed that day) or *Profitable days only* (skipped when the day's total R is not positive).
- If the bot was offline at the scheduled time, the report is sent shortly after it starts.

## Automatic Database Backup

**Admin Panel → ▦ Backup and Restore → 🔔 Automatic Backup** sends a consistent backup file (`.json.gz`) to every owner in their private chat with the bot. Choose an interval from **1 to 90 days**; the first backup is sent shortly after enabling it, and later backups follow the configured interval. The feature stores its schedule in the database and resumes automatically after restarts.

## Liquidation Heatmap

The **🔥 لیکوئیدیشن** button on the main menu opens CoinGlass's [Liquidation Heatmap](https://www.coinglass.com/LiquidationHeatMap/BTC) page in a headless Chromium (Playwright), reads the *Key liquidation levels* panel and *Market overview* card, and lists the 8 strongest levels above the price (short liquidations) and 8 below it (long liquidations) with distance from price, size and a bar, plus totals and the 24h liquidations. Switch the coin with the buttons (BTC, ETH, SOL, XRP, BNB, DOGE) and the CoinGlass *Range* with the second button group (12H, 24H, 48H, 3D, 1W, 2W, 1M, 3M, 6M, 1Y, 2Y; default 24H); results are cached for 60 seconds.

No API key is needed, but the first install downloads Chromium (`playwright install --with-deps chromium`, done by the installer). The values are CoinGlass's model estimates, not dollar amounts. If CoinGlass blocks the server IP (Cloudflare), set `COINGLASS_PROXY` in `.env`. The page is read by CSS class prefixes (`Rail_*`); if CoinGlass redesigns the page, only `parse_page()` in `liquidation.py` needs updating.

## Live Price

Prices come from the public Binance API with a Bybit fallback. No personal API key is needed. Touch detection is as accurate as the check interval (default 5 seconds); a very short wick between two checks may not be seen.

## Project Structure

```text
store.py          PostgreSQL storage (schema, background writer, backup / restore; `python store.py check`)
magical_org.py    Config (.env), menus/handlers, price monitor, auto report
liquidation.py    CoinGlass liquidation heatmap reader (Playwright + HTML parsing) and message text
trading.py        Signal parser, live price, Jalali date and number formatting, channel post templates
magical_org.sh    Install / update / uninstall menu
```

## Security

Never commit `.env` (it holds the bot token) or database credentials to GitHub. The backup button exports a consistent `.json.gz` copy of the database only.

## Auto-trading: Strategy 1 (liquidity-gap continuation)

Auto-trading button on the main menu (bot owner only). The bot opens the trades by itself and posts them in its
**own channel**, separate from the channel your manual signals go to.

* The range is the **empty space between two liquidity clusters** of the CoinGlass heatmap around price
  (not the daily candle): top of the lower cluster = 0%, bottom of the upper cluster = 100%.
  Levels: 0 / 20 / 33 / 50 / 66 / 80 / 100 %.
* The empty space must lie **inside the previous daily candle's High / Low**. If today's price has already touched
  that High or Low, the day is finished: no signal (the test button says so).
* Trades can only be opened inside the window (default `15:30-18:30` Asia/Tehran). A pending order that is not
  filled by the end of the window is cancelled.
* Price above 50% → LONG: price touches 80% → pending buy limit at 66%, SL at 33%, TP = end of the upper
  liquidity cluster.
* Price below 50% → SHORT: price touches 20% → pending sell limit at 33%, SL at 66%, TP = end of the lower
  liquidity cluster.
* The touch of 80% / 20% is the trigger: the order is posted at once and waits for the pullback. If price has
  already pulled back through the entry, the entry is missed and nothing is posted.
* TP is the end of the opposite liquidity cluster, but if that lies beyond the previous daily candle's High (long) /
  Low (short), TP = that High / Low. Both are drawn on the chart (PDH / PDL); they are not the 0% / 100% levels.
* Without heatmap data (no CoinGlass login, unsupported coin, error) there is no
  range, so there is no signal; the test button shows the reason.
* One trade per pair per day. The channel posts carry a chart image with the levels and the liquidity.
* **Status screen** (auto-trading panel): every pair is sorted into *✓ today's trade* (order type, the time the pending was
  set, price then and now, live R once open), *● tradable* (price inside the range with a bar, the level it is waiting for and
  the distance to it, Entry / SL / TP, how old the liquidity is) and *✕ not tradable* (with the reason: single liquidity on
  both sides, no empty space inside yesterday's High / Low, day already finished, no heatmap).
* **Liquidity refresh** (`⟳ آپدیت نقدینگی` button, 30 s – 60 min, default 5 min): how often the CoinGlass heatmap is read. A
  separate job does the reading (outside the trade window at most every 15 min); the signal check runs every 15 s on live
  price and the last heatmap only, so a slow CoinGlass page never delays a signal. If a refresh fails the last good
  heatmap stays in use for 30 min.
* `🔍 تست همین الان` shows levels, direction and state for each pair without posting anything.

Optional `.env` tuning: `ST1_GAP_STEPS` (empty heatmap rows that split two clusters, default 3),
`ST1_MIN_FRAC` (rows weaker than this share of the strongest row are ignored, default 0.08),
`ST1_TP` (`far` = far end of the cluster, default; `edge` = its near side, i.e. the 100% / 0% level),
`ST1_LIQ_TIMEOUT` (seconds to wait for one CoinGlass page), `ST1_LIQ_STALE` (seconds the last good heatmap stays in use when a refresh fails, default 1800).
The heatmap needs the CoinGlass login (see `COINGLASS_EMAIL` / `COINGLASS_PASSWORD`).
