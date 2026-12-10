"""store.py: PostgreSQL storage for magical_org.

The bot keeps its whole state in memory (fast reads, see magical_org.py) and calls save() after every
change. save() works out which rows changed and hands them to this module, which writes them to
PostgreSQL from ONE background thread:

  * the event loop never waits for the network: save() only puts the changed rows on a queue;
  * everything one save() produced is written in ONE transaction (all or nothing);
  * the writer reconnects by itself and keeps retrying with back-off, so a database restart or a short
    network break loses nothing; a row Postgres rejects is logged and skipped, it never blocks the queue;
  * flush() waits until everything queued is on disk (used on shutdown and before a backup).

Set DB_SYNC=1 to write inside save() instead (slower, but the row is on disk when save() returns).

Tables: typed, indexed columns for what is queried (status, pair, side, times) + a JSONB `data` column
with the complete object, so the bot's in-memory model stays unchanged.

Configuration (.env):  DATABASE_URL=postgresql://user:password@host:5432/dbname
(libpq variables PGHOST / PGUSER / PGPASSWORD / PGDATABASE work too when DATABASE_URL is empty).
"""
import gzip
import json
import logging
import os
import queue
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import psycopg

log = logging.getLogger("store")



def _url() -> str:
    """Read lazily: magical_org.py calls load_dotenv() after its imports."""
    return os.getenv("DATABASE_URL", "").strip()


def _sync() -> bool:
    return os.getenv("DB_SYNC", "").strip().lower() in ("1", "true", "yes")


HEARTBEAT = 30.0          # seconds: the idle writer pings the database and refreshes info()
BACKUP_FORMAT = "magical_org-backup"
BACKUP_VERSION = 2
ADVISORY_KEY = 727001     # one installer/bot at a time runs the migrations

# ---------------------------------------------------------------- schema
_MIGRATIONS = [
    (1, """
CREATE TABLE IF NOT EXISTS kv (
    key         text PRIMARY KEY,
    value       jsonb NOT NULL,
    updated_at  timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS admins (
    user_id     bigint PRIMARY KEY,
    added_at    timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS channels (
    key         text PRIMARY KEY,
    pos         integer NOT NULL,
    data        jsonb NOT NULL
);
CREATE TABLE IF NOT EXISTS trades (
    id          bigint PRIMARY KEY,
    channel     text,
    pair        text,
    side        text,
    status      text NOT NULL,
    auto        text,
    created_at  timestamptz,
    opened_at   timestamptz,
    closed_at   timestamptz,
    data        jsonb NOT NULL,
    updated_at  timestamptz NOT NULL DEFAULT now()
);
-- the bot reads the live trades all the time: a tiny partial index keeps that instant
CREATE INDEX IF NOT EXISTS trades_active_idx  ON trades (id) WHERE status IN ('waiting', 'pending', 'open');
CREATE INDEX IF NOT EXISTS trades_channel_idx ON trades (channel, status);
CREATE INDEX IF NOT EXISTS trades_pair_idx    ON trades (pair, created_at DESC);
CREATE INDEX IF NOT EXISTS trades_closed_idx  ON trades (closed_at DESC) WHERE closed_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS trades_auto_idx    ON trades (created_at DESC) WHERE auto IS NOT NULL;
"""),
]


# ---------------------------------------------------------------- helpers
def _ts(v):
    """ISO string -> aware datetime (naive = UTC); None when empty or unreadable."""
    if not v:
        return None
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _json(s: str) -> str:
    """JSON text Postgres accepts: NaN / Infinity (valid for Python, invalid for jsonb) become null."""
    if "NaN" in s or "Infinity" in s:
        return json.dumps(json.loads(s, parse_constant=lambda c: None), ensure_ascii=False,
                          sort_keys=True, separators=(",", ":"))
    return s


def _connect(autocommit: bool = True) -> "psycopg.Connection":
    return psycopg.connect(_url(), autocommit=autocommit, connect_timeout=10,
                           application_name="magical_org")


# ---------------------------------------------------------------- operations (built by magical_org.save())
def op_kv(key: str, json_text: str):
    return ("INSERT INTO kv(key, value, updated_at) VALUES (%s, %s::jsonb, now()) "
            "ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = now()",
            (key, _json(json_text)))


