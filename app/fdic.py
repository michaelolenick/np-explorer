"""FDIC-insured banks (loader/fdic.py): /banks (search and the biggest banks), /banks/<cert> (profile, financial history,
branches, failure record, holding company, cross-links) and /banks/failures. Amounts are thousands of dollars as the FDIC reports
them. Source: FDIC BankFind Suite, https://banks.data.fdic.gov (public data of the Federal Deposit Insurance Corporation)."""
from __future__ import annotations

import os
import re
import sys

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from app import db

router = APIRouter()
PUBLIC = os.environ.get("FDIC_PUBLIC", "1") == "1"
SOURCE = ("FDIC BankFind Suite (https://banks.data.fdic.gov): institutions, branches, quarterly Call Report highlights, failures and "
          "the annual Summary of Deposits, from the FDIC's public API. Amounts are in thousands of dollars as the FDIC reports them.")
API_DOCS = "https://api.fdic.gov/banks/docs/"
_STATE = re.compile(r"^[A-Za-z]{2}$")


def detail_url(cert) -> str:
    return f"https://banks.data.fdic.gov/bankfind-suite/bankfind/details/{cert}"


def _render(request: Request, template: str, **ctx) -> HTMLResponse:
    from app.main import render
    return render(request, template, fd=sys.modules[__name__], **ctx)


def _ok(conn) -> bool:
    return conn.execute("SELECT to_regclass('fdic.institutions') IS NOT NULL AS t").fetchone()["t"]


def _gate():
    if not PUBLIC:
        raise HTTPException(404)


def overview() -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        t = conn.execute("""SELECT count(*) FILTER (WHERE active) AS active, count(*) FILTER (WHERE NOT active) AS closed,
                                   sum(asset) FILTER (WHERE active) AS assets, sum(deposits) FILTER (WHERE active) AS deposits,
                                   sum(offices) FILTER (WHERE active) AS offices, max(repdte) AS repdte FROM fdic.institutions""").fetchone()
        t["failures"] = conn.execute("SELECT count(*) AS n FROM fdic.failures").fetchone()["n"]
        t["loaded"] = conn.execute("SELECT max(loaded) AS d FROM fdic.loads").fetchone()["d"]
        top = conn.execute("""SELECT cert, name, city, state, asset, deposits, offices, holding_company, roa FROM fdic.institutions
                              WHERE active AND asset IS NOT NULL ORDER BY asset DESC LIMIT 25""").fetchall()
        recent = conn.execute("""SELECT id, cert, name, city, state, faildate, deposits, assets, cost FROM fdic.failures
                                 ORDER BY faildate DESC NULLS LAST LIMIT 10""").fetchall()
    return {"totals": t, "top": top, "recent": recent}


def search(q: str, state: str | None, limit: int = 100) -> list[dict]:
    from loader.recalls import core
    where, params = [], {"lim": limit}
    q = q.strip()
    if q.isdigit() and len(q) <= 6:
        where.append("cert = %(cert)s")
        params["cert"] = int(q)
    elif q:
        c = core(q)
        if len(c) < 3:
            return []
        where.append("(name_core LIKE %(q)s OR lower(city) = %(city)s)")
        params["q"] = c + "%"
        params["city"] = q.lower()
    if state:
        where.append("state = %(st)s")
        params["st"] = state
    if not where:
        return []
    with db.conn() as conn:
        if not _ok(conn):
            return []
        return conn.execute(f"""SELECT cert, name, city, state, asset, deposits, offices, active, holding_company, inactive_since
                                FROM fdic.institutions WHERE {" AND ".join(where)}
                                ORDER BY active DESC, asset DESC NULLS LAST, name LIMIT %(lim)s""", params).fetchall()


