"""SBIR.gov awards (loader/sbir.py): /sbir (search, by agency, by state), /sbir/firm/<key>, /sbir/award/<id>.
Source: SBIR.gov award data, U.S. Small Business Administration (https://www.sbir.gov/data-resources), public data of the U.S. government."""
from __future__ import annotations

import os
import re
import sys
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from app import db

router = APIRouter()
PUBLIC = os.environ.get("SBIR_PUBLIC", "1") == "1"
DATA = "https://www.sbir.gov/data-resources"
SOURCE = ("SBIR.gov award data, U.S. Small Business Administration (" + DATA + "), public data of the U.S. government: every Small Business Innovation Research (SBIR) "
          "and Small Business Technology Transfer (STTR) award reported by the participating agencies. Amounts are the award amounts agencies report; an award is counted in "
          "the year it is dated. Contact and principal investigator names, telephone numbers and e-mail addresses are not stored.")
_ST = re.compile(r"^[A-Za-z]{2}$")
_AID = re.compile(r"^[0-9a-f]{16}$")


def firm_url(key) -> str:
    return "/sbir/firm/" + quote(key, safe="")


def sbir_search_url(text) -> str:
    return "https://www.sbir.gov/awards?keywords=" + quote(text or "", safe="")


def _render(request: Request, template: str, **ctx) -> HTMLResponse:
    from app.main import render
    return render(request, template, sbm=sys.modules[__name__], **ctx)


def _ok(conn) -> bool:
    return conn.execute("SELECT to_regclass('sbir.firms') IS NOT NULL AS t").fetchone()["t"]


def _gate():
    if not PUBLIC:
        raise HTTPException(404)


def overview() -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        t = conn.execute("""SELECT count(*) AS firms, sum(awards) AS awards, sum(total) AS total, min(first_year) AS first_year, max(last_year) AS last_year,
                                   (SELECT source_date FROM sbir.loads WHERE name = 'awards') AS source_date FROM sbir.firms""").fetchone()
        top = conn.execute("SELECT fkey, name, state, awards, total, last_year FROM sbir.firms ORDER BY total DESC, fkey LIMIT 15").fetchall()
        agencies = conn.execute("""SELECT agency, sum(awards) AS awards, sum(total) AS total, min(year) AS first_year, max(year) AS last_year
                                   FROM sbir.agency_year GROUP BY 1 ORDER BY 3 DESC""").fetchall()
        branches = conn.execute("""SELECT agency, branch, sum(awards) AS awards, sum(total) AS total FROM sbir.agency_year WHERE branch <> ''
                                   GROUP BY 1, 2 ORDER BY 4 DESC LIMIT 25""").fetchall()
        states = conn.execute("""SELECT state, count(*) AS firms, sum(awards) AS awards, sum(total) AS total FROM sbir.firms WHERE state IS NOT NULL
                                 GROUP BY 1 ORDER BY 4 DESC""").fetchall()
        years = conn.execute("SELECT year, sum(awards) AS awards, sum(total) AS total FROM sbir.agency_year GROUP BY 1 ORDER BY 1 DESC LIMIT 15").fetchall()
        agency_names = [r["agency"] for r in agencies]
    return {"totals": t, "top": top, "agencies": agencies, "branches": branches, "states": states, "years": years, "agency_names": agency_names}


