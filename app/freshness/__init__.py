"""The freshness gate (owner, 2026-12-22, no exceptions): nothing public goes out without a check of the original
source for a newer or superseding filing. A newer one: use it, or hold the item. Can't check: hold. Every number
shows its source and the filing's own date.

One module per source family in this package, each with

    check(rows: list[dict], cols: dict) -> list[str | None]

one entry per row: None = checked, nothing newer exists; a string = why the row must be held. `cols` names the row
columns the family reads. A family that raises holds every row it was asked about. Unknown family: held.

gate() is the only maker of Cleared rows. Publishers take Cleared, never plain rows.
"""

from __future__ import annotations

import datetime as dt
import importlib
import logging
from dataclasses import dataclass, field

from app import db

log = logging.getLogger("np.freshness")

SCHEMA = """CREATE TABLE IF NOT EXISTS freshness_holds (id bigserial PRIMARY KEY, at timestamptz NOT NULL DEFAULT now(),
    channel text NOT NULL, item text NOT NULL, subject text, reason text NOT NULL)"""


class Held(Exception):
    """The item must not go out."""


@dataclass(frozen=True)
class Cleared:
    """Rows that passed the gate, each with row["cite"] ("Form ADV, filed June 11, 2026"). Only gate() makes these."""
    rows: list
    held: list = field(default_factory=list)      # [(row, reason)]
    checked: dt.datetime = field(default_factory=lambda: dt.datetime.now(dt.timezone.utc))


def as_date(v) -> dt.date | None:
    if isinstance(v, dt.datetime):
        return v.date()
    if isinstance(v, dt.date):
        return v
    try:
        return dt.date.fromisoformat(str(v)[:10])
    except ValueError:
        return None


def cite(source: str, filed, verb: str = "filed") -> str:
    d = as_date(filed)
    if not source or not d:
        raise Held("no source or filing date for this figure")
    return f"{source}, {verb} {d:%B} {d.day}, {d.year}"


def check(rows: list[dict], checks: list[tuple[str, dict]]) -> list[str | None]:
    """The first reason against each row, or None when every family cleared it. No checks named = held."""
    if not checks:
        return ["no freshness check exists for this source"] * len(rows)
    out: list[str | None] = [None] * len(rows)
    for name, cols in checks:
        try:
            mod = importlib.import_module(f"app.freshness.{name}")
            got = list(mod.check(rows, cols))
            if len(got) != len(rows):
                raise ValueError(f"{name}.check returned {len(got)} answers for {len(rows)} rows")
        except Exception as e:  # noqa: BLE001 - "can't check" means hold
            log.exception("freshness check %s", name)
            got = [f"could not check the source ({name}: {type(e).__name__})"] * len(rows)
        out = [a or b for a, b in zip(out, got)]
    return out


def gate(rows: list[dict], *, source: str, checks: list[tuple[str, dict]], verb: str = "filed") -> Cleared:
    """Rows need a `filed` date (and may carry their own `source`). Undated, stale or unverifiable rows are held."""
    kept, held = [], []
    for row, reason in zip(rows, check(rows, checks)):
        if not reason:
            try:
                kept.append({**row, "cite": cite(row.get("source") or source, row.get("filed"), verb)})
                continue
            except Held as e:
                reason = str(e)
        held.append((row, reason))
    return Cleared(kept, held)


def record_hold(channel: str, item: str, reason: str, subject: str | None = None) -> None:
    """For the owner's report: what was held today and why."""
    try:
        with db.conn() as conn:
            conn.execute(SCHEMA)
            conn.execute("INSERT INTO freshness_holds (channel, item, subject, reason) VALUES (%s,%s,%s,%s)",
                         (channel, item, (subject or "")[:200] or None, reason[:400]))
    except Exception:  # noqa: BLE001 - logging a hold never un-holds it
        log.exception("freshness hold not recorded: %s %s %s", channel, item, reason)