def bank(cert: int) -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        b = conn.execute("SELECT * FROM fdic.institutions WHERE cert = %s", (cert,)).fetchone()
        if not b:
            return None
        fin = conn.execute("""SELECT * FROM fdic.financials WHERE cert = %s AND (extract(month FROM repdte) = 12 OR repdte = (
                                  SELECT max(repdte) FROM fdic.financials WHERE cert = %s)) ORDER BY repdte DESC LIMIT 40""",
                           (cert, cert)).fetchall()
        branches = conn.execute("""SELECT l.*, s.deposits AS sod_deposits, s.year AS sod_year FROM fdic.locations l
                                   LEFT JOIN fdic.sod s ON s.uninum = l.uninum AND s.year = (SELECT max(year) FROM fdic.sod)
                                   WHERE l.cert = %s ORDER BY s.deposits DESC NULLS LAST, l.main_office DESC NULLS LAST, l.state, l.city
                                   LIMIT 300""", (cert,)).fetchall()
        n_branches = conn.execute("SELECT count(*) AS n FROM fdic.locations WHERE cert = %s", (cert,)).fetchone()["n"]
        failure = conn.execute("SELECT * FROM fdic.failures WHERE cert = %s ORDER BY faildate DESC LIMIT 1", (cert,)).fetchone()
        siblings = conn.execute("""SELECT cert, name, city, state, asset, active FROM fdic.institutions
                                   WHERE hc_rssd = %s AND cert <> %s AND hc_rssd NOT IN ('0', '') ORDER BY asset DESC NULLS LAST LIMIT 40""",
                                (b["hc_rssd"], cert)).fetchall() if b["hc_rssd"] else []
        gleif = None
        if b["lei"] and conn.execute("SELECT to_regclass('gleif.entities') IS NOT NULL AS t").fetchone()["t"]:
            gleif = conn.execute("SELECT lei, name FROM gleif.entities WHERE lei = %s", (b["lei"],)).fetchone()
        enf = conn.execute("""SELECT title, issued, terminated, respondents, cmp_total, restitution_total, action_type, docket, file_url FROM fdic.enforcement
                              WHERE cert = %s ORDER BY issued DESC NULLS LAST LIMIT 100""", (cert,)).fetchall() \
            if conn.execute("SELECT to_regclass('fdic.enforcement') IS NOT NULL AS t").fetchone()["t"] else []
        acquired = conn.execute("""SELECT id, cert, name, faildate FROM fdic.failures WHERE acquirer = %s AND acquirer_state IS NOT DISTINCT FROM %s
                                   ORDER BY faildate DESC LIMIT 25""", (b["name"], b["state"])).fetchall()
    return {"b": b, "fin": fin, "branches": branches, "n_branches": n_branches, "failure": failure, "siblings": siblings,
            "gleif": gleif, "acquired": acquired, "enforcement": enf}


def failures(year: int | None, page: int, per: int = 100) -> dict:
    with db.conn() as conn:
        if not _ok(conn):
            return {"rows": [], "total": 0, "years": []}
        where, params = "", []
        if year:
            where, params = "WHERE extract(year FROM faildate) = %s", [year]
        total = conn.execute(f"SELECT count(*) AS n FROM fdic.failures {where}", params).fetchone()["n"]
        rows = conn.execute(f"""SELECT f.*, i.name AS inst_name FROM fdic.failures f LEFT JOIN fdic.institutions i ON i.cert = f.cert {where}
                                ORDER BY f.cost DESC NULLS LAST, f.faildate DESC LIMIT %s OFFSET %s""", params + [per, (page - 1) * per]).fetchall()
        years = conn.execute("""SELECT extract(year FROM faildate)::int AS y, count(*) AS n, sum(cost) AS cost FROM fdic.failures
                                WHERE faildate IS NOT NULL GROUP BY 1 ORDER BY 1 DESC""").fetchall()
    return {"rows": rows, "total": total, "years": years}


@router.get("/banks", response_class=HTMLResponse)
def hub_page(request: Request, q: str = Query("", max_length=120), state: str = Query("", max_length=2)):
    _gate()
    data = overview()
    if data is None:
        raise HTTPException(404)
    st = state.upper() if _STATE.match(state) else None
    found = search(q, st) if q.strip() or st else None
    return _render(request, "banks.html", q=q, state=st or "", found=found, **data)


@router.get("/banks/failures", response_class=HTMLResponse)
def failures_page(request: Request, year: int = Query(0, ge=0, le=2100), page: int = Query(1, ge=1, le=200)):
    _gate()
    d = failures(year or None, page)
    return _render(request, "bank_failures.html", year=year, page=page, **d)


@router.get("/banks/{cert}", response_class=HTMLResponse)
def bank_page(request: Request, cert: int):
    _gate()
    d = bank(cert)
    if not d:
        raise HTTPException(404)
    return _render(request, "bank.html", **d)