def op_admin_add(uid: int):
    return ("INSERT INTO admins(user_id) VALUES (%s) ON CONFLICT DO NOTHING", (uid,))


def op_admin_del(uid: int):
    return ("DELETE FROM admins WHERE user_id = %s", (uid,))


def op_channel_upsert(key: str, pos: int, json_text: str):
    return ("INSERT INTO channels(key, pos, data) VALUES (%s, %s, %s::jsonb) "
            "ON CONFLICT (key) DO UPDATE SET pos = excluded.pos, data = excluded.data",
            (key, pos, _json(json_text)))


def op_channel_del(key: str):
    return ("DELETE FROM channels WHERE key = %s", (key,))


def op_trade_upsert(t: dict, json_text: str):
    return ("INSERT INTO trades(id, channel, pair, side, status, auto, created_at, opened_at, closed_at, data, updated_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, now()) "
            "ON CONFLICT (id) DO UPDATE SET channel = excluded.channel, pair = excluded.pair, side = excluded.side, "
            "status = excluded.status, auto = excluded.auto, created_at = excluded.created_at, "
            "opened_at = excluded.opened_at, closed_at = excluded.closed_at, data = excluded.data, updated_at = now()",
            (t["id"], t.get("channel"), t.get("pair"), t.get("side"), t.get("status") or "pending", t.get("auto"),
             _ts(t.get("created_at")), _ts(t.get("opened_at")), _ts(t.get("closed_at")), _json(json_text)))


def op_trade_del(tid: int):
    return ("DELETE FROM trades WHERE id = %s", (tid,))


# ---------------------------------------------------------------- the writer
class _Writer(threading.Thread):
    def __init__(self):
        super().__init__(name="pg-writer", daemon=True)
        self.q = queue.Queue()
        self.lock = threading.RLock()       # one user of the writer connection at a time
        self.conn = None
        self.closing = False
        self.info = {"ok": False, "ping_ms": None, "size": None, "queued": 0, "error": "", "last_write": 0.0,
                     "version": ""}

    # -- connection
    def _ready(self):
        if self.conn is None or self.conn.closed:
            self.conn = _connect()
        return self.conn

    def _drop(self):
        try:
            if self.conn is not None:
                self.conn.close()
        except Exception:
            pass
        self.conn = None

    # -- writing
    def write(self, groups: list):
        """Write each group (a list of ops) in ONE transaction per call. Retries on connection errors."""
        attempt = 0
        while True:
            try:
                with self.lock:
                    conn = self._ready()
                    with conn.transaction():
                        cur = conn.cursor()
                        for ops in groups:
                            for sql, params in ops:
                                cur.execute(sql, params)
                self.info.update(ok=True, error="", last_write=time.time())
                return
            except (psycopg.OperationalError, psycopg.InterfaceError) as ex:
                self.info.update(ok=False, error=str(ex)[:200])
                self._drop()
                attempt += 1
                if self.closing and attempt > 4:
                    log.error("store: shutting down with %d unsaved group(s): %s", len(groups), ex)
                    return
                if attempt in (1, 5) or attempt % 20 == 0:
                    log.warning("store: database unavailable (%s); retrying", str(ex)[:120])
                time.sleep(min(30.0, 0.5 * 2 ** min(attempt, 7)))
            except psycopg.Error:
                log.exception("store: a write was rejected; saving the groups one by one")
                self._write_each(groups)
                return

    def _write_each(self, groups: list):
        """A group Postgres rejects is skipped (logged), the others are still saved."""
        for ops in groups:
            try:
                with self.lock:
                    with self._ready().transaction():
                        cur = self._ready().cursor()
                        for sql, params in ops:
                            cur.execute(sql, params)
            except psycopg.Error:
                log.exception("store: dropped a rejected write (%d op(s))", len(ops))
                try:
                    with open(Path(__file__).with_name("failed_writes.log"), "a", encoding="utf-8") as f:
                        f.write(json.dumps([[s, [str(x) for x in p]] for s, p in ops], ensure_ascii=False) + "\n")
                except OSError:
                    pass

    def _heartbeat(self):
        try:
            with self.lock:
                t0 = time.perf_counter()
                row = self._ready().execute(
                    "SELECT pg_database_size(current_database()), current_setting('server_version')").fetchone()
                self.info.update(ok=True, error="", ping_ms=(time.perf_counter() - t0) * 1000,
                                 size=int(row[0]), version=str(row[1]))
        except psycopg.Error as ex:
            self.info.update(ok=False, error=str(ex)[:200])
            self._drop()

    def run(self):
        while True:
            try:
                item = self.q.get(timeout=HEARTBEAT)
            except queue.Empty:
                self._heartbeat()
                continue
            taken, stop = [item], item is None
            groups = [] if item is None else [item]
            while not stop and len(taken) < 200:   # coalesce what piled up while we were writing
                try:
                    nxt = self.q.get_nowait()
                except queue.Empty:
                    break
                taken.append(nxt)
                if nxt is None:
                    stop = True
                else:
                    groups.append(nxt)
            try:
                if groups:
                    self.write(groups)
            except Exception:
                log.exception("store: writer crashed on a batch")
            finally:
                for _ in taken:
                    self.q.task_done()
            self.info["queued"] = self.q.unfinished_tasks
            if stop:
                break
        self._drop()


