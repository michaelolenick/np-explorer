"""Tariff sources (loader/tariff.py): ask the publisher whether there is anything newer than what was loaded.

cols: {"sources": ["docket" | "census", ...]} -- every named source must pass or every row is held.
  docket  regulations.gov itself: no filing posted in either exclusion docket after the newest one loaded.
  census  the Census import page: no month newer than the newest loaded.
The HTS schedule has no checker: usitc.gov refuses our servers, so anything resting on its rates is held."""
from __future__ import annotations

import datetime as dt

from app import db
from loader import fetch

DOCKETS = ("BIS-2018-0006", "BIS-2018-0002")
API = "https://api.regulations.gov/v4/documents"


def _as_of(name: str) -> dt.date:
    with db.conn() as conn:
        r = conn.execute("SELECT max(as_of) AS d FROM tariff.loads WHERE name LIKE %s", (name,)).fetchone()
    if not r or not r["d"]:
        raise ValueError(f"nothing recorded as loaded for {name}")
    return r["d"]


def _docket() -> str | None:
    for docket in DOCKETS:
        r = fetch.get(API, params={"filter[docketId]": docket, "sort": "-postedDate", "page[size]": 5, "api_key": "DEMO_KEY"},
                      crawl=False, interactive=True)
        if r.status_code != 200:
            raise ValueError(f"regulations.gov answered HTTP {r.status_code}")
        newest = r.json()["data"][0]["attributes"]["postedDate"][:10]
        have = _as_of(f"exclusions_{docket}")
        if dt.date.fromisoformat(newest) > have:
            return f"regulations.gov shows a filing in {docket} posted {newest}, after the newest loaded ({have})"
    return None


def _census() -> str | None:
    from loader import tariff
    newest = tariff.published_months()[-1]
    have = _as_of("imports_%")
    return f"Census has published {newest:%B %Y}; {have:%B %Y} is loaded" if newest > have else None


def check(rows: list[dict], cols: dict) -> list[str | None]:
    reason = None
    for name in cols["sources"]:
        reason = reason or {"docket": _docket, "census": _census}[name]()
    return [reason] * len(rows)
