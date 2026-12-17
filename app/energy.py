"""Utility and energy dockets: /energy (FERC eLibrary and state public utility commissions).

FERC tables are in schema ferc (loader/ferc.py): documents (one per filing or issuance), doc_dockets, doc_parties, dockets and parties
(rollups). State commission dockets are in schema puc (loader/puc.py): dockets, parties and sources (which commissions are covered and how).
Cross-links to companies, lobbying and campaign records come from the xref engine (xlinks kind ferc_party, loader/xref.py).
Sources: FERC eLibrary, https://elibrary.ferc.gov (US government record); each state commission's public docket system.
"""
from __future__ import annotations

import re
import time
from urllib.parse import quote, urlencode

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from app import db

router = APIRouter()
PER_PAGE = 50
DOCKET = re.compile(r"[A-Za-z0-9._-]{2,30}")
STATE = re.compile(r"[A-Za-z]{2}")
PREFIX = {"ER": "Electric rates and tariffs", "EL": "Electric complaints and investigations", "ES": "Electric securities and debt",
          "EC": "Electric mergers and acquisitions", "QF": "Qualifying facilities (PURPA)", "CP": "Gas pipeline construction certificates",
          "RP": "Gas pipeline rates", "PF": "Pre-filing reviews", "P": "Hydropower projects", "IN": "Investigations", "RM": "Rulemakings",
          "AD": "Administrative", "OR": "Oil pipelines", "RR": "Reliability standards", "TS": "Standards of conduct", "NJ": "Non-jurisdictional",
          "AC": "Accounting", "FA": "Audits", "OA": "Open access", "TC": "Transmission", "GT": "Gas tariffs", "MG": "Market guidelines",
          "CD": "Cogeneration", "NP": "Nuclear power plant reviews", "PL": "Policy", "AI": "Interlocking officers", "DI": "Dispute resolution"}
_cache: dict = {}


def _ok(conn) -> bool:
    return conn.execute("SELECT to_regclass('ferc.dockets') AS t").fetchone()["t"] is not None


def _puc_ok(conn) -> bool:
    return conn.execute("SELECT to_regclass('puc.dockets') AS t").fetchone()["t"] is not None


def _render(request: Request, template: str, **ctx) -> HTMLResponse:
    from app.main import render
    return render(request, template, energy=__import__(__name__, fromlist=["x"]), **ctx)


def party_url(norm: str) -> str:
    return "/energy/party/" + quote(norm, safe="")


def docket_url(base: str) -> str:
    return "/energy/docket/" + quote(base, safe="")


def prefix_label(p: str | None) -> str:
    return PREFIX.get((p or "").upper(), "")


def elibrary_docket(base: str) -> str:
    return "https://elibrary.ferc.gov/eLibrary/docketsheet?" + urlencode({"docket_number": base, "sub_docket": "all"})


def elibrary_accession(acc: str) -> str:
    return "https://elibrary.ferc.gov/eLibrary/filelist?" + urlencode({"accession_number": acc})


def qs(**kw) -> str:
    kw = {k: v for k, v in kw.items() if v not in (None, "", 1)}
    return ("?" + urlencode(kw)) if kw else ""


def hub() -> dict | None:
    hit = _cache.get("hub")
    if hit and time.time() - hit[0] < 1800:
        return hit[1]
    with db.conn() as conn:
        if not _ok(conn):
            return None
        t = conn.execute("""SELECT (SELECT count(*) FROM ferc.documents) AS docs, (SELECT count(*) FROM ferc.dockets) AS dockets,
              (SELECT count(*) FROM ferc.parties) AS parties, (SELECT min(filed) FROM ferc.documents WHERE filed > '1990-01-01') AS d0,
              (SELECT max(filed) FROM ferc.documents) AS d1""").fetchone()
        newest = conn.execute("""SELECT base, prefix, title, library, first_filed, last_filed, n_docs FROM ferc.dockets WHERE n_docs >= 2
                                 ORDER BY last_filed DESC, n_docs DESC LIMIT 25""").fetchall()
        busiest = conn.execute("""SELECT base, title, library, first_filed, last_filed, n_docs FROM ferc.dockets
                                  WHERE last_filed >= (SELECT max(last_filed) FROM ferc.dockets) - interval '365 days'
                                  ORDER BY n_docs DESC LIMIT 15""").fetchall()
        parties = conn.execute("""SELECT norm, name, n_docs, n_dockets, last_filed FROM ferc.parties
                                  WHERE norm NOT LIKE '%%ferc%%' AND norm NOT LIKE 'federal energy regulatory%%' AND norm NOT LIKE 'office of the secretary%%'
                                  ORDER BY n_docs DESC LIMIT 25""").fetchall()
        types = conn.execute("""SELECT prefix, count(*) AS n, sum(n_docs) AS docs FROM ferc.dockets GROUP BY 1 ORDER BY 2 DESC LIMIT 14""").fetchall()
        puc = []
        if _puc_ok(conn):
            puc = conn.execute("""SELECT s.*, (SELECT count(*) FROM puc.dockets d WHERE d.state = s.state) AS n,
                                         (SELECT min(coalesce(d.filed, make_date(d.year,1,1))) FROM puc.dockets d WHERE d.state = s.state) AS d0,
                                         (SELECT max(coalesce(d.filed, make_date(d.year,12,31))) FROM puc.dockets d WHERE d.state = s.state) AS d1
                                  FROM puc.sources s ORDER BY (s.status = 'loaded') DESC, (s.status = 'partial') DESC, s.state""").fetchall()
    out = {"t": t, "newest": newest, "busiest": busiest, "parties": parties, "types": types, "puc": puc}
    _cache["hub"] = (time.time(), out)
    return out


