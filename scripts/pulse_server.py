#!/usr/bin/env python3
"""pulse_server.py — first-party page counter for ilovemcars.com.

Counts page views for one personal site. It is deliberately the most boring
program in this repo: it accepts two POST shapes from a browser, folds them
into integer counters, and never keeps a row that describes a person.

WHY THIS IS A SEPARATE PROCESS
  8787 (owner API) and 8788 (guest transport) are ONE python process. This is
  an unauthenticated, browser-driven write path on the public internet. It
  gets its own process on 8791 so a bug here cannot reach the Access-gated
  owner API, the guest database, or anything else Ymir owns. It never imports
  ymir and never puts the repo on sys.path. Keep it that way.

WHAT IS NEVER STORED
  No IP address, no user-agent, no cookie, no full URL, no query string, no
  event log. The visitor hash is keyed BLAKE2 over a MASKED network block
  (/24 or /64) under a salt that lives only in this process's memory, is
  replaced every local day, and is never written anywhere. Yesterday's hashes
  are deleted and replaced by a single integer.

THE FAILURE MODE THAT MATTERS MOST
  http.server logs one access line per request by default. launchd sends that
  to data/pulse.log, which nothing rotates and nothing aggregates, and it
  would recreate exactly the event log this design refuses to keep.
  log_message() is a no-op below. No request-derived string is ever passed to
  print(), a logger, or a traceback. Do not "improve" the logging.

Contract, privacy statement and the reasoning behind every constant:
  docs/superpowers/specs (adeptti-site) — Piece 5.
"""

from __future__ import annotations

# 3.9-compatible on purpose: the launchd job runs Homebrew's python3.14 with
# -I, and /usr/bin/python3 (3.9.6) is the one-word fallback if Homebrew moves.
# No match statements, no runtime PEP-604 unions, no datetime.UTC.

import hashlib
import http.server
import ipaddress
import json
import os
import queue
import re
import secrets
import socketserver
import sqlite3
import sys
import threading
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

HOST = "127.0.0.1"
PORT = 8791
PUBLIC_HOST = "pulse.ilovemcars.com"

HOME = os.path.expanduser("~")
DB_DIR = os.path.join(HOME, "ymir", "data", "pulse")
DB_PATH = os.path.join(DB_DIR, "pulse.db")
LOG_PATH = os.path.join(HOME, "ymir", "data", "pulse.log")
ROLLUP_PATH = os.path.join(HOME, "ymir", "data", "pulse_rollup.json")

# "Day" means a Nashville day, permanently, in code. launchd does not reliably
# propagate TZ and the owner travels; a day boundary that moves with him would
# silently re-slice history.
CHI = ZoneInfo("America/Chicago")

MAX_BODY = 1024
MAX_KEYS = 6
BODY_DEADLINE = 3.0
CONCURRENCY = 24
QUEUE_MAX = 2000
RATE_CAP = 300          # events per visitor hash per day
UNIQ_CAP = 5000         # uniques rows per day
LOG_CAP = 2 * 1024 * 1024
ROLLUP_HOUR_DAYS = 60

PATHS = ("/", "/ymir", "/cv", "/now", "/404", "/rotation")
VER_RE = re.compile(r"^[a-z0-9]{1,4}$")
DWELL = (0, 5, 15, 30, 60, 180)
DEPTH = (25, 50, 75, 100)
ORIGINS = ("https://ilovemcars.com", "https://rotation.ilovemcars.com")

# Referrer is reduced to a CLOSED set of buckets, server side. A cardinality
# cap was considered and rejected: it still writes the first N distinct hosts
# verbatim, and on a quiet day the first distinct host is the identifying one
# (a company Slack names an employer). A closed set never writes it at all,
# and it bounds the key space by construction.
REF_TABLE = (
    ("google.com", "search"), ("bing.com", "search"), ("duckduckgo.com", "search"),
    ("search.brave.com", "search"), ("ecosia.org", "search"), ("yandex.ru", "search"),
    ("github.com", "github"),
    ("linkedin.com", "linkedin"), ("lnkd.in", "linkedin"),
    ("x.com", "x"), ("twitter.com", "x"), ("t.co", "x"),
    ("reddit.com", "reddit"), ("news.ycombinator.com", "hn"),
    ("instagram.com", "instagram"), ("soundcloud.com", "soundcloud"),
    ("discord.com", "chat"), ("slack.com", "chat"), ("t.me", "chat"),
    ("outlook.com", "mail"), ("outlook.live.com", "mail"),
    ("mail.yahoo.com", "mail"), ("proton.me", "mail"),
)
MAIL_EXACT = ("mail.google.com",)

