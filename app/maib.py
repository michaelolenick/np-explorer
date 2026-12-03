"""UK marine accidents (MAIB open data): /maib, /maib/occurrences, /maib/occurrence/{id} (owner, 2026-12-03).

Tables are in schema maib (loader/maib.py). Anonymised source: no vessel names, dates rounded to the month. The pages
cross-reference the three tables with each other (occurrence, vessels, injured and killed people), by port, event type,
vessel type and year, and link out to the MAIB's published investigation reports.
"""
from __future__ import annotations

import re
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from app import db

router = APIRouter()
PER_PAGE = 100
ID = re.compile(r"[0-9a-f-]{36}")
SEVERITIES = ["Very Serious", "Serious", "Less Serious", "Marine Incident"]
SOURCE = "https://maps.dft.gov.uk/maib-data-portal/web-pages/download_files_section.html"


def _ok(conn) -> bool:
    return conn.execute("SELECT to_regclass('maib.occurrences') AS t").fetchone()["t"] is not None


def _render(request: Request, template: str, **ctx) -> HTMLResponse:
    from app.main import render
    return render(request, template, maib=__import__(__name__, fromlist=["x"]), **ctx)


def link(**kw) -> str:
    kw = {k: v for k, v in kw.items() if v not in (None, "")}
    return "/maib/occurrences" + ("?" + urlencode(kw) if kw else "")


def hub() -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        q = lambda sql, *a: conn.execute(sql, a).fetchall()  # noqa: E731
        totals = conn.execute("""SELECT (SELECT count(*) FROM maib.occurrences) AS occurrences,
              (SELECT count(*) FROM maib.vessels) AS vessels, (SELECT count(*) FROM maib.affected_persons) AS people,
              (SELECT coalesce(sum(deaths_total),0) FROM maib.vessels) AS deaths,
              (SELECT coalesce(sum(injuries_total),0) FROM maib.vessels) AS injuries,
              (SELECT count(*) FROM maib.vessels WHERE did_the_vessel_sink = 'Yes') AS sunk,
              (SELECT count(*) FROM maib.vessels WHERE pollution_result IS NOT NULL AND pollution_result <> 'No Pollution') AS pollution,
              (SELECT min(year_reported) FROM maib.occurrences) AS y0, (SELECT max(year_reported) FROM maib.occurrences) AS y1,
              (SELECT count(*) FROM maib.occurrences WHERE published_report_website_link IS NOT NULL) AS reports""").fetchone()
        d = "WITH d AS (SELECT occurrence_id, sum(deaths_total) AS deaths FROM maib.vessels GROUP BY 1) "
        by_year = q(d + """SELECT o.year_reported AS k, count(*) AS n, count(*) FILTER (WHERE occurrence_severity IN ('Serious','Very Serious')) AS serious,
                   coalesce(sum(d.deaths),0) AS deaths FROM maib.occurrences o LEFT JOIN d USING (occurrence_id)
                   GROUP BY 1 ORDER BY 1 DESC""")
        by_event = q(d + """SELECT o.main_event_l1 AS k, count(*) AS n, coalesce(sum(d.deaths),0) AS deaths
                   FROM maib.occurrences o LEFT JOIN d USING (occurrence_id) WHERE o.main_event_l1 IS NOT NULL
                   GROUP BY 1 ORDER BY 2 DESC LIMIT 20""")
        by_sev = q("SELECT occurrence_severity AS k, count(*) AS n FROM maib.occurrences GROUP BY 1 ORDER BY 2 DESC")
        by_type = q("""SELECT ship_craft_type_l1 AS k, count(*) AS n, coalesce(sum(deaths_total),0) AS deaths,
                   count(*) FILTER (WHERE did_the_vessel_sink = 'Yes') AS sunk FROM maib.vessels
                   WHERE ship_craft_type_l1 IS NOT NULL GROUP BY 1 ORDER BY 2 DESC LIMIT 20""")
        ports = q("""SELECT port_of_accident_l2 AS k, count(*) AS n FROM maib.occurrences WHERE port_of_accident_l2 IS NOT NULL
                  GROUP BY 1 ORDER BY 2 DESC LIMIT 25""")
        injuries = q("""SELECT injury_type_l1 AS k, count(*) AS n FROM maib.affected_persons WHERE injury_type_l1 IS NOT NULL
                     GROUP BY 1 ORDER BY 2 DESC LIMIT 12""")
        flags = q("""SELECT flag_state AS k, count(*) AS n FROM maib.vessels WHERE flag_state IS NOT NULL
                  GROUP BY 1 ORDER BY 2 DESC LIMIT 12""")
    return {"totals": totals, "by_year": by_year, "by_event": by_event, "by_sev": by_sev, "by_type": by_type, "ports": ports,
            "injuries": injuries, "flags": flags}