def search(q: str) -> dict:
    out = {"ferc": [], "parties": [], "puc": []}
    q = q.strip()
    if len(q) < 3:
        return out
    like = "%" + q.lower() + "%"
    nq = re.sub(r"[^a-z0-9]+", " ", q.lower()).strip()
    with db.conn() as conn:
        if not _ok(conn):
            return out
        out["ferc"] = conn.execute("""SELECT base, title, library, first_filed, last_filed, n_docs FROM ferc.dockets
                                      WHERE base LIKE %s OR lower(title) LIKE %s ORDER BY n_docs DESC LIMIT 30""",
                                   (q.upper() + "%", like)).fetchall()
        out["parties"] = conn.execute("""SELECT norm, name, n_docs, n_dockets, last_filed FROM ferc.parties WHERE norm LIKE %s
                                         ORDER BY n_docs DESC LIMIT 25""", ("%" + nq + "%",)).fetchall()
        if _puc_ok(conn):
            out["puc"] = conn.execute("""SELECT state, docket, title, company, filed, year, status FROM puc.dockets
                                         WHERE lower(docket) = %s OR lower(title) LIKE %s OR lower(company) LIKE %s
                                         ORDER BY filed DESC NULLS LAST, year DESC NULLS LAST LIMIT 40""", (q.lower(), like, like)).fetchall()
    return out


def docket(base: str) -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        d = conn.execute("SELECT * FROM ferc.dockets WHERE lower(base) = lower(%s)", (base,)).fetchone()
        if not d:
            return None
        parties = conn.execute("""SELECT p.norm, (array_agg(p.affiliation ORDER BY length(p.affiliation)))[1] AS name, count(DISTINCT p.accession) AS n,
                                         array_agg(DISTINCT p.role) AS roles
                                  FROM ferc.doc_dockets dd JOIN ferc.doc_parties p USING (accession)
                                  WHERE dd.base = %s AND p.norm NOT LIKE '%%ferc%%' AND p.norm NOT LIKE 'federal energy regulatory%%'
                                  GROUP BY p.norm ORDER BY n DESC LIMIT 40""", (d["base"],)).fetchall()
        docs = conn.execute("""SELECT x.accession, x.filed, x.category, x.doc_type, x.description, x.files, x.docket_numbers
                               FROM ferc.doc_dockets dd JOIN ferc.documents x USING (accession) WHERE dd.base = %s
                               ORDER BY x.filed DESC, x.accession DESC LIMIT 150""", (d["base"],)).fetchall()
        return {"d": d, "parties": parties, "docs": docs}


def party(norm: str) -> dict | None:
    with db.conn(timeout="20s") as conn:      # the biggest utilities take 5-10 s cold; the page is cached after that (owner, 2026-12-17)
        if not _ok(conn):
            return None
        p = conn.execute("SELECT * FROM ferc.parties WHERE norm = %s", (norm,)).fetchone()
        if not p:
            return None
        dockets = conn.execute("""SELECT dd.base, k.title, k.library, k.first_filed, k.last_filed, count(DISTINCT pt.accession) AS n
                                  FROM ferc.doc_parties pt JOIN ferc.doc_dockets dd USING (accession) JOIN ferc.dockets k ON k.base = dd.base
                                  WHERE pt.norm = %s GROUP BY dd.base, k.title, k.library, k.first_filed, k.last_filed
                                  ORDER BY k.last_filed DESC LIMIT 150""", (norm,)).fetchall()
        roles = conn.execute("SELECT role, count(*) AS n FROM ferc.doc_parties WHERE norm = %s GROUP BY 1 ORDER BY 2 DESC", (norm,)).fetchall()
        return {"p": p, "dockets": dockets, "roles": roles}


