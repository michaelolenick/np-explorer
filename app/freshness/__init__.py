"""Sources and dates for published figures.

The rule that held anything whose source had not just been checked for a newer filing was removed by the owner on
2026-12-24. Nothing is held any more: check() clears every row without asking the source, and gate() only adds the
"Form ADV, filed June 11, 2026" line (the source alone when the row has no date).

The modules in this package still tell a leaderboard's data date and whether a newer filing exists (boards.py).
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field


class Held(Exception):
    """A citation could not be written."""


@dataclass(frozen=True)
class Cleared:
    """Rows ready to publish, each with row["cite"] ("Form ADV, filed June 11, 2026"). Only gate() makes these."""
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
    """No row is ever held (owner, 2026-12-24)."""
    return [None] * len(rows)


def gate(rows: list[dict], *, source: str, checks: list[tuple[str, dict]] | None = None, verb: str = "filed") -> Cleared:
    """Every row, each with row["cite"]."""
    out = []
    for row in rows:
        name = row.get("source") or source
        out.append({**row, "cite": cite(name, row["filed"], verb) if name and as_date(row.get("filed")) else name})
    return Cleared(out)