# Classified, counted, and kept OUT of hits — visible rather than silently
# dropped, so the human/bot ratio is readable. chrome-lighthouse and pagespeed
# are load-bearing: the owner runs Lighthouse on every deploy to hold 1.0, and
# Lighthouse's Chrome executes the beacon.
BOTS = (
    ("chrome-lighthouse", "lighthouse"), ("pagespeed", "lighthouse"),
    ("headless", "headless"), ("webdriver", "headless"),
    ("bot", "bot"), ("crawl", "bot"), ("spider", "bot"), ("slurp", "bot"),
    ("facebookexternalhit", "preview"), ("preview", "preview"),
    ("curl/", "tool"), ("wget", "tool"), ("python-requests", "tool"),
    ("go-http-client", "tool"), ("node-fetch", "tool"),
    ("monitor", "uptime"), ("uptime", "uptime"), ("pingdom", "uptime"),
)

DDL = """
CREATE TABLE IF NOT EXISTS hits(
  day  TEXT    NOT NULL,
  path TEXT    NOT NULL,
  ref  TEXT    NOT NULL,
  v    TEXT    NOT NULL,
  n    INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(day, path, ref, v)
) STRICT, WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS hours(
  day  TEXT    NOT NULL,
  hour INTEGER NOT NULL,
  n    INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(day, hour)
) STRICT, WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS engage(
  day   TEXT    NOT NULL,
  path  TEXT    NOT NULL,
  v     TEXT    NOT NULL,
  dwell INTEGER NOT NULL,
  depth INTEGER NOT NULL,
  n     INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(day, path, v, dwell, depth)
) STRICT, WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS uniques(
  day   TEXT NOT NULL,
  vhash BLOB NOT NULL,
  PRIMARY KEY(day, vhash)
) STRICT, WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS unique_counts(
  day TEXT    NOT NULL PRIMARY KEY,
  n   INTEGER NOT NULL
) STRICT, WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS bots(
  day   TEXT    NOT NULL,
  class TEXT    NOT NULL,
  n     INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(day, class)
) STRICT, WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS drops(
  day    TEXT    NOT NULL,
  reason TEXT    NOT NULL,
  n      INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(day, reason)
) STRICT, WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS coverage(
  day  TEXT    NOT NULL,
  hour INTEGER NOT NULL,
  PRIMARY KEY(day, hour)
) STRICT, WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS restarts(
  day TEXT    NOT NULL PRIMARY KEY,
  n   INTEGER NOT NULL DEFAULT 0
) STRICT, WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS meta(
  k TEXT NOT NULL PRIMARY KEY,
  v TEXT NOT NULL
) STRICT, WITHOUT ROWID;
"""

SQL_HIT = ("INSERT INTO hits(day,path,ref,v,n) VALUES(?,?,?,?,?) "
           "ON CONFLICT(day,path,ref,v) DO UPDATE SET n = hits.n + excluded.n")
SQL_HOUR = ("INSERT INTO hours(day,hour,n) VALUES(?,?,?) "
            "ON CONFLICT(day,hour) DO UPDATE SET n = hours.n + excluded.n")
SQL_ENGAGE = ("INSERT INTO engage(day,path,v,dwell,depth,n) VALUES(?,?,?,?,?,?) "
              "ON CONFLICT(day,path,v,dwell,depth) DO UPDATE SET n = engage.n + excluded.n")
SQL_UNIQ = "INSERT OR IGNORE INTO uniques(day,vhash) VALUES(?,?)"
SQL_BOT = ("INSERT INTO bots(day,class,n) VALUES(?,?,1) "
           "ON CONFLICT(day,class) DO UPDATE SET n = bots.n + 1")
SQL_DROP = ("INSERT INTO drops(day,reason,n) VALUES(?,?,1) "
            "ON CONFLICT(day,reason) DO UPDATE SET n = drops.n + 1")
