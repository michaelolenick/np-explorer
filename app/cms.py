"""CMS Care Compare (loader/cms.py): /care (search nursing homes and hospitals), /care/nursing-homes/<ccn>, /care/hospitals/<ccn>,
/care/company/<key> (everything one owning company owns or manages) and /care/owner/<state>/<name> (an individual owner or manager).
Source: Centers for Medicare & Medicaid Services, Provider Data Catalog (https://data.cms.gov/provider-data/), public domain."""
from __future__ import annotations

import os
import re
import sys

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from app import db

router = APIRouter()
PUBLIC = os.environ.get("CMS_PUBLIC", "1") == "1"
SOURCE = ("Centers for Medicare & Medicaid Services, Care Compare (Provider Data Catalog, https://data.cms.gov/provider-data/) and the "
          "Medicare enrollment data (https://data.cms.gov/provider-characteristics/hospitals-and-other-facilities): ratings, inspections "
          "and citations, fines, staffing, owners and managers. Public data of the U.S. government.")
_STATE = re.compile(r"^[A-Za-z]{2}$")
_CCN = re.compile(r"^[0-9A-Za-z]{6}$")


def nh_url(ccn) -> str:
    return f"https://www.medicare.gov/care-compare/details/nursing-home/{ccn}"


def hosp_url(ccn) -> str:
    return f"https://www.medicare.gov/care-compare/details/hospital/{ccn}"


def _render(request: Request, template: str, /, **ctx) -> HTMLResponse:
    from app.main import render
    return render(request, template, cm=sys.modules[__name__], **ctx)


def _ok(conn) -> bool:
    return conn.execute("SELECT to_regclass('cms.nh_providers') IS NOT NULL AS t").fetchone()["t"]


def _gate():
    if not PUBLIC:
        raise HTTPException(404)


def overview() -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        t = conn.execute("""SELECT (SELECT count(*) FROM cms.nh_providers) AS nursing_homes, (SELECT count(*) FROM cms.hospitals) AS hospitals,
                                   (SELECT sum(fines_total) FROM cms.nh_providers) AS fines, (SELECT count(*) FROM cms.nh_deficiencies) AS citations,
                                   (SELECT count(*) FROM cms.owners) AS owners, (SELECT max(processed) FROM cms.nh_providers) AS processed""").fetchone()
        fined = conn.execute("""SELECT ccn, name, city, state, fines, fines_total, overall_rating, beds FROM cms.nh_providers
                                WHERE fines_total > 0 ORDER BY fines_total DESC LIMIT 15""").fetchall()
        chains = conn.execute("""SELECT key, name, nursing_homes, hospitals, beds, fines_total FROM cms.companies
                                 WHERE nursing_homes >= 5 ORDER BY nursing_homes DESC LIMIT 15""").fetchall()
    return {"totals": t, "fined": fined, "chains": chains}


def search(q: str, state: str | None, limit: int = 100) -> dict:
    from loader.recalls import core
    q = q.strip()
    out = {"nh": [], "hosp": [], "companies": []}
    if not q and not state:
        return out
    with db.conn() as conn:
        if not _ok(conn):
            return out
        if q.isdigit() or _CCN.match(q) and any(ch.isdigit() for ch in q):
            ccn = q.zfill(6)
            out["nh"] = conn.execute("SELECT ccn, name, city, state, beds, overall_rating, fines_total FROM cms.nh_providers WHERE ccn = %s", (ccn,)).fetchall()
            out["hosp"] = conn.execute("SELECT ccn, name, city, state, hospital_type, overall_rating FROM cms.hospitals WHERE ccn = %s", (ccn,)).fetchall()
            return out
        c = core(q) if q else ""
        if q and len(c) < 3:
            return out
        w, p = [], {"lim": limit}
        if q:
            w.append("(upper(name) LIKE %(q)s OR lower(city) = %(city)s)")
            p["q"], p["city"] = q.upper() + "%", q.lower()
        if state:
            w.append("state = %(st)s")
            p["st"] = state
        where = " AND ".join(w)
        out["nh"] = conn.execute(f"""SELECT ccn, name, city, state, beds, overall_rating, fines_total FROM cms.nh_providers WHERE {where}
                                     ORDER BY beds DESC NULLS LAST LIMIT %(lim)s""", p).fetchall()
        out["hosp"] = conn.execute(f"""SELECT ccn, name, city, state, hospital_type, overall_rating FROM cms.hospitals WHERE {where}
                                       ORDER BY name LIMIT %(lim)s""", p).fetchall()
        if q:
            out["companies"] = conn.execute("""SELECT key, name, nursing_homes, hospitals, beds, fines_total FROM cms.companies
                                               WHERE key LIKE %s ORDER BY nursing_homes + hospitals DESC LIMIT 25""", (c + "%",)).fetchall()
    return out


def _owners(conn, kind: str, ccn: str):
    return conn.execute("""SELECT name, owner_kind, role, pct, pct_text, since, owner_type, flags, name_norm FROM cms.owners
                           WHERE facility_kind = %s AND ccn = %s ORDER BY owner_kind DESC, pct DESC NULLS LAST, name""", (kind, ccn)).fetchall()