def listing(q: str, year: str, event: str, port: str, vtype: str, severity: str, flag: str, page: int) -> dict | None:
    where, args = ["TRUE"], []
    if q:
        where.append("(o.short_description ILIKE %s OR o.description ILIKE %s)")
        args += [f"%{q}%"] * 2
    if year.isdigit():
        where.append("o.year_reported = %s")
        args.append(int(year))
    if event:
        where.append("o.main_event_l1 = %s")
        args.append(event)
    if port:
        where.append("o.port_of_accident_l2 = %s")
        args.append(port)
    if severity:
        where.append("o.occurrence_severity = %s")
        args.append(severity)
    if vtype:
        where.append("EXISTS (SELECT 1 FROM maib.vessels v WHERE v.occurrence_id = o.occurrence_id AND v.ship_craft_type_l1 = %s)")
        args.append(vtype)
    if flag:
        where.append("EXISTS (SELECT 1 FROM maib.vessels v WHERE v.occurrence_id = o.occurrence_id AND v.flag_state = %s)")
        args.append(flag)
    w = " AND ".join(where)
    with db.conn() as conn:
        if not _ok(conn):
            return None
        total = conn.execute(f"SELECT count(*) AS n FROM maib.occurrences o WHERE {w}", args).fetchone()["n"]
        rows = conn.execute(f"""SELECT o.occurrence_id, o.local_date_main_event AS month, o.occurrence_severity AS severity, o.main_event_l1 AS event,
                  o.short_description AS summary, o.port_of_accident_l2 AS port, o.national_location_l2 AS region,
                  o.published_report_website_link AS report,
                  (SELECT coalesce(sum(deaths_total),0) FROM maib.vessels v WHERE v.occurrence_id = o.occurrence_id) AS deaths,
                  (SELECT count(*) FROM maib.vessels v WHERE v.occurrence_id = o.occurrence_id) AS n_vessels
                  FROM maib.occurrences o WHERE {w}
                  ORDER BY o.local_date_main_event DESC NULLS LAST, o.occurrence_id LIMIT %s OFFSET %s""",
                            args + [PER_PAGE, (max(page, 1) - 1) * PER_PAGE]).fetchall()
    return {"total": total, "rows": rows, "page": max(page, 1), "pages": max(1, -(-total // PER_PAGE))}


def occurrence(oid: str) -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        o = conn.execute("SELECT * FROM maib.occurrences WHERE occurrence_id = %s", (oid,)).fetchone()
        if not o:
            return None
        vessels = conn.execute("SELECT * FROM maib.vessels WHERE occurrence_id = %s ORDER BY vessel_profile_id", (oid,)).fetchall()
        people = conn.execute("SELECT * FROM maib.affected_persons WHERE occurrence_id = %s ORDER BY vessel_profile_id, sequence_no",
                              (oid,)).fetchall()
        same_port = conn.execute("""SELECT occurrence_id, local_date_main_event AS month, short_description AS summary FROM maib.occurrences
                                 WHERE port_of_accident_l2 = %s AND occurrence_id <> %s ORDER BY local_date_main_event DESC LIMIT 8""",
                                 (o["port_of_accident_l2"], oid)).fetchall() if o["port_of_accident_l2"] else []
        same_event = conn.execute("""SELECT occurrence_id, local_date_main_event AS month, short_description AS summary FROM maib.occurrences
                                  WHERE main_event_l1 = %s AND coalesce(main_event_l2,'') = coalesce(%s,'') AND occurrence_id <> %s
                                  ORDER BY local_date_main_event DESC LIMIT 8""", (o["main_event_l1"], o["main_event_l2"], oid)).fetchall()
    by_vessel: dict = {}
    for p in people:
        by_vessel.setdefault(p["vessel_profile_id"], []).append(p)
    return {"o": o, "vessels": vessels, "by_vessel": by_vessel, "same_port": same_port, "same_event": same_event,
            "deaths": sum(v["deaths_total"] or 0 for v in vessels), "injuries": sum(v["injuries_total"] or 0 for v in vessels)}


def facets() -> dict:
    with db.conn() as conn:
        return {"years": [r["k"] for r in conn.execute("SELECT DISTINCT year_reported AS k FROM maib.occurrences ORDER BY 1 DESC").fetchall()],
                "events": [r["k"] for r in conn.execute("SELECT DISTINCT main_event_l1 AS k FROM maib.occurrences WHERE main_event_l1 IS NOT NULL ORDER BY 1").fetchall()],
                "types": [r["k"] for r in conn.execute("SELECT DISTINCT ship_craft_type_l1 AS k FROM maib.vessels WHERE ship_craft_type_l1 IS NOT NULL ORDER BY 1").fetchall()]}


@router.get("/maib", response_class=HTMLResponse)
def hub_page(request: Request):
    d = hub()
    if not d:
        raise HTTPException(404)
    return _render(request, "maib.html", **d)


@router.get("/maib/occurrences", response_class=HTMLResponse)
def list_page(request: Request, q: str = Query("", max_length=100), year: str = Query("", max_length=4),
              event: str = Query("", max_length=80), port: str = Query("", max_length=80), type: str = Query("", max_length=80),
              severity: str = Query("", max_length=30), flag: str = Query("", max_length=60), page: int = Query(1, ge=1, le=500)):
    d = listing(q.strip(), year, event, port, type, severity, flag, page)
    if d is None:
        raise HTTPException(404)
    return _render(request, "maib_list.html", q=q, year=year, event=event, port=port, vtype=type, severity=severity, flag=flag,
                   severities=SEVERITIES, facets=facets(), **d)


@router.get("/maib/occurrence/{oid}", response_class=HTMLResponse)
def occurrence_page(request: Request, oid: str):
    if not ID.fullmatch(oid):
        raise HTTPException(404)
    d = occurrence(oid)
    if not d:
        raise HTTPException(404)
    return _render(request, "maib_occurrence.html", **d)
