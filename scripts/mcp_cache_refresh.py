"""Renew popular cached MCP results, gently, only when the site is quiet (owner, 2026-12-23).

Cron, twice an hour at odd minutes. Nothing runs unless load is low and the connector is nearly idle. In the night
window (05:00-07:00 UTC: late evening in the US, early morning in Europe) it renews up to 200 entries, at other quiet
moments up to 25, with a pause between them.
"""
from __future__ import annotations

import datetime as dt
import logging
import os
import time

from app import db, mcp, mcp_cache, mcp_store

PAUSE = 2.0
QUIET_LOAD = 0.5           # load per CPU
QUIET_CALLS = 5            # connector calls in the last 10 minutes
log = logging.getLogger("np.mcp.cache")


def quiet() -> bool:
    if mcp_store.overloaded() or os.getloadavg()[0] / (os.cpu_count() or 1) > QUIET_LOAD:
        return False
    with db.conn() as conn:
        mcp_store.ensure(conn)
        return conn.execute("SELECT count(*) AS n FROM mcp_calls WHERE at > now() - interval '10 minutes'").fetchone()["n"] < QUIET_CALLS


def main(now: dt.datetime | None = None) -> int:
    now = now or dt.datetime.now(dt.timezone.utc)
    most = 200 if 5 <= now.hour < 7 else 25
    with db.conn() as conn:
        conn.execute(mcp_cache.SCHEMA)
        conn.execute("DELETE FROM mcp_cache WHERE last_hit < now() - interval '14 days'")
        rows = conn.execute("""SELECT key, tool, args FROM mcp_cache WHERE hits >= 2 AND last_hit > now() - interval '3 days'
                               AND stored < now() - interval '3 hours' ORDER BY hits DESC LIMIT %s""", (most,)).fetchall()
    done = 0
    for r in rows:
        if r["tool"] not in mcp_cache.TTL or not quiet():
            break
        try:
            mcp_cache.put(r["tool"], r["args"], mcp.api.plain(mcp._RUN[r["tool"]](r["args"], None)))
            done += 1
        except Exception:  # noqa: BLE001 - a record that moved or went away
            with db.conn() as conn:
                conn.execute("DELETE FROM mcp_cache WHERE key = %s", (r["key"],))
        time.sleep(PAUSE)
    mcp_cache._writer.shutdown(wait=True)
    print(f"{now:%F %H:%M} refreshed {done} of {len(rows)}")
    return done


if __name__ == "__main__":
    db.pool.open(wait=True)
    main()
