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
        report_slug = None
        if o["published_report_website_link"]:
            r = conn.execute("SELECT slug FROM maib.documents WHERE link = %s", ("/" + o["published_report_website_link"].split("gov.uk/", 1)[-1].strip("/"),)).fetchone() \
                if "gov.uk/" in o["published_report_website_link"] and conn.execute("SELECT to_regclass('maib.documents') AS t").fetchone()["t"] else None
            report_slug = r["slug"] if r else None
        same_event = conn.execute("""SELECT occurrence_id, local_date_main_event AS month, short_description AS summary FROM maib.occurrences
                                  WHERE main_event_l1 = %s AND coalesce(main_event_l2,'') = coalesce(%s,'') AND occurrence_id <> %s
                                  ORDER BY local_date_main_event DESC LIMIT 8""", (o["main_event_l1"], o["main_event_l2"], oid)).fetchall()
    by_vessel: dict = {}
    for p in people:
        by_vessel.setdefault(p["vessel_profile_id"], []).append(p)
    return {"o": o, "report_slug": report_slug, "vessels": vessels, "by_vessel": by_vessel, "same_port": same_port, "same_event": same_event,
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


# --- the reports and everything else the MAIB publishes (loader/maib_reports.py) ------------------------------------------
FORMAT_LABEL = {"maib_report": "Investigation report", "news_story": "News", "research": "Research", "corporate_report": "Corporate report",
                "guidance": "Guidance", "policy_paper": "Policy paper", "document_collection": "Collection"}
KIND_LABEL = {"vessel": "Vessels", "company": "Companies and organisations", "person": "People"}


def _docs_ok(conn) -> bool:
    return conn.execute("SELECT to_regclass('maib.documents') AS t").fetchone()["t"] is not None


def _slug_of_url(url: str | None) -> str | None:
    if not url:
        return None
    return re.sub(r"[^a-z0-9-]+", "-", url.rstrip("/").split("/")[-1].lower()) or None


def _reasons_ok(conn) -> bool:
    return conn.execute("SELECT to_regclass('maib.document_reasons') AS t").fetchone()["t"] is not None


def reports(q: str, fmt: str, year: str, vtype: str, page: int, reason: str = "") -> dict | None:
    where, args = ["d.slug IS NOT NULL"], []
    if reason:
        where.append("EXISTS (SELECT 1 FROM maib.document_reasons r WHERE r.link = d.link AND r.reason = %s)")
        args.append(reason)
    if fmt:
        where.append("d.format = %s")
        args.append(fmt)
    if year.isdigit():
        where.append("extract(year FROM coalesce(d.date_of_occurrence, d.published::date)) = %s")
        args.append(int(year))
    if vtype:
        where.append("%s = ANY(d.vessel_types)")
        args.append(vtype)
    if q:
        where.append("""(d.title ILIKE %s OR d.description ILIKE %s OR EXISTS (SELECT 1 FROM maib.entities e WHERE e.link = d.link AND e.name ILIKE %s))""")
        args += [f"%{q}%"] * 3
    w = " AND ".join(where)
    with db.conn() as conn:
        if not _docs_ok(conn):
            return None
        total = conn.execute(f"SELECT count(*) AS n FROM maib.documents d WHERE {w}", args).fetchone()["n"]
        rows = conn.execute(f"""SELECT d.slug, d.title, d.format, d.description, d.published, d.date_of_occurrence, d.report_type, d.vessel_types,
                  (SELECT count(*) FROM maib.entities e WHERE e.link = d.link) AS n_entities
                  FROM maib.documents d WHERE {w} ORDER BY coalesce(d.date_of_occurrence, d.published::date) DESC, d.slug
                  LIMIT %s OFFSET %s""", args + [PER_PAGE, (max(page, 1) - 1) * PER_PAGE]).fetchall()
        fmts = conn.execute("SELECT format, count(*) AS n FROM maib.documents GROUP BY 1 ORDER BY 2 DESC").fetchall()
        types = conn.execute("SELECT DISTINCT unnest(vessel_types) AS k FROM maib.documents ORDER BY 1").fetchall()
        years = conn.execute("SELECT DISTINCT extract(year FROM coalesce(date_of_occurrence, published::date))::int AS y FROM maib.documents ORDER BY 1 DESC").fetchall()
    return {"total": total, "rows": rows, "page": max(page, 1), "pages": max(1, -(-total // PER_PAGE)), "fmts": fmts,
            "types": [r["k"] for r in types], "years": [r["y"] for r in years if r["y"]]}


def _reason_defs() -> dict:
    from loader.maib_reasons import REASONS
    return {s: {"slug": s, "label": l, "group": g} for s, l, g, _ in REASONS}


def reasons_hub() -> dict | None:
    """Every reason with the number of documents (and of full investigation reports with it in their conclusions)."""
    defs = _reason_defs()
    with db.conn() as conn:
        if not _docs_ok(conn) or not _reasons_ok(conn):
            return None
        counts = {r["reason"]: r for r in conn.execute("""SELECT reason, count(*) AS docs, count(*) FILTER (WHERE basis = 'conclusions') AS concl
                 FROM maib.document_reasons GROUP BY 1""").fetchall()}
        tot = conn.execute("""SELECT count(DISTINCT link) AS with_reason, (SELECT count(*) FROM maib.documents WHERE slug IS NOT NULL) AS docs,
                 (SELECT count(DISTINCT link) FROM maib.document_reasons WHERE basis = 'conclusions') AS concl_docs FROM maib.document_reasons""").fetchone()
        pairs = conn.execute("""SELECT a.reason AS a, b.reason AS b, count(*) AS n FROM maib.document_reasons a
                 JOIN maib.document_reasons b ON a.link = b.link AND a.reason < b.reason GROUP BY 1, 2 ORDER BY 3 DESC LIMIT 12""").fetchall()
    groups: dict[str, list] = {}
    for slug, d in defs.items():
        c = counts.get(slug)
        if c:
            groups.setdefault(d["group"], []).append({**d, "docs": c["docs"], "concl": c["concl"]})
    for g in groups.values():
        g.sort(key=lambda x: -x["docs"])
    return {"groups": dict(sorted(groups.items(), key=lambda kv: -sum(x["docs"] for x in kv[1]))), "tot": tot,
            "pairs": [{"a": defs[p["a"]], "b": defs[p["b"]], "n": p["n"]} for p in pairs]}


def reason(slug: str, page: int, basis: str) -> dict | None:
    defs = _reason_defs()
    if slug not in defs:
        return None
    where, args = ["r.reason = %s", "d.slug IS NOT NULL"], [slug]
    if basis in ("conclusions", "text"):
        where.append("r.basis = %s")
        args.append(basis)
    w = " AND ".join(where)
    with db.conn() as conn:
        if not _docs_ok(conn) or not _reasons_ok(conn):
            return None
        total = conn.execute(f"SELECT count(*) AS n FROM maib.document_reasons r JOIN maib.documents d USING (link) WHERE {w}", args).fetchone()["n"]
        rows = conn.execute(f"""SELECT d.slug, d.title, d.format, d.description, d.published, d.date_of_occurrence, d.vessel_types, r.basis, r.hits, r.evidence,
                  (SELECT string_agg(o.reason, ',' ORDER BY o.basis, o.hits DESC) FROM maib.document_reasons o WHERE o.link = d.link AND o.reason <> r.reason) AS others
                  FROM maib.document_reasons r JOIN maib.documents d USING (link) WHERE {w}
                  ORDER BY coalesce(d.date_of_occurrence, d.published::date) DESC, d.slug LIMIT %s OFFSET %s""",
                            args + [PER_PAGE, (max(page, 1) - 1) * PER_PAGE]).fetchall()
        alongside = conn.execute("""SELECT b.reason, count(*) AS n FROM maib.document_reasons a JOIN maib.document_reasons b
                 ON a.link = b.link AND b.reason <> a.reason WHERE a.reason = %s GROUP BY 1 ORDER BY 2 DESC LIMIT 8""", (slug,)).fetchall()
        by_year = conn.execute("""SELECT extract(year FROM coalesce(d.date_of_occurrence, d.published::date))::int AS y, count(*) AS n
                 FROM maib.document_reasons r JOIN maib.documents d USING (link) WHERE r.reason = %s GROUP BY 1 ORDER BY 1 DESC LIMIT 12""", (slug,)).fetchall()
    return {"r": defs[slug], "defs": defs, "basis": basis, "total": total, "rows": rows, "page": max(page, 1), "pages": max(1, -(-total // PER_PAGE)),
            "alongside": [{**defs[a["reason"]], "n": a["n"]} for a in alongside], "by_year": [y for y in by_year if y["y"]]}


def report(slug: str) -> dict | None:
    with db.conn() as conn:
        if not _docs_ok(conn):
            return None
        d = conn.execute("SELECT * FROM maib.documents WHERE slug = %s", (slug,)).fetchone()
        if not d:
            return None
        files = conn.execute("SELECT url, title, content_type, bytes FROM maib.document_files WHERE link = %s ORDER BY content_type, title", (d["link"],)).fetchall()
        ents = conn.execute("SELECT kind, name, name_key, role, detail FROM maib.entities WHERE link = %s ORDER BY kind, id", (d["link"],)).fetchall()
        keys = [e["name_key"] for e in ents if e["name_key"]]
        counts = {}
        if keys:
            for r in conn.execute("""SELECT kind, name_key, count(DISTINCT link) AS n FROM maib.entities WHERE name_key = ANY(%s) GROUP BY 1, 2""", (keys,)).fetchall():
                counts[(r["kind"], r["name_key"])] = r["n"]
        reasons = []
        if _reasons_ok(conn):
            reasons = conn.execute("""SELECT r.reason, r.basis, r.hits, r.evidence,
                         (SELECT count(*) FROM maib.document_reasons o WHERE o.reason = r.reason) AS n_docs
                         FROM maib.document_reasons r WHERE r.link = %s ORDER BY (r.basis = 'conclusions') DESC, r.hits DESC""", (d["link"],)).fetchall()
        occ = conn.execute("SELECT occurrence_id, short_description, local_date_main_event AS month FROM maib.occurrences WHERE published_report_website_link LIKE %s LIMIT 5",
                           ("%" + d["link"],)).fetchall()
        try:
            links = conn.execute("""SELECT dst_kind, dst_key, dst_name, how FROM xlinks WHERE src_kind = 'maib_report' AND src_key = %s ORDER BY dst_kind, dst_name""", (slug,)).fetchall()
        except Exception:  # noqa: BLE001
            links = []
    from app import xlinks
    matched = []
    for l in links:
        dataset, label, url = xlinks.SOURCES.get(l["dst_kind"], ("", l["dst_kind"], lambda k: "#"))
        matched.append({"dataset": dataset, "label": label, "name": l["dst_name"], "url": url(l["dst_key"]), "how": l["how"]})
    groups = {k: [] for k in KIND_LABEL}
    for e in ents:
        groups[e["kind"]].append({**e, "n_reports": counts.get((e["kind"], e["name_key"]), 1),
                                  "url": f"/maib/entity/{e['kind']}/{_enc(e['name_key'])}" if e["name_key"] else None,
                                  "who": _who(e["name"]) if e["kind"] == "person" else None})
    defs = _reason_defs()
    return {"d": d, "files": files, "groups": groups, "label": FORMAT_LABEL.get(d["format"], d["format"]), "matched": matched, "occ": occ,
            "reasons": [{**defs[r["reason"]], **r} for r in reasons if r["reason"] in defs]}


def _enc(k: str) -> str:
    from urllib.parse import quote
    return quote(k, safe="")


def _who(name: str) -> str:
    from urllib.parse import quote_plus
    return "/who?q=" + quote_plus(name)


def entity(kind: str, key: str) -> dict | None:
    if kind not in KIND_LABEL:
        return None
    with db.conn() as conn:
        if not _docs_ok(conn):
            return None
        rows = conn.execute("""SELECT d.slug, d.title, d.format, d.date_of_occurrence, d.published, e.name, e.role, e.detail
                               FROM maib.entities e JOIN maib.documents d USING (link) WHERE e.kind = %s AND e.name_key = %s
                               ORDER BY coalesce(d.date_of_occurrence, d.published::date) DESC""", (kind, key)).fetchall()
        if not rows:
            return None
        matched = []
        if kind == "company":
            try:
                from app import xlinks
                for l in conn.execute("""SELECT DISTINCT dst_kind, dst_key, dst_name FROM xlinks WHERE src_kind = 'maib_report' AND linker = 'maib'
                                         AND how LIKE %s LIMIT 40""", (f"%({rows[0]['name']};%",)).fetchall():
                    dataset, label, url = xlinks.SOURCES.get(l["dst_kind"], ("", l["dst_kind"], lambda k: "#"))
                    matched.append({"dataset": dataset, "label": label, "name": l["dst_name"], "url": url(l["dst_key"])})
            except Exception:  # noqa: BLE001
                matched = []
    name = max((r["name"] for r in rows), key=len)
    return {"kind": kind, "label": KIND_LABEL[kind], "name": name, "rows": rows, "matched": matched,
            "who": _who(name) if kind == "person" else None, "search": "/search?q=" + __import__("urllib.parse", fromlist=["x"]).quote_plus(name)}


def entities(kind: str, q: str, page: int) -> dict | None:
    if kind not in ("vessel", "company"):
        kind = "company"
    where, args = ["e.kind = %s", "e.name_key IS NOT NULL"], [kind]
    if q:
        where.append("e.name ILIKE %s")
        args.append(f"%{q}%")
    w = " AND ".join(where)
    with db.conn() as conn:
        if not _docs_ok(conn):
            return None
        total = conn.execute(f"SELECT count(DISTINCT e.name_key) AS n FROM maib.entities e WHERE {w}", args).fetchone()["n"]
        rows = conn.execute(f"""SELECT e.name_key, (array_agg(e.name ORDER BY length(e.name) DESC))[1] AS name, count(DISTINCT e.link) AS reports,
                   string_agg(DISTINCT nullif(e.role, ''), ', ') AS roles, max(e.detail) AS detail,
                   EXISTS (SELECT 1 FROM xlinks x JOIN maib.documents d ON d.slug = x.src_key
                           WHERE x.src_kind = 'maib_report' AND d.link = ANY(array_agg(e.link))) AS matched
                   FROM maib.entities e WHERE {w} GROUP BY e.name_key ORDER BY count(DISTINCT e.link) DESC, 2
                   LIMIT %s OFFSET %s""", args + [PER_PAGE, (max(page, 1) - 1) * PER_PAGE]).fetchall()
    return {"kind": kind, "q": q, "total": total, "rows": rows, "page": max(page, 1), "pages": max(1, -(-total // PER_PAGE))}


@router.get("/maib/entities", response_class=HTMLResponse)
def entities_page(request: Request, kind: str = Query("company", max_length=10), q: str = Query("", max_length=100), page: int = Query(1, ge=1, le=500)):
    data = entities(kind, q, page)
    if data is None:
        raise HTTPException(404)
    return _render(request, "maib_entities.html", **data)


@router.get("/maib/reports", response_class=HTMLResponse)
def reports_page(request: Request, q: str = Query("", max_length=100), format: str = Query("", max_length=30),
                 year: str = Query("", max_length=4), type: str = Query("", max_length=80), page: int = Query(1, ge=1, le=100),
                 reason: str = Query("", max_length=40)):
    d = reports(q.strip(), format, year, type, page, reason if re.fullmatch(r"[a-z-]{1,40}", reason) else "")
    if d is None:
        raise HTTPException(404)
    defs = _reason_defs()
    return _render(request, "maib_reports.html", q=q, fmt=format, year=year, vtype=type, labels=FORMAT_LABEL, reason=reason if reason in defs else "",
                   defs=defs, **d)


@router.get("/maib/reasons", response_class=HTMLResponse)
def reasons_page(request: Request):
    d = reasons_hub()
    if d is None:
        raise HTTPException(404)
    return _render(request, "maib_reasons.html", **d)


@router.get("/maib/reason/{slug}", response_class=HTMLResponse)
def reason_page(request: Request, slug: str, page: int = Query(1, ge=1, le=100), basis: str = Query("", max_length=12)):
    if not re.fullmatch(r"[a-z-]{1,40}", slug):
        raise HTTPException(404)
    d = reason(slug, page, basis)
    if not d:
        raise HTTPException(404)
    return _render(request, "maib_reason.html", **d)


@router.get("/maib/report/{slug}", response_class=HTMLResponse)
def report_page(request: Request, slug: str):
    if not re.fullmatch(r"[a-z0-9-]{1,300}", slug):
        raise HTTPException(404)
    d = report(slug)
    if not d:
        raise HTTPException(404)
    return _render(request, "maib_report.html", kind_labels=KIND_LABEL, **d)


@router.get("/maib/entity/{kind}/{key:path}", response_class=HTMLResponse)
def entity_page(request: Request, kind: str, key: str):
    d = entity(kind, key)
    if not d:
        raise HTTPException(404)
    d["ename"] = d.pop("name")          # not "name": render() has an argument of that name (it caused a 500 on every entity page)
    return _render(request, "maib_entity.html", **d)
