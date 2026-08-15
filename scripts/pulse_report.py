#!/usr/bin/env python3
"""pulse_report.py — read the page counter. Owner only, over SSH.

There is no HTTP read path anywhere in this system, by design: the collector
(scripts/pulse_server.py) answers exactly three status codes and never serves
data. This script is the only reader, it opens the database READ ONLY so it
can never take a write lock or leave a WAL file behind, and it has no flag
that prints a visitor hash.

  python3 scripts/pulse_report.py            # last 14 days
  python3 scripts/pulse_report.py --days 30
  python3 scripts/pulse_report.py --json

Two things this deliberately refuses to do:

  1. Print any before/after or percent-change figure. Pieces 1-4 of the
     redesign shipped BEFORE this counter existed, so no pre-redesign
     measurement exists and none is recoverable. A percentage here would be
     invented. The frozen baseline starts with design version r5.
  2. Impute a missing engagement record as dwell 0. A view whose /e beacon
     never arrived is reported in its own bucket, because averaging it in as
     zero would make every page look worse the flakier the network got.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

CHI = ZoneInfo("America/Chicago")
DB_PATH = os.path.join(os.path.expanduser("~"), "ymir", "data", "pulse", "pulse.db")
SAFE = re.compile(r"^[a-z0-9./:_-]+$")


def today_local():
    return datetime.now(timezone.utc).astimezone(CHI).strftime("%Y-%m-%d")


def safe(value):
    """Every value in this database is a server-owned constant. This check
    costs nothing and stops a terminal-escape class dead if that ever stops
    being true."""
    s = str(value)
    return s if SAFE.match(s) else "?"


def connect():
    if not os.path.exists(DB_PATH):
        sys.stderr.write("no database yet at %s\n" % DB_PATH)
        raise SystemExit(1)
    return sqlite3.connect("file:%s?mode=ro" % DB_PATH, uri=True)


def window(days):
    end = datetime.now(timezone.utc).astimezone(CHI)
    start = (end - timedelta(days=days - 1)).strftime("%Y-%m-%d")
    return start, end.strftime("%Y-%m-%d")


def collect(con, days):
    lo, hi = window(days)
    q = lambda sql, *a: list(con.execute(sql, a))  # noqa: E731
    today = today_local()

    cov = {}
    for day, hour in q("SELECT day,hour FROM coverage WHERE day BETWEEN ? AND ? ORDER BY day,hour", lo, hi):
        cov.setdefault(day, set()).add(hour)

    hits = q("SELECT day,path,ref,v,n FROM hits WHERE day BETWEEN ? AND ? ORDER BY day", lo, hi)
    hours = q("SELECT hour,SUM(n) FROM hours WHERE day BETWEEN ? AND ? GROUP BY hour ORDER BY hour", lo, hi)
    eng = q("SELECT day,path,v,dwell,depth,n FROM engage WHERE day BETWEEN ? AND ? ORDER BY day", lo, hi)
    bots = q("SELECT day,class,SUM(n) FROM bots WHERE day BETWEEN ? AND ? GROUP BY day,class", lo, hi)
    drops = q("SELECT reason,SUM(n) FROM drops WHERE day BETWEEN ? AND ? GROUP BY reason ORDER BY 2 DESC", lo, hi)
    restarts = dict(q("SELECT day,n FROM restarts WHERE day BETWEEN ? AND ?", lo, hi))
    uniq = dict(q("SELECT day,n FROM unique_counts WHERE day BETWEEN ? AND ?", lo, hi))

    # Today's uniques have not been rolled up yet, so count the live rows.
    live = q("SELECT COUNT(*) FROM uniques WHERE day = ?", today)
    if live and live[0][0]:
        uniq[today] = live[0][0]

    saturated = set()
    for k, _ in q("SELECT k,v FROM meta WHERE k LIKE 'saturated:%'"):
        saturated.add(k.split(":", 1)[1])

    return {
        "window": [lo, hi],
        "coverage": cov,
        "hits": hits,
        "hours": hours,
        "engage": eng,
        "bots": bots,
        "drops": drops,
        "restarts": restarts,
        "uniques": uniq,
        "saturated": saturated,
        "today": today,
    }


def bar(n, top, width=28):
    if top <= 0:
        return ""
    return "#" * max(1, int(round(n / float(top) * width))) if n else ""


def render(d):
    lo, hi = d["window"]
    versions = sorted({row[3] for row in d["hits"]}) or ["-"]
    out = []
    w = out.append

    w("pulse - ilovemcars.com")
    w("Window: %s .. %s   (design version %s)" % (safe(lo), safe(hi), ", ".join(safe(v) for v in versions)))
    w("NO PRE-REDESIGN DATA EXISTS. Pieces 1-4 shipped before this counter did.")
    w("Undercounts: DNT/GPC users, JS-off, content blockers, visitors sharing a /24.")
    w("Dwell is under-reported: a tab switch ends the measured view.")
    w("")

    days = sorted(set(list(d["coverage"].keys()) + [r[0] for r in d["hits"]]))
    hit_by_day = {}
    for day, _p, _r, _v, n in d["hits"]:
        hit_by_day[day] = hit_by_day.get(day, 0) + n
    bot_by_day = {}
    for day, _c, n in d["bots"]:
        bot_by_day[day] = bot_by_day.get(day, 0) + n

    w("DAY            views  uniq  bots  coverage  restarts")
    for day in days:
        hrs = len(d["coverage"].get(day, ()))
        views = hit_by_day.get(day, 0)
        flag = ""
        if hrs and hrs < 24 and day != d["today"]:
            # A launchd crash loop or a Homebrew python upgrade would otherwise
            # read as "traffic fell 40% after the change".
            flag = "  <- partial day, do not compare"
        if hrs >= 24 and views == 0:
            flag = "  <- 24h up, zero hits: probable outage or edge block"
        if day in d["saturated"]:
            flag += "  [uniques saturated]"
        w("%-13s %6d %5d %5d   %5s   %6d%s" % (
            safe(day), views, d["uniques"].get(day, 0), bot_by_day.get(day, 0),
            "%d/24" % hrs, d["restarts"].get(day, 0), flag))
    if any(d["restarts"].get(day, 0) for day in days):
        w("  note: a restart mints a new salt, so that day's uniques may be over-counted.")
    w("")

    tot_h = sum(hit_by_day.values())
    tot_b = sum(bot_by_day.values())
    w("HUMAN vs MACHINE   humans %d   machines %d" % (tot_h, tot_b))
    bcls = {}
    for _day, cls, n in d["bots"]:
        bcls[cls] = bcls.get(cls, 0) + n
    for cls, n in sorted(bcls.items(), key=lambda kv: -kv[1]):
        w("  %-12s %5d" % (safe(cls), n))
    if d["drops"]:
        w("DROPPED (not counted)")
        for reason, n in d["drops"]:
            w("  %-12s %5d" % (safe(reason), n))
    w("")

    by_path = {}
    by_ref = {}
    grid = {}
    for _day, path, ref, _v, n in d["hits"]:
        by_path[path] = by_path.get(path, 0) + n
        by_ref[ref] = by_ref.get(ref, 0) + n
        grid[(path, ref)] = grid.get((path, ref), 0) + n
    if by_path:
        top = max(by_path.values())
        w("PAGES")
        for path, n in sorted(by_path.items(), key=lambda kv: -kv[1]):
            w("  %-10s %5d  %s" % (safe(path), n, bar(n, top)))
        w("")
        w("REFERRERS")
        topr = max(by_ref.values())
        for ref, n in sorted(by_ref.items(), key=lambda kv: -kv[1]):
            w("  %-10s %5d  %s" % (safe(ref), n, bar(n, topr)))
        w("")
        w("PAGE x REFERRER")
        refs = sorted(by_ref, key=lambda r: -by_ref[r])
        w("  %-10s %s" % ("", " ".join("%9s" % safe(r) for r in refs)))
        for path in sorted(by_path, key=lambda p: -by_path[p]):
            w("  %-10s %s" % (safe(path),
                              " ".join("%9d" % grid.get((path, r), 0) for r in refs)))
        w("")

    if d["hours"]:
        w("HOUR OF DAY (America/Chicago, not joined to page or referrer)")
        toph = max(n for _h, n in d["hours"])
        for hour, n in d["hours"]:
            w("  %02d:00 %5d  %s" % (hour, n, bar(n, toph)))
        w("")

    ed = {}
    ey = {}
    ecount = {}
    for _day, path, _v, dwell, depth, n in d["engage"]:
        ed.setdefault(path, {})[dwell] = ed.setdefault(path, {}).get(dwell, 0) + n
        ey.setdefault(path, {})[depth] = ey.setdefault(path, {}).get(depth, 0) + n
        ecount[path] = ecount.get(path, 0) + n
    if ecount:
        w("ENGAGEMENT")
        for path in sorted(ecount, key=lambda p: -ecount[p]):
            views = by_path.get(path, 0)
            ratio = ("%d%%" % int(round(ecount[path] * 100.0 / views))) if views else "n/a"
            w("  %s   views %d, engagement records %d (%s of views)"
              % (safe(path), views, ecount[path], ratio))
            if views > ecount[path]:
                w("      %d views with no engagement signal (NOT counted as dwell 0)"
                  % (views - ecount[path]))
            dw = ed.get(path, {})
            w("      dwell   " + "  ".join(
                "%ss:%d" % (k, dw[k]) for k in sorted(dw)))
            dy = ey.get(path, {})
            w("      depth   " + "  ".join(
                "%d%%:%d" % (k, dy[k]) for k in sorted(dy)))
        w("")

    w("This report prints no before/after figure. There is no pre-redesign")
    w("measurement to compare against; the baseline starts with version %s."
      % ", ".join(safe(v) for v in versions))
    return "\n".join(out)


def main():
    ap = argparse.ArgumentParser(description="read the ilovemcars.com page counter")
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    if args.days < 1 or args.days > 3650:
        sys.stderr.write("--days out of range\n")
        raise SystemExit(2)

    con = connect()
    try:
        d = collect(con, args.days)
    finally:
        con.close()

    if args.json:
        d["coverage"] = {k: sorted(v) for k, v in d["coverage"].items()}
        d["saturated"] = sorted(d["saturated"])
        json.dump(d, sys.stdout, indent=2, sort_keys=True)
        sys.stdout.write("\n")
    else:
        sys.stdout.write(render(d) + "\n")


if __name__ == "__main__":
    main()
