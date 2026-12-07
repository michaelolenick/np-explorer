"""Environmental enforcement (EPA ECHO): /epa, /epa/search, /epa/facility/<id>, /epa/case/<id>, /epa/company/<name>, /epa/cases.

Tables are in schema epa (loader/epa.py): facilities (one row per FRS registry id, with inspection, violation and penalty
summaries), cases (federal civil and criminal enforcement cases), case_defendants, case_facilities, case_penalties,
inspections, informal_actions and defendant_totals (a rollup of cases by defendant name). Cross-links to companies, nonprofits,
lobbying and campaign money come from the xref engine (xlinks kinds epa_facility and epa_defendant, loader/xref.py).
Source: EPA Enforcement and Compliance History Online, https://echo.epa.gov (public domain).
"""
from __future__ import annotations

import re
from urllib.parse import quote, urlencode

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from app import db

router = APIRouter()
PER_PAGE = 50
RID = re.compile(r"[0-9]{6,15}")
AID = re.compile(r"[0-9A-Za-z_.-]{1,40}")
SOURCE = "https://echo.epa.gov/tools/data-downloads"
STATES = ("AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY "
          "PR VI GU AS MP").split()


def _ok(conn) -> bool:
    return conn.execute("SELECT to_regclass('epa.defendant_totals') AS t").fetchone()["t"] is not None


def _render(request: Request, template: str, **ctx) -> HTMLResponse:
    from app.main import render
    return render(request, template, epa=__import__(__name__, fromlist=["x"]), **ctx)


def company_url(name_norm: str) -> str:
    return "/epa/company/" + quote(name_norm, safe="")