def nursing_home(ccn: str) -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        p = conn.execute("SELECT * FROM cms.nh_providers WHERE ccn = %s", (ccn,)).fetchone()
        if not p:
            return None
        pen = conn.execute("""SELECT * FROM cms.nh_penalties WHERE ccn = %s ORDER BY penalty_date DESC NULLS LAST, amount DESC NULLS LAST LIMIT 100""", (ccn,)).fetchall()
        defs = conn.execute("""SELECT survey_date, survey_type, category, tag, description, scope_severity, corrected, standard, complaint, infection_control
                               FROM cms.nh_deficiencies WHERE ccn = %s ORDER BY survey_date DESC NULLS LAST, scope_severity DESC NULLS LAST LIMIT 150""", (ccn,)).fetchall()
        n_defs = conn.execute("SELECT count(*) AS n FROM cms.nh_deficiencies WHERE ccn = %s", (ccn,)).fetchone()["n"]
        owners = _owners(conn, "nh", ccn)
        chain = conn.execute("""SELECT ccn, name, city, state, overall_rating, fines_total FROM cms.nh_providers WHERE chain_id = %s AND ccn <> %s
                                ORDER BY beds DESC NULLS LAST LIMIT 40""", (p["chain_id"], ccn)).fetchall() if p["chain_id"] else []
    return {"p": p, "penalties": pen, "defs": defs, "n_defs": n_defs, "owners": owners, "chain": chain}


def hospital(ccn: str) -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        h = conn.execute("SELECT * FROM cms.hospitals WHERE ccn = %s", (ccn,)).fetchone()
        if not h:
            return None
        readm = conn.execute("SELECT * FROM cms.hosp_readmissions WHERE ccn = %s ORDER BY excess_ratio DESC NULLS LAST", (ccn,)).fetchall()
        owners = _owners(conn, "hospital", ccn)
    return {"h": h, "readm": readm, "owners": owners}


def company(key: str) -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        c = conn.execute("SELECT * FROM cms.companies WHERE key = %s", (key,)).fetchone()
        if not c:
            return None
        nh = conn.execute("""SELECT DISTINCT ON (p.ccn) p.ccn, p.name, p.city, p.state, p.beds, p.overall_rating, p.fines_total, o.role, o.pct_text
                             FROM cms.owners o JOIN cms.nh_providers p ON p.ccn = o.ccn
                             WHERE o.facility_kind = 'nh' AND o.owner_kind = 'org' AND o.name_norm = %s ORDER BY p.ccn LIMIT 500""", (key,)).fetchall()
        hs = conn.execute("""SELECT DISTINCT ON (h.ccn) h.ccn, h.name, h.city, h.state, h.hospital_type, h.overall_rating, o.role, o.pct_text
                             FROM cms.owners o JOIN cms.hospitals h ON h.ccn = o.ccn
                             WHERE o.facility_kind = 'hospital' AND o.owner_kind = 'org' AND o.name_norm = %s ORDER BY h.ccn LIMIT 500""", (key,)).fetchall()
    return {"c": c, "nh": sorted(nh, key=lambda r: -(r["beds"] or 0)), "hosp": sorted(hs, key=lambda r: r["name"] or "")}


def owner(state: str, norm: str) -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        rows = conn.execute("""SELECT o.facility_kind, o.ccn, o.facility_name, o.city, o.state, o.name, o.role, o.pct_text, o.since FROM cms.owners o
                               WHERE o.owner_kind = 'person' AND o.name_norm = %s AND o.state = %s ORDER BY o.facility_name LIMIT 300""",
                            (norm, state)).fetchall()
    return {"rows": rows, "name": rows[0]["name"], "state": state, "norm": norm} if rows else None


@router.get("/care", response_class=HTMLResponse)
def hub_page(request: Request, q: str = Query("", max_length=120), state: str = Query("", max_length=2)):
    _gate()
    data = overview()
    if data is None:
        raise HTTPException(404)
    st = state.upper() if _STATE.match(state) else None
    found = search(q, st) if q.strip() or st else None
    return _render(request, "care.html", q=q, state=st or "", found=found, **data)


@router.get("/care/nursing-homes/{ccn}", response_class=HTMLResponse)
def nh_page(request: Request, ccn: str):
    _gate()
    d = nursing_home(ccn) if _CCN.match(ccn) else None
    if not d:
        raise HTTPException(404)
    return _render(request, "nursing_home.html", **d)


@router.get("/care/hospitals/{ccn}", response_class=HTMLResponse)
def hospital_page(request: Request, ccn: str):
    _gate()
    d = hospital(ccn) if _CCN.match(ccn) else None
    if not d:
        raise HTTPException(404)
    return _render(request, "care_hospital.html", **d)


@router.get("/care/company/{key:path}", response_class=HTMLResponse)
def company_page(request: Request, key: str):
    _gate()
    d = company(key)
    if not d:
        raise HTTPException(404)
    return _render(request, "care_company.html", **d)


@router.get("/care/owner/{state}/{norm:path}", response_class=HTMLResponse)
def owner_page(request: Request, state: str, norm: str):
    _gate()
    d = owner(state.upper(), norm) if _STATE.match(state) else None
    if not d:
        raise HTTPException(404)
    return _render(request, "care_owner.html", **d)