def puc_state(state: str, q: str, page: int) -> dict | None:
    with db.conn() as conn:
        if not _puc_ok(conn):
            return None
        s = conn.execute("SELECT * FROM puc.sources WHERE state = %s", (state.upper(),)).fetchone()
        if not s:
            return None
        where, args = ["state = %s"], [state.upper()]
        if q.strip():
            where.append("(lower(title) LIKE %s OR lower(docket) LIKE %s OR lower(company) LIKE %s)")
            args += ["%" + q.strip().lower() + "%"] * 3
        w = " AND ".join(where)
        total = conn.execute(f"SELECT count(*) AS n FROM puc.dockets WHERE {w}", args).fetchone()["n"]
        rows = conn.execute(f"""SELECT docket, title, utility, industry, company, status, filed, closed, year, n_filings FROM puc.dockets WHERE {w}
                                ORDER BY filed DESC NULLS LAST, year DESC NULLS LAST, docket DESC LIMIT {PER_PAGE} OFFSET {(page - 1) * PER_PAGE}""",
                            args).fetchall()
        return {"s": s, "rows": rows, "total": total, "pages": max(1, -(-total // PER_PAGE))}


def puc_docket(state: str, docket_no: str) -> dict | None:
    with db.conn() as conn:
        if not _puc_ok(conn):
            return None
        d = conn.execute("SELECT d.*, s.commission, s.home FROM puc.dockets d JOIN puc.sources s USING (state) WHERE d.state = %s AND d.docket = %s",
                         (state.upper(), docket_no)).fetchone()
        if not d:
            return None
        parties = conn.execute("SELECT name, norm, represents, role FROM puc.parties WHERE state = %s AND docket = %s ORDER BY name LIMIT 200",
                               (state.upper(), docket_no)).fetchall()
        return {"d": d, "parties": parties}


@router.get("/energy", response_class=HTMLResponse)
def hub_page(request: Request):
    d = hub()
    if d is None:
        raise HTTPException(404)
    return _render(request, "energy.html", **d)


@router.get("/energy/search", response_class=HTMLResponse)
def search_page(request: Request, q: str = Query("", max_length=100)):
    return _render(request, "energy_search.html", q=q, **search(q))


@router.get("/energy/docket/{base}", response_class=HTMLResponse)
def docket_page(request: Request, base: str):
    if not DOCKET.fullmatch(base):
        raise HTTPException(404)
    d = docket(base)
    if not d:
        raise HTTPException(404)
    return _render(request, "energy_docket.html", **d)


@router.get("/energy/party/{norm}", response_class=HTMLResponse)
def party_page(request: Request, norm: str):
    if not norm or len(norm) > 300:
        raise HTTPException(404)
    d = party(norm)
    if not d:
        raise HTTPException(404)
    return _render(request, "energy_party.html", **d)


@router.get("/energy/puc", response_class=HTMLResponse)
def puc_page(request: Request):
    d = hub()
    if d is None:
        raise HTTPException(404)
    return _render(request, "energy_puc.html", **d)


@router.get("/energy/puc/{state}", response_class=HTMLResponse)
def puc_state_page(request: Request, state: str, q: str = Query("", max_length=100), page: int = Query(1, ge=1, le=1000)):
    if not STATE.fullmatch(state):
        raise HTTPException(404)
    d = puc_state(state, q, page)
    if not d:
        raise HTTPException(404)
    return _render(request, "energy_puc_state.html", q=q, page=page, **d)


@router.get("/energy/puc/{state}/{docket_no}", response_class=HTMLResponse)
def puc_docket_page(request: Request, state: str, docket_no: str):
    if not STATE.fullmatch(state) or not re.fullmatch(r"[A-Za-z0-9._-]{1,40}", docket_no):
        raise HTTPException(404)
    d = puc_docket(state, docket_no)
    if not d:
        raise HTTPException(404)
    return _render(request, "energy_puc_docket.html", **d)