def meta(conn) -> dict:
    return {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM epa.meta").fetchall()}


def hub() -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        m = meta(conn)
        totals = conn.execute("""SELECT (SELECT count(*) FROM epa.cases) AS cases, (SELECT count(*) FROM epa.defendant_totals) AS defendants,
              (SELECT coalesce(sum(penalty_assessed),0) FROM epa.cases) AS penalties,
              (SELECT min(fiscal_year) FROM epa.cases WHERE fiscal_year > 1970) AS y0, (SELECT max(fiscal_year) FROM epa.cases) AS y1,
              (SELECT count(*) FROM epa.informal_actions) AS informal""").fetchone()
        totals["facilities"] = int(m.get("n_facilities") or 0)
        totals["inspections"] = int(m.get("n_inspections") or 0)
        top_def = conn.execute("""SELECT name_norm, name, cases, first_year, last_year, penalties FROM epa.defendant_totals
                                  WHERE penalties IS NOT NULL ORDER BY penalties DESC LIMIT 25""").fetchall()
        top_fac = conn.execute("""SELECT registry_id, name, city, state, formal_count, total_penalties, qtrs_with_nc FROM epa.facilities
                                  WHERE total_penalties IS NOT NULL ORDER BY total_penalties DESC LIMIT 25""").fetchall()
        recent = conn.execute("""SELECT activity_id, case_name, state, fiscal_year, type, outcome, penalty_assessed FROM epa.cases
                                 WHERE status_date IS NOT NULL ORDER BY status_date DESC LIMIT 15""").fetchall()
        by_year = conn.execute("""SELECT fiscal_year AS y, count(*) AS n, sum(penalty_assessed) AS pen FROM epa.cases
                                  WHERE fiscal_year >= 2000 GROUP BY 1 ORDER BY 1 DESC""").fetchall()
        return {"totals": totals, "meta": m, "top_def": top_def, "top_fac": top_fac, "recent": recent, "by_year": by_year}


def search(q: str, state: str, page: int) -> dict:
    out = {"fac": [], "companies": [], "nfac": 0}
    q = q.strip()
    if len(q) < 3 and not state:
        return out
    with db.conn() as conn:
        if not _ok(conn):
            return out
        args: list = []
        where = []
        if q:
            where.append("lower(name) LIKE %s")
            args.append("%" + q.lower() + "%")
        if state:
            where.append("state = %s")
            args.append(state)
        w = " AND ".join(where)
        out["nfac"] = conn.execute(f"SELECT count(*) AS n FROM (SELECT 1 FROM epa.facilities WHERE {w} LIMIT 5000) z", args).fetchone()["n"]
        out["fac"] = conn.execute(f"""SELECT registry_id, name, city, state, inspection_count, formal_count, total_penalties, compliance_status
                                      FROM epa.facilities WHERE {w} ORDER BY total_penalties DESC NULLS LAST, inspection_count DESC NULLS LAST
                                      LIMIT {PER_PAGE} OFFSET {(page - 1) * PER_PAGE}""", args).fetchall()
        if q and page == 1:
            out["companies"] = conn.execute("""SELECT name_norm, name, cases, first_year, last_year, penalties FROM epa.defendant_totals
                                               WHERE name_norm LIKE %s ORDER BY penalties DESC NULLS LAST LIMIT 20""",
                                            ("%" + re.sub(r"[^a-z0-9]+", " ", q.lower()).strip() + "%",)).fetchall()
    return out


def facility(rid: str) -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        f = conn.execute("SELECT * FROM epa.facilities WHERE registry_id = %s", (rid,)).fetchone()
        if not f:
            return None
        cases = conn.execute("""SELECT c.activity_id, c.case_name, c.fiscal_year, c.type, c.outcome, c.penalty_assessed, c.status_date
                                FROM epa.case_facilities cf JOIN epa.cases c USING (activity_id) WHERE cf.registry_id = %s
                                ORDER BY c.fiscal_year DESC NULLS LAST LIMIT 50""", (rid,)).fetchall()
        insp = conn.execute("""SELECT program, program_id, type, monitor_types, statute, began, agency FROM epa.inspections
                               WHERE registry_id = %s ORDER BY began DESC NULLS LAST LIMIT 50""", (rid,)).fetchall()
        informal = conn.execute("""SELECT program, program_id, agency, type, achieved, statute FROM epa.informal_actions
                                   WHERE registry_id = %s ORDER BY achieved DESC NULLS LAST LIMIT 50""", (rid,)).fetchall()
        defs = conn.execute("""SELECT DISTINCT d.name_norm, d.name FROM epa.case_facilities cf JOIN epa.case_defendants d USING (activity_id)
                               WHERE cf.registry_id = %s LIMIT 20""", (rid,)).fetchall()
        return {"f": f, "cases": cases, "insp": insp, "informal": informal, "defs": defs, "meta": meta(conn)}


def case(aid: str) -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        c = conn.execute("SELECT * FROM epa.cases WHERE activity_id = %s", (aid,)).fetchone()
        if not c:
            return None
        defs = conn.execute("SELECT name, name_norm, in_complaint, in_settlement FROM epa.case_defendants WHERE activity_id = %s ORDER BY name", (aid,)).fetchall()
        facs = conn.execute("""SELECT cf.registry_id, cf.name, cf.city, cf.state, f.registry_id IS NOT NULL AS known FROM epa.case_facilities cf
                               LEFT JOIN epa.facilities f USING (registry_id) WHERE cf.activity_id = %s ORDER BY cf.name LIMIT 200""", (aid,)).fetchall()
        pen = conn.execute("SELECT * FROM epa.case_penalties WHERE activity_id = %s", (aid,)).fetchall()
        return {"c": c, "defs": defs, "facs": facs, "pen": pen, "meta": meta(conn)}


def company(key: str) -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        t = conn.execute("SELECT * FROM epa.defendant_totals WHERE name_norm = %s", (key,)).fetchone()
        if not t:
            return None
        cases = conn.execute("""SELECT c.activity_id, c.case_name, c.state, c.fiscal_year, c.type, c.outcome, c.penalty_assessed, c.cost_recovery
                                FROM epa.case_defendants d JOIN epa.cases c USING (activity_id) WHERE d.name_norm = %s
                                ORDER BY c.fiscal_year DESC NULLS LAST, c.penalty_assessed DESC NULLS LAST LIMIT 200""", (key,)).fetchall()
        facs = conn.execute("""SELECT DISTINCT cf.registry_id, cf.name, cf.city, cf.state FROM epa.case_defendants d
                               JOIN epa.case_facilities cf USING (activity_id) WHERE d.name_norm = %s ORDER BY cf.name LIMIT 100""", (key,)).fetchall()
        return {"t": t, "cases": cases, "facs": facs, "meta": meta(conn)}


def cases(year: str, state: str, q: str, page: int) -> dict:
    where, args = ["TRUE"], []
    if year.isdigit():
        where.append("fiscal_year = %s")
        args.append(int(year))
    if state:
        where.append("state = %s")
        args.append(state)
    if q.strip():
        where.append("(lower(case_name) LIKE %s OR lower(activity_name) LIKE %s)")
        args += ["%" + q.strip().lower() + "%"] * 2
    w = " AND ".join(where)
    with db.conn() as conn:
        if not _ok(conn):
            return {"rows": [], "total": 0, "pages": 1}
        total = conn.execute(f"SELECT count(*) AS n FROM epa.cases WHERE {w}", args).fetchone()["n"]
        rows = conn.execute(f"""SELECT activity_id, case_name, state, fiscal_year, type, outcome, penalty_assessed FROM epa.cases WHERE {w}
                                ORDER BY fiscal_year DESC NULLS LAST, penalty_assessed DESC NULLS LAST
                                LIMIT {PER_PAGE} OFFSET {(page - 1) * PER_PAGE}""", args).fetchall()
        years = [r["y"] for r in conn.execute("SELECT DISTINCT fiscal_year AS y FROM epa.cases WHERE fiscal_year >= 1990 ORDER BY 1 DESC").fetchall()]
    return {"rows": rows, "total": total, "pages": max(1, -(-total // PER_PAGE)), "years": years}


def qs(**kw) -> str:
    kw = {k: v for k, v in kw.items() if v not in (None, "", 1)}
    return ("?" + urlencode(kw)) if kw else ""


@router.get("/epa", response_class=HTMLResponse)
def hub_page(request: Request):
    d = hub()
    if d is None:
        raise HTTPException(404)
    return _render(request, "epa.html", states=STATES, **d)


@router.get("/epa/search", response_class=HTMLResponse)
def search_page(request: Request, q: str = Query("", max_length=100), state: str = Query("", max_length=2),
                page: int = Query(1, ge=1, le=100)):
    state = state.upper() if state.upper() in STATES else ""
    d = search(q, state, page)
    return _render(request, "epa_search.html", q=q, state=state, page=page, states=STATES,
                   pages=max(1, -(-d["nfac"] // PER_PAGE)), **d)


@router.get("/epa/cases", response_class=HTMLResponse)
def cases_page(request: Request, year: str = Query("", max_length=4), state: str = Query("", max_length=2),
               q: str = Query("", max_length=100), page: int = Query(1, ge=1, le=500)):
    state = state.upper() if state.upper() in STATES else ""
    d = cases(year, state, q, page)
    return _render(request, "epa_cases.html", year=year, state=state, q=q, page=page, states=STATES, **d)


@router.get("/epa/facility/{rid}", response_class=HTMLResponse)
def facility_page(request: Request, rid: str):
    if not RID.fullmatch(rid):
        raise HTTPException(404)
    d = facility(rid)
    if not d:
        raise HTTPException(404)
    return _render(request, "epa_facility.html", **d)


@router.get("/epa/case/{aid}", response_class=HTMLResponse)
def case_page(request: Request, aid: str):
    if not AID.fullmatch(aid):
        raise HTTPException(404)
    d = case(aid)
    if not d:
        raise HTTPException(404)
    return _render(request, "epa_case.html", **d)


@router.get("/epa/company/{key}", response_class=HTMLResponse)
def company_page(request: Request, key: str):
    if not key or len(key) > 200:
        raise HTTPException(404)
    d = company(key)
    if not d:
        raise HTTPException(404)
    return _render(request, "epa_company.html", **d)