def search(q: str, state: str | None, agency: str, year: int | None, limit: int = 100) -> dict:
    from loader.recalls import core
    out = {"firms": [], "awards": []}
    with db.conn() as conn:
        if not _ok(conn):
            return out
        q = q.strip()
        if q and not (agency or year):
            c = core(q)
            if len(c) >= 3:
                w, p = ["name_norm LIKE %(c)s"], {"c": c + "%", "lim": limit}
                if state:
                    w.append("state = %(st)s")
                    p["st"] = state
                out["firms"] = conn.execute(f"SELECT fkey, name, state, city, awards, total, last_year FROM sbir.firms WHERE {' AND '.join(w)} ORDER BY total DESC, fkey LIMIT %(lim)s", p).fetchall()
            if re.fullmatch(r"[A-Za-z0-9\-_/\.]{4,40}", q):
                out["awards"] = conn.execute("""SELECT aid, company, fkey, title, agency, phase, year, amount, state FROM sbir.awards WHERE contract = %s OR tracking = %s
                                                ORDER BY year DESC LIMIT 20""", (q, q)).fetchall()
            return out
        w, p = [], {"lim": limit}
        if q:
            c = core(q)
            if len(c) < 3:
                return out
            w.append("name_norm LIKE %(c)s")
            p["c"] = c + "%"
        if state:
            w.append("state = %(st)s")
            p["st"] = state
        if agency:
            w.append("agency = %(ag)s")
            p["ag"] = agency
        if year:
            w.append("year = %(yr)s")
            p["yr"] = year
        if not w:
            return out
        out["awards"] = conn.execute(f"""SELECT aid, company, fkey, title, agency, branch, phase, year, amount, state FROM sbir.awards WHERE {' AND '.join(w)}
                                         ORDER BY amount DESC NULLS LAST, aid LIMIT %(lim)s""", p).fetchall()
    return out


def firm(key: str) -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        f = conn.execute("SELECT * FROM sbir.firms WHERE fkey = %s", (key,)).fetchone()
        if not f:
            return None
        awards = conn.execute("""SELECT aid, title, agency, branch, phase, program, year, amount, contract FROM sbir.awards WHERE fkey = %s
                                 ORDER BY year DESC NULLS LAST, amount DESC NULLS LAST LIMIT 300""", (key,)).fetchall()
        by_agency = conn.execute("""SELECT agency, count(*) AS n, sum(amount) AS total, min(year) AS first_year, max(year) AS last_year FROM sbir.awards WHERE fkey = %s
                                    GROUP BY 1 ORDER BY 3 DESC NULLS LAST""", (key,)).fetchall()
        by_year = conn.execute("SELECT year, count(*) AS n, sum(amount) AS total FROM sbir.awards WHERE fkey = %s AND year IS NOT NULL GROUP BY 1 ORDER BY 1 DESC", (key,)).fetchall()
        fed = None
        if f["uei"]:
            r = conn.execute("SELECT 1 AS x FROM usa_awards WHERE recipient_uei = %s LIMIT 1", (f["uei"],)).fetchone()
            if r:
                fed = f["uei"]
    return {"f": f, "awards": awards, "by_agency": by_agency, "by_year": by_year, "fed": fed}


def award(aid: str) -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        a = conn.execute("SELECT * FROM sbir.awards WHERE aid = %s", (aid,)).fetchone()
        if not a:
            return None
        f = conn.execute("SELECT fkey, name, awards, total FROM sbir.firms WHERE fkey = %s", (a["fkey"],)).fetchone()
    return {"a": a, "f": f}


@router.get("/sbir", response_class=HTMLResponse)
def hub_page(request: Request, q: str = Query("", max_length=120), state: str = Query("", max_length=2), agency: str = Query("", max_length=120),
             year: int | None = Query(None, ge=1980, le=2100)):
    _gate()
    data = overview()
    if data is None:
        raise HTTPException(404)
    st = state.upper() if _ST.match(state) else None
    ag = agency if agency in data["agency_names"] else ""
    found = search(q, st, ag, year) if (q.strip() or st or ag or year) else None
    return _render(request, "sbir.html", q=q, state=st or "", agency=ag, year=year, found=found, **data)


@router.get("/sbir/firm/{key:path}", response_class=HTMLResponse)
def firm_page(request: Request, key: str):
    _gate()
    d = firm(key) if len(key) <= 300 else None
    if not d:
        raise HTTPException(404)
    return _render(request, "sbir_firm.html", **d)


@router.get("/sbir/award/{aid}", response_class=HTMLResponse)
def award_page(request: Request, aid: str):
    _gate()
    d = award(aid) if _AID.match(aid) else None
    if not d:
        raise HTTPException(404)
    return _render(request, "sbir_award.html", **d)
