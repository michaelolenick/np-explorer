"""Tariff sources (loader/tariff.py): ask the publisher whether there is anything newer than what was loaded.

cols: {"sources": ["docket" | "census", ...]} -- every named source must pass or every row is held.
  docket  regulations.gov itself: no filing posted in either exclusion docket after the newest one loaded.
  census  the Census import page: no month newer than the newest loaded.
  hts     usitc.gov refuses our servers, so the check is against the schedule file the owner downloaded from it in a browser
          (loader.tariff hts-file): each row's rate (row["code"], row["general"]) must match that file, and the download must
          be at most HTS_DAYS old, because later revisions cannot be seen from here."""
from __future__ import annotations

import datetime as dt
import os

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
        r = fetch.get(API, params={"filter[docketId]": docket, "sort": "-postedDate", "page[size]": 5, "api_key": os.environ.get("REGULATIONS_API_KEY") or "DEMO_KEY"},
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


HTS_DAYS = 31


def _money() -> str | None:
    """Company donation totals must have been recomputed since the last FEC load."""
    with db.conn() as conn:
        r = conn.execute("""SELECT (SELECT loaded FROM tariff.loads WHERE name = 'companies') AS totals,
                                   (SELECT max(started) FROM fec_runs WHERE status = 'done') AS fec""").fetchone()
    if not r["totals"] or not r["fec"] or r["totals"] < r["fec"]:
        return "company donation totals are older than the latest FEC load"
    return None


def _today() -> dt.date:
    return dt.date.today()


def _hts(rows: list[dict]) -> list[str | None]:
    with db.conn() as conn:
        load = conn.execute("SELECT as_of, note FROM tariff.loads WHERE name = 'hts_current'").fetchone()
        if not load or not (load["note"] or "").startswith("verified"):
            return ["no verified tariff schedule file is loaded"] * len(rows)
        if (_today() - load["as_of"]).days > HTS_DAYS:
            return [f"the verified schedule was downloaded {load['as_of']}; a newer revision may exist (download it again)"] * len(rows)
        now = {r["code"]: r["general"] for r in conn.execute("SELECT DISTINCT ON (code) code, general FROM tariff.hts WHERE code = ANY(%s) ORDER BY code, seq",
                                                             ([r.get("code") for r in rows],)).fetchall()}
    return [None if r.get("code") in now and now[r["code"]] == r.get("general") else "the rate does not match the verified schedule" for r in rows]


def check(rows: list[dict], cols: dict) -> list[str | None]:
    out: list[str | None] = [None] * len(rows)
    for name in cols["sources"]:
        if name == "hts":
            got = _hts(rows)
        else:
            reason = {"docket": _docket, "census": _census, "money": _money}[name]()
            got = [reason] * len(rows)
        out = [a or b for a, b in zip(out, got)]
    return out
