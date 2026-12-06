#!/usr/bin/python3
"""How many people have installed Gstore.

  gstore-count          total, first/latest, and a per-day breakdown
  gstore-count --ids    every identifier with the time it was issued

Rows are *stored* in UTC, which is what the service writes and what keeps a
timestamp unambiguous no matter where the box is. Everything printed here is
converted to **IST** (UTC+5:30), because that is the clock the author reads.
India has never observed daylight saving, so a fixed offset is exact and
cannot drift — no tzdata lookup to fail on a minimal host.

Deployed to /usr/local/libexec/gstore-count.py, with /usr/local/bin/gstore-count
pointing at it. Keep this copy and the deployed one identical.
"""
import sqlite3
import sys
from datetime import datetime, timedelta, timezone

DB = "/var/lib/gstore-install-counter/installs.db"
IST = timezone(timedelta(hours=5, minutes=30), "IST")
STORED = "%Y-%m-%dT%H:%M:%SZ"


def _utc(stamp):
    """Parse what the service wrote, or None if it is not that shape."""
    try:
        return datetime.strptime(stamp, STORED).replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def when(stamp):
    """'2026-12-06T04:37:58Z' -> '2026-12-06 10:07:58 IST'."""
    moment = _utc(stamp)
    return (
        moment.astimezone(IST).strftime("%Y-%m-%d %H:%M:%S IST")
        if moment
        else f"{stamp} (unrecognised, shown as stored)"
    )


def day(stamp):
    """The IST calendar day, which is not the UTC one for anything
    issued between 18:30 and 23:59 UTC."""
    moment = _utc(stamp)
    return moment.astimezone(IST).strftime("%Y-%m-%d") if moment else "unknown"


try:
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    rows = conn.execute(
        "SELECT id, created_at FROM installs ORDER BY created_at"
    ).fetchall()
except sqlite3.Error as exc:
    sys.exit(f"cannot read {DB}: {exc}")

total = len(rows)

if "--ids" in sys.argv:
    if not rows:
        print("no installs yet")
    for n, (gid, stamp) in enumerate(rows, 1):
        print(f"{n:>5}  {gid}  {when(stamp)}")
    sys.exit()

print(f"{total} install{'' if total == 1 else 's'}")
if total:
    counts = {}
    for _, stamp in rows:
        key = day(stamp)
        counts[key] = counts.get(key, 0) + 1

    print(f"  first:  {when(rows[0][1])}")
    print(f"  latest: {when(rows[-1][1])}")
    print("  by day (IST):")
    for key in sorted(counts, reverse=True)[:14]:
        n = counts[key]
        print(f"    {key}  {n:>4}  {'#' * min(n, 40)}")
    print("\n  gstore-count --ids   to list the identifiers themselves")