SQL_COVER = "INSERT OR IGNORE INTO coverage(day,hour) VALUES(?,?)"
SQL_RESTART = ("INSERT INTO restarts(day,n) VALUES(?,1) "
               "ON CONFLICT(day) DO UPDATE SET n = restarts.n + 1")

Q = queue.Queue(maxsize=QUEUE_MAX)

# The salt never leaves this variable. Not the database, not a file, not an
# environment variable, not a log line. One leaked artifact must not yield
# both halves of the hash.
_STATE = threading.Lock()
_SALT = secrets.token_bytes(32)
_RATE = {}          # vhash -> events today
_UNIQ_N = 0         # uniques inserted today, for the saturation guard

WRITER_ALIVE = False
_LOG_LOCK = threading.Lock()
_LOG_LAST = {}


def now_local():
    """The one clock. Never date.today(), never a naive datetime."""
    return datetime.now(timezone.utc).astimezone(CHI)


def day_hour():
    t = now_local()
    return t.strftime("%Y-%m-%d"), t.hour


def note(tag):
    """At most one line per minute per tag, and never any request data."""
    with _LOG_LOCK:
        last = _LOG_LAST.get(tag, 0.0)
        now = time.monotonic()
        if now - last < 60.0:
            return
        _LOG_LAST[tag] = now
    sys.stdout.write("pulse %s %s\n" % (now_local().strftime("%Y-%m-%dT%H:%M:%S%z"), tag))
    sys.stdout.flush()


def ref_bucket(host):
    h = host.strip().strip(".").lower()
    if not h:
        return "direct"
    if h.startswith("www."):
        h = h[4:]
    if h == "ilovemcars.com" or h.endswith(".ilovemcars.com"):
        return "internal"
    if h in MAIL_EXACT:
        return "mail"
    for key, bucket in REF_TABLE:
        if h == key or h.endswith("." + key):
            return bucket
    if h.startswith("google."):
        return "search"
    return "other"


def bot_class(ua):
    if not ua:
        return "noua"
    low = ua.lower()
    for needle, cls in BOTS:
        if needle in low:
            return cls
    return None


def masked(ipstr):
    """A /24 or /64 block, never the address itself.

    Salting alone would not save a 32-bit preimage space if the salt ever
    leaked: blake2b over all of IPv4 is a seconds-long job. Masking means a
    compromised salt resolves a hash to 256 addresses, not to a person.
    """
    a = ipaddress.ip_address(ipstr)
    if isinstance(a, ipaddress.IPv6Address) and a.ipv4_mapped:
        a = a.ipv4_mapped
    net = ipaddress.ip_network(a).supernet(new_prefix=24 if a.version == 4 else 64)
    return net.network_address.packed


def visitor_hash(ipstr):
    with _STATE:
        salt = _SALT
    return hashlib.blake2b(b"pulse-v1|" + masked(ipstr), key=salt, digest_size=8).digest()


def rate_ok(vhash):
    with _STATE:
        n = _RATE.get(vhash, 0) + 1
        _RATE[vhash] = n
        return n <= RATE_CAP


def enqueue(item):
    try:
        Q.put_nowait(item)
        return True
    except queue.Full:
        return False


