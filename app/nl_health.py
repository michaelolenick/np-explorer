"""One row for every plain-English question sent to a model: did it get a reading? scripts/search_watch.py alerts on
it (owner, 2026-12-23, after search failed for 12 days and no alert went out). Live site only: tests and dev share the
database and must not set off alerts."""
from __future__ import annotations

import logging
import os

from app import db
from app.config import APP_ENV

log = logging.getLogger("np.nl")

SCHEMA = ("CREATE TABLE IF NOT EXISTS nl_health (at timestamptz NOT NULL DEFAULT now(), ok boolean NOT NULL, why text)",
          "CREATE INDEX IF NOT EXISTS nl_health_at ON nl_health (at)")


def live() -> bool:
    return APP_ENV == "prod" and "PYTEST_CURRENT_TEST" not in os.environ


def note(ok: bool, why: str | None = None) -> None:
    if not live():
        return
    try:
        with db.conn() as conn:
            for sql in SCHEMA:
                conn.execute(sql)
            conn.execute("INSERT INTO nl_health (ok, why) VALUES (%s, %s)", (ok, (why or "")[:200] or None))
    except Exception:  # noqa: BLE001 - never breaks a search
        log.warning("nl: health note failed")


def window(conn, start, end) -> tuple[int, int]:
    """(failed, all) model questions in [start, end)."""
    if not conn.execute("SELECT to_regclass('nl_health') AS t").fetchone()["t"]:
        return 0, 0
    r = conn.execute("SELECT count(*) FILTER (WHERE NOT ok) AS bad, count(*) AS n FROM nl_health WHERE at >= %s AND at < %s",
                     (start, end)).fetchone()
    return r["bad"], r["n"]