_writer = None
_init_lock = threading.Lock()


def init():
    """Connect, create / upgrade the schema, start the writer. Safe to call twice."""
    global _writer
    with _init_lock:
        if _writer is not None:
            return
        try:
            conn = _connect()
        except psycopg.Error as ex:
            raise RuntimeError(
                "Cannot connect to PostgreSQL. Set DATABASE_URL in .env, e.g. "
                "postgresql://magical:password@127.0.0.1:5432/magical_org  (" + str(ex).strip()[:160] + ")") from ex
        try:
            conn.execute("SELECT pg_advisory_lock(%s)", (ADVISORY_KEY,))
            try:
                conn.execute("CREATE TABLE IF NOT EXISTS schema_info (version integer NOT NULL)")
                row = conn.execute("SELECT max(version) FROM schema_info").fetchone()
                have = row[0] or 0
                for ver, sql in _MIGRATIONS:
                    if ver > have:
                        with conn.transaction():
                            conn.execute(sql)
                            conn.execute("INSERT INTO schema_info(version) VALUES (%s)", (ver,))
            finally:
                conn.execute("SELECT pg_advisory_unlock(%s)", (ADVISORY_KEY,))
        finally:
            conn.close()
        w = _Writer()
        w.start()
        _writer = w
        w._heartbeat()


def submit(ops: list):
    """Queue (or, with DB_SYNC=1, write now) the rows one save() produced: one transaction."""
    if not ops:
        return
    init()
    if _sync():
        _writer.write([ops])
        return
    _writer.q.put(ops)
    _writer.info["queued"] = _writer.q.unfinished_tasks


def flush(timeout: float = 20.0) -> bool:
    """Wait until everything queued is written. False when the timeout passed first."""
    if _writer is None:
        return True
    end = time.time() + timeout
    while _writer.q.unfinished_tasks and time.time() < end:
        time.sleep(0.01)
    return not _writer.q.unfinished_tasks


def close():
    global _writer
    w = _writer
    if w is None:
        return
    w.closing = True
    w.q.put(None)
    w.join(timeout=20)
    _writer = None


def info() -> dict:
    """{ok, ping_ms, size (bytes), queued, error, version}: refreshed by the writer, never blocks."""
    if _writer is None:
        return {"ok": False, "ping_ms": None, "size": None, "queued": 0, "error": "not started", "version": ""}
    _writer.info["queued"] = _writer.q.unfinished_tasks
    return dict(_writer.info)


# ---------------------------------------------------------------- load / export / restore
def load() -> dict:
    """The complete state: {"kv": {key: value}, "admins": [...], "channels": [...], "trades": [...]}."""
    init()
    with _connect() as c:
        with c.transaction():
            kv = {k: v for k, v in c.execute("SELECT key, value FROM kv")}
            admins = [r[0] for r in c.execute("SELECT user_id FROM admins ORDER BY added_at, user_id")]
            channels = [r[0] for r in c.execute("SELECT data FROM channels ORDER BY pos")]
            trades = [r[0] for r in c.execute("SELECT data FROM trades ORDER BY id")]
    return {"kv": kv, "admins": admins, "channels": channels, "trades": trades}