class Handler(http.server.BaseHTTPRequestHandler):
    timeout = 10
    protocol_version = "HTTP/1.0"     # one request per connection: no keep-alive
    server_version = "pulse"          # slot to hoard, no half-closed body to hang on
    sys_version = ""

    def log_message(self, *args):
        """No access log. See the module docstring. Do not restore this."""
        return

    def log_error(self, *args):
        return

    def handle_expect_100(self):
        self._reply(417)
        return False

    def _reply(self, code, body=b""):
        try:
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            if body:
                self.wfile.write(body)
        except Exception:
            pass

    def _drop(self, reason):
        enqueue(("drop", reason))
        self._reply(204)

    def _read_body(self, length):
        deadline = time.monotonic() + BODY_DEADLINE
        buf = bytearray()
        while len(buf) < length:
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            try:
                self.connection.settimeout(left)
                chunk = self.rfile.read(min(4096, length - len(buf)))
            except Exception:
                return None
            if not chunk:
                return None
            buf += chunk
        return bytes(buf)

    def do_GET(self):
        if self.headers.get("Host") != PUBLIC_HOST:
            self._reply(404)
            return
        if self.path == "/_up":
            self._reply(200, b"ok writer=%d\n" % (1 if WRITER_ALIVE else 0))
            return
        self._reply(404)

    def do_POST(self):
        try:
            self._post()
        except Exception as exc:
            note("post-error %s" % type(exc).__name__)
            self._reply(204)

    # Gate order is load-bearing: DNT is honored before anything is parsed or
    # hashed, and a missing CF-Connecting-IP fails CLOSED. Falling back to
    # self.client_address would be a silent fail-open, because through the
    # tunnel every visitor arrives as 127.0.0.1 — one bucket, one "unique".
    def _post(self):
        h = self.headers
        if h.get("Host") != PUBLIC_HOST:
            self._reply(404)
            return
        if self.path not in ("/h", "/e"):
            self._reply(404)
            return
        if h.get("Transfer-Encoding"):
            self._drop("badreq")     # this handler does not decode chunked bodies
            return

        lens = h.get_all("Content-Length") or []
        if len(lens) != 1 or not str(lens[0]).strip().isdigit():
            self._drop("badreq")
            return
        length = int(str(lens[0]).strip())
        if length < 1 or length > MAX_BODY:
            self._drop("badreq")
            return

        if h.get("DNT") == "1" or h.get("Sec-GPC") == "1":
            self._drop("dnt")
            return
        purpose = "%s %s" % (h.get("Sec-Purpose") or "", h.get("Purpose") or "")
        if "prefetch" in purpose.lower() or (h.get("X-Moz") or "").lower() == "prefetch":
            self._drop("prefetch")
            return
        if h.get("Origin") not in ORIGINS:
            self._drop("origin")
            return

        cip = h.get("CF-Connecting-IP")
        if not cip:
            self._drop("no_cip")
            return
        try:
            ipaddress.ip_address(cip)
        except ValueError:
            self._drop("no_cip")
            return

        cls = bot_class(h.get("User-Agent"))
        if cls:
            enqueue(("bot", cls))
            self._reply(204)
            return

        body = self._read_body(length)
        if body is None:
            return                     # short read or deadline: close, say nothing
        for b in body:
            if b < 0x20 or b > 0x7E:
                self._drop("badreq")   # every field here is ASCII by construction
                return
        try:
            obj = json.loads(body.decode("ascii"))
        except (ValueError, RecursionError):
            self._drop("badreq")
            return
        if not isinstance(obj, dict) or len(obj) > MAX_KEYS:
            self._drop("badreq")
            return

        p = obj.get("p")
        v = obj.get("v")
        if not isinstance(p, str) or p not in PATHS:
            self._drop("badreq")
            return
        if not isinstance(v, str) or not VER_RE.match(v):
            self._drop("badreq")
            return

        vhash = visitor_hash(cip)
        if not rate_ok(vhash):
            self._drop("rate")
            return

        if self.path == "/h":
            r = obj.get("r")
            if not isinstance(r, str) or len(r) > 253:
                self._drop("badreq")
                return
            ok = enqueue(("h", p, ref_bucket(r), v, vhash))
        else:
            t = obj.get("t")
            y = obj.get("y")
            if isinstance(t, bool) or isinstance(y, bool):
                self._drop("badreq")
                return
            if not isinstance(t, int) or t not in DWELL:
                self._drop("badreq")
                return
            if not isinstance(y, int) or y not in DEPTH:
                self._drop("badreq")
                return
            ok = enqueue(("e", p, v, t, y))

        if not ok:
            enqueue(("drop", "qfull"))
        self._reply(204)


class PulseServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    block_on_close = False
    allow_reuse_address = True
    request_queue_size = 64

    def __init__(self, *a, **kw):
        self._slots = threading.BoundedSemaphore(CONCURRENCY)
        http.server.HTTPServer.__init__(self, *a, **kw)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            socketserver.ThreadingMixIn.process_request(self, request, client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            socketserver.ThreadingMixIn.process_request_thread(self, request, client_address)
        finally:
            self._slots.release()

    def handle_error(self, request, client_address):
        note("handler-error")


def open_db():
    os.makedirs(DB_DIR, mode=0o700, exist_ok=True)
    try:
        os.chmod(DB_DIR, 0o700)
    except OSError:
        pass
    # isolation_level=None: this module manages its own transactions with
    # explicit BEGIN/commit. Under the default legacy mode sqlite3 opens an
    # implicit transaction before the first INSERT, and the explicit BEGIN in
    # flush() then raises "cannot start a transaction within a transaction",
    # which the writer's except clause swallows — every batch silently lost.
    try:
        con = sqlite3.connect(DB_PATH, check_same_thread=False, isolation_level=None)
        con.execute("SELECT count(*) FROM sqlite_master").fetchone()
    except sqlite3.DatabaseError:
        # Same quarantine convention icloud_sync.py uses for a torn database.
        try:
            os.replace(DB_PATH, DB_PATH + ".corrupt-%d" % int(time.time()))
        except OSError:
            pass
        con = sqlite3.connect(DB_PATH, check_same_thread=False, isolation_level=None)
    try:
        os.chmod(DB_PATH, 0o600)
    except OSError:
        pass
    for pragma in (
        "journal_mode = WAL",
        "synchronous = NORMAL",
        "busy_timeout = 5000",
        "wal_autocheckpoint = 256",
        "journal_size_limit = 8388608",
        "secure_delete = ON",      # or deleted hashes stay readable in freelist pages
        "temp_store = MEMORY",
        "trusted_schema = OFF",
    ):
        con.execute("PRAGMA " + pragma)
    con.executescript(DDL)
    con.commit()
    return con


def rollup(con):
    """Aggregates only — the file iCloud backup is allowed to see.

    The .db itself is never backed up: it lives in data/pulse/ precisely
    because discover_state_files() globs data/*.json non-recursively, so
    visitor hashes are invisible to backup by construction.
    """
    cut = None
    days = [r[0] for r in con.execute(
        "SELECT day FROM coverage GROUP BY day ORDER BY day DESC LIMIT ?", (ROLLUP_HOUR_DAYS,))]
    if days:
        cut = days[-1]
    out = {
        "schema": 1,
        "generated": now_local().isoformat(timespec="seconds"),
        "hits": [list(r) for r in con.execute("SELECT day,path,ref,v,n FROM hits ORDER BY day")],
        "engage": [list(r) for r in con.execute(
            "SELECT day,path,v,dwell,depth,n FROM engage ORDER BY day")],
        "unique_counts": [list(r) for r in con.execute(
            "SELECT day,n FROM unique_counts ORDER BY day")],
        "bots": [list(r) for r in con.execute("SELECT day,class,n FROM bots ORDER BY day")],
        "drops": [list(r) for r in con.execute("SELECT day,reason,n FROM drops ORDER BY day")],
        "restarts": [list(r) for r in con.execute("SELECT day,n FROM restarts ORDER BY day")],
    }
    if cut is None:
        out["hours"] = []
        out["coverage"] = []
    else:
        out["hours"] = [list(r) for r in con.execute(
            "SELECT day,hour,n FROM hours WHERE day >= ? ORDER BY day,hour", (cut,))]
        cov = {}
        for day, hour in con.execute(
                "SELECT day,hour FROM coverage WHERE day >= ? ORDER BY day,hour", (cut,)):
            cov.setdefault(day, []).append(hour)
        out["coverage"] = [[d, hrs] for d, hrs in sorted(cov.items())]
    tmp = ROLLUP_PATH + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(out, fh, separators=(",", ":"))
    os.replace(tmp, ROLLUP_PATH)


def maintenance(con, today):
    """Idempotent. Runs at start and on every day change.

    A catch-up over ALL stale days, never a "yesterday" special case: a restart
    mid-day, a day of downtime, or a machine that was off over a weekend each
    leave more than one stale day behind.
    """
    global _SALT, _RATE, _UNIQ_N
    try:
        con.execute("BEGIN")
        con.execute(
            "INSERT INTO unique_counts(day,n) "
            "SELECT day, COUNT(*) FROM uniques WHERE day < ? GROUP BY day "
            "ON CONFLICT(day) DO UPDATE SET n = excluded.n", (today,))
        con.execute("DELETE FROM uniques WHERE day < ?", (today,))
        con.commit()
    except Exception as exc:
        try:
            con.rollback()
        except Exception:
            pass
        note("maintenance-sql %s" % type(exc).__name__)

    with _STATE:
        _SALT = secrets.token_bytes(32)
        _RATE = {}
        _UNIQ_N = 0

    try:
        # Without this the pre-image pages holding deleted hashes sit in the WAL.
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except Exception:
        pass
    try:
        if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > LOG_CAP:
            # launchd holds the fd O_APPEND, so writes resume at 0 with no
            # sparse gap. Nothing else rotates this file.
            os.truncate(LOG_PATH, 0)
    except OSError:
        pass
    try:
        rollup(con)
    except Exception as exc:
        note("rollup %s" % type(exc).__name__)


def writer():
    global WRITER_ALIVE, _UNIQ_N
    con = open_db()
    today, _ = day_hour()
    con.execute(SQL_RESTART, (today,))
    con.commit()
    maintenance(con, today)
    WRITER_ALIVE = True

    cached_day = today
    last_cover = None
    buf = []
    last_commit = time.monotonic()

    def flush():
        global _UNIQ_N
        if not buf:
            return
        hits = {}
        hours = {}
        engs = {}
        uniq = []
        bots = []
        drops = []
        day = cached_day
        hr = day_hour()[1]
        for item in buf:
            kind = item[0]
            if kind == "h":
                hits[(day, item[1], item[2], item[3])] = hits.get(
                    (day, item[1], item[2], item[3]), 0) + 1
                hours[(day, hr)] = hours.get((day, hr), 0) + 1
                uniq.append((day, item[4]))
            elif kind == "e":
                k = (day, item[1], item[2], item[3], item[4])
                engs[k] = engs.get(k, 0) + 1
            elif kind == "bot":
                bots.append((day, item[1]))
            elif kind == "drop":
                drops.append((day, item[1]))
        del buf[:]
        con.execute("BEGIN")
        for k, n in hits.items():
            con.execute(SQL_HIT, (k[0], k[1], k[2], k[3], n))
        for k, n in hours.items():
            con.execute(SQL_HOUR, (k[0], k[1], n))
        for k, n in engs.items():
            con.execute(SQL_ENGAGE, (k[0], k[1], k[2], k[3], k[4], n))
        for row in bots:
            con.execute(SQL_BOT, row)
        for row in drops:
            con.execute(SQL_DROP, row)
        if uniq:
            room = UNIQ_CAP - _UNIQ_N
            if room > 0:
                con.executemany(SQL_UNIQ, uniq[:room])
                _UNIQ_N += min(room, len(uniq))
            if len(uniq) > room:
                # Say so rather than quietly under-reporting.
                con.execute("INSERT OR REPLACE INTO meta(k,v) VALUES(?,?)",
                            ("saturated:" + cached_day, "1"))
        con.commit()

    while True:
        try:
            try:
                # Idle: wake once a minute so a zero-traffic day still rolls up
                # and still records coverage. Holding data: wake in a second, or
                # a buffered batch would sit unwritten until the idle timeout.
                item = Q.get(timeout=1.0 if buf else 60.0)
            except queue.Empty:
                item = None
            # The 60s wake is mandatory. A lazy "on first write of a new day"
            # rollup never fires on a zero-traffic day, so visitor hashes would
            # sit undeleted for weeks on exactly the quiet days this site has.
            day, hour = day_hour()
            if day != cached_day:
                if buf:
                    flush()
                maintenance(con, day)
                cached_day = day
            # Once per hour, not once per request: this row exists to prove the
            # service was up, so the report can tell "nobody visited" apart
            # from "the collector was down and the day looks like a drop".
            if (day, hour) != last_cover:
                con.execute(SQL_COVER, (day, hour))
                last_cover = (day, hour)
            if item is not None:
                buf.append(item)
            if len(buf) >= 100 or (time.monotonic() - last_commit) >= 1.0:
                flush()
                last_commit = time.monotonic()
        except Exception as exc:
            # Keep draining. KeepAlive would only restart into the same wall,
            # and /_up reports writer_alive so "process up" is never mistaken
            # for "pipeline up".
            note("writer %s" % type(exc).__name__)
            try:
                con.rollback()
            except Exception:
                pass
            del buf[:]
            time.sleep(1.0)


def main():
    t = threading.Thread(target=writer, name="pulse-writer", daemon=True)
    t.start()
    srv = PulseServer((HOST, PORT), Handler)
    sys.stdout.write("pulse up %s:%d\n" % (HOST, PORT))
    sys.stdout.flush()
    try:
        srv.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
