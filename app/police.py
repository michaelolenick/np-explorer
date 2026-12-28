"""Police press releases from Germany, Austria and Switzerland: /police and /police/feed.json (owner, 2026-12-24, for newsX's The Wire).

The collector (~/police on dev) reads the police forces' own press pages every 6 hours into schema police. Only recent releases show here,
by their own publication date: the history backfill adds thousands of old ones a day. Text stays in the original language.
"""
from __future__ import annotations

import datetime as dt
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse

from app import db

router = APIRouter()
DAYS = 7
PER = 50
COUNTRIES = {"DE": "Germany", "AT": "Austria", "CH": "Switzerland"}
GENERIC = "Pressemeldungen der Polizei"                      # Sachsen-Anhalt's page heading; its list title says more
_RECENT = f"""r.published_at >= current_date - {DAYS} AND r.published_at < now() + interval '1 day' AND r.title <> '' AND r.body_text <> ''
              AND r.body_text !~ 'Etwas hat leider nicht funktioniert|technische Störung sind hier'"""


def _rows(country: str, since: str, limit: int, offset: int = 0, before: str = "") -> list[dict]:
    where, args = [_RECENT], []
    if country:
        where.append("s.country = %s")
        args.append(country)
    if since:
        where.append("r.first_seen > %s::timestamptz")
        args.append(since)
    if before:
        where.append("r.first_seen < %s::timestamptz")
        args.append(before)
    with db.conn() as conn:
        rows = conn.execute(f"""SELECT r.id, r.source_key, r.authority, s.country, s.region, coalesce(nullif(r.lang, ''), s.lang) AS lang,
                                       r.title, r.list_title, r.url, r.published_at::date AS published, r.first_seen, r.versions,
                                       left(r.body_text, 1200) AS excerpt
                                FROM police.releases r JOIN police.sources s ON s.key = r.source_key
                                WHERE {' AND '.join(where)} ORDER BY r.first_seen DESC, r.id DESC LIMIT {int(limit)} OFFSET {int(offset)}""", args).fetchall()
        photos = conn.execute("SELECT release_id, blob_url FROM police.images WHERE release_id = ANY(%s) AND blob_url IS NOT NULL ORDER BY id",
                              ([r["id"] for r in rows],)).fetchall()
    out = []
    for r in rows:
        r = dict(r)
        # Presseportal names the force on each release; the other sources are one force each.
        r["force"] = r["authority"] if r["source_key"] == "de-presseportal" and r["authority"] else f"{r['region']} police"
        if r["title"] == GENERIC and r["list_title"]:
            r["title"] = r["list_title"]
        r["photos"] = [p["blob_url"] for p in photos if p["release_id"] == r["id"]]
        out.append(r)
    return out


def _country(v: str) -> str:
    v = v.strip().upper()
    if v and v not in COUNTRIES:
        raise HTTPException(400, "country is DE, AT or CH")
    return v


@router.get("/police", response_class=HTMLResponse)
def hub(request: Request, country: str = "", page: int = Query(1, ge=1, le=100)):
    from app.main import render
    country = _country(country)
    rows = _rows(country, "", PER, (page - 1) * PER)
    with db.conn() as conn:
        tot = conn.execute(f"""SELECT count(*) AS n, count(DISTINCT r.source_key) AS sources, max(r.first_seen) AS latest
                               FROM police.releases r WHERE {_RECENT}""").fetchone()
    return render(request, "police.html", rows=rows, tot=tot, country=country, countries=COUNTRIES, page=page, per=PER, days=DAYS)


def _when(v: str, name: str) -> str:
    """A date or time from the query string (UTC when it names no zone)."""
    v = v.strip().replace(" ", "+") if "T" in v else v.strip()     # an unescaped + in a query string arrives as a space
    if not v:
        return ""
    try:
        t = dt.datetime.fromisoformat(v)
        return (t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)).isoformat()
    except ValueError:
        raise HTTPException(400, f"bad {name}")


@router.get("/police/feed.json")
def feed(since: str = "", before: str = "", page: int = Query(1, ge=1, le=100), limit: int = Query(50, ge=1, le=200), country: str = ""):
    """JSON feed, same shape as /press/feed.json, newest collected first, plus country, region, language and photos.

    To read past 200: follow "next" until it is null. It asks for what was collected `before` the last release shown, so nothing is skipped
    or repeated while new releases arrive. `page` works too (page 2 of limit 200 is releases 201 to 400)."""
    country, since, before = _country(country), _when(since, "since"), _when(before, "before")
    rows = _rows(country, since, limit + 1, (page - 1) * limit, before)      # one more than asked: is there a next page?
    more, rows = len(rows) > limit, rows[:limit]
    out = [{"id": r["id"], "furp_url": "https://furp.org/police", "organization": r["force"], "ein": None, "title": r["title"], "original_url": r["url"],
            "published": r["published"].isoformat(), "received": r["first_seen"].isoformat(), "received_via": "website", "version": r["versions"],
            "excerpt": r["excerpt"], "topics": [], "possible_stories": [], "links": [],
            "country": r["country"], "region": r["region"], "language": r["lang"], "photos": r["photos"]}
           for r in rows]
    nxt = None
    if more:
        q = {"limit": limit, "before": out[-1]["received"], "country": country, "since": since}
        nxt = "https://furp.org/police/feed.json?" + urlencode({k: v for k, v in q.items() if v})
    return JSONResponse({"source": "FURP police press releases (Germany, Austria, Switzerland)", "count": len(out), "next": nxt, "releases": out},
                        headers={"Access-Control-Allow-Origin": "*"})