def set_kv_now(key: str, value) -> None:
    """Write one kv row right now (used once, to mark the database as initialised)."""
    init()
    with _writer.lock:
        sql, params = op_kv(key, json.dumps(value))
        _writer._ready().execute(sql, params)


def export_to(path: Path) -> Path:
    """Consistent snapshot of every table as a gzip-compressed JSON file."""
    flush()
    data = load()
    payload = {"format": BACKUP_FORMAT, "version": BACKUP_VERSION,
               "created_at": datetime.now(timezone.utc).isoformat(), **data}
    with gzip.open(path, "wt", encoding="utf-8", compresslevel=6) as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
    return Path(path)


def read_backup(path: Path) -> dict:
    """Parse and validate a backup file. Raises ValueError when it is not a usable magical_org backup."""
    with open(path, "rb") as f:
        head = f.read(2)
    if head != b"\x1f\x8b":
        raise ValueError("این فایل بکاپ magical_org نیست (فرمت .json.gz لازم است).")
    try:
        with gzip.open(path, "rt", encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError) as ex:
        raise ValueError("فایل بکاپ خراب است.") from ex
    if not isinstance(d, dict) or d.get("format") != BACKUP_FORMAT:
        raise ValueError("این فایل بکاپ magical_org نیست.")
    if int(d.get("version") or 0) > BACKUP_VERSION:
        raise ValueError("این بکاپ از نسخه‌ی جدیدتری از بات است.")
    for k in ("kv", "admins", "channels", "trades"):
        if k not in d:
            raise ValueError("بکاپ ناقص است.")
    if not (d["kv"] or {}).get("initialized"):
        raise ValueError("بکاپ خالی یا ناقص است.")
    return d


def inspect(path: Path) -> dict:
    d = read_backup(path)
    st = {}
    for t in d["trades"]:
        st[t.get("status")] = st.get(t.get("status"), 0) + 1
    return {"channels": len(d["channels"]), "admins": len(d["admins"]), "trades": len(d["trades"]),
            "active": st.get("pending", 0) + st.get("open", 0)}


def restore_from(path: Path) -> None:
    """Replace every table with the backup, in one transaction (all or nothing)."""
    d = read_backup(path)
    init()
    flush()
    with _writer.lock:
        conn = _writer._ready()
        with conn.transaction():
            conn.execute("TRUNCATE kv, admins, channels, trades")
            for k, v in d["kv"].items():
                conn.execute(*op_kv(k, json.dumps(v, ensure_ascii=False)))
            for uid in d["admins"]:
                conn.execute(*op_admin_add(int(uid)))
            for i, ch in enumerate(d["channels"]):
                conn.execute(*op_channel_upsert(ch["key"], i, json.dumps(ch, ensure_ascii=False)))
            for t in d["trades"]:
                conn.execute(*op_trade_upsert(t, json.dumps(t, ensure_ascii=False)))


# ---------------------------------------------------------------- command line: python store.py check
def _cli(argv: list) -> int:
    """`python store.py check`: connect, create / upgrade the tables and print a short report (used by the installer)."""
    try:
        from dotenv import load_dotenv
        load_dotenv(Path(__file__).with_name(".env"))
    except ImportError:
        pass
    if (argv[0] if argv else "check") != "check":
        print("usage: python store.py check")
        return 2
    try:
        init()
        with _connect() as c:
            ver = c.execute("SHOW server_version").fetchone()[0]
            size = c.execute("SELECT pg_size_pretty(pg_database_size(current_database()))").fetchone()[0]
            name = c.execute("SELECT current_database()").fetchone()[0]
            counts = {t: c.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in ("channels", "trades", "admins")}
    except Exception as ex:
        print("FAIL: " + str(ex).strip()[:300])
        return 1
    print(f"OK: PostgreSQL {ver} · database {name} · {size} · "
          + " · ".join(f"{k}: {v}" for k, v in counts.items()))
    close()
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(_cli(sys.argv[1:]))
