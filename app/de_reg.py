"""German companies and officers (OffeneRegister.de): /de, /de/search, /de/company/<number>, /de/person/<key>.

Tables are in schema de_reg (loader/offeneregister.py). SOURCE CHAIN, shown on every page: the courts' register announcements
(handelsregisterbekanntmachungen.de until 1 Aug 2022, plus handelsregister.de listings) -> OpenCorporates, collected June 2017 - January 2019
-> OffeneRegister.de (CC BY 4.0). A 2017-2019 snapshot: later changes are not in it. GLEIF (/gleif) covers German companies that have an LEI today.
"""
from __future__ import annotations

import re
from urllib.parse import quote, urlencode

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from app import db

router = APIRouter()
PER_PAGE = 50
ATTRIBUTION = ("Source: court register announcements (handelsregisterbekanntmachungen.de, handelsregister.de), collected by OpenCorporates "
               "June 2017 to January 2019 and published by OffeneRegister.de under CC BY 4.0. A snapshot: later changes are not shown.")
STATUS = {"currently registered": "registered", "removed": "removed from the register"}


def _ok(conn) -> bool:
    return conn.execute("SELECT to_regclass('de_reg.officer') AS t").fetchone()["t"] is not None


def _render(request: Request, template: str, **ctx) -> HTMLResponse:
    from app.main import render
    return render(request, template, de=__import__(__name__, fromlist=["x"]), **ctx)


def redact(s):
    try:
        from app import suppress
        return suppress.redact(s) if s else s
    except Exception:
        return s


def qs(**kw) -> str:
    kw = {k: v for k, v in kw.items() if v not in (None, "", 1)}
    return ("?" + urlencode(kw)) if kw else ""


def person_url(pkey: str) -> str:
    return "/de/person?k=" + quote(pkey, safe="")


def company_url(num: str) -> str:
    return "/de/company/" + quote(num, safe="")


def search_companies(q: str, page: int = 1, limit: int = PER_PAGE) -> tuple[int, list[dict]]:
    q = (q or "").strip()
    if len(q) < 3 or "%" in q or "_" in q:
        return 0, []
    like = "%" + q.lower() + "%"
    try:
        with db.conn() as conn:
            if not _ok(conn):
                return 0, []
            n = conn.execute("SELECT count(*) AS n FROM (SELECT 1 FROM de_reg.company WHERE lower(name) LIKE %s LIMIT 5000) z", (like,)).fetchone()["n"]
            rows = conn.execute("""SELECT company_number, name, status, registrar, registered_office, address, register_art, register_nr
                                   FROM de_reg.company WHERE lower(name) LIKE %s
                                   ORDER BY (status = 'currently registered') DESC, (lower(name) = %s) DESC, name LIMIT %s OFFSET %s""",
                                (like, q.lower(), limit, (page - 1) * limit)).fetchall()
            return n, rows
    except Exception:
        return 0, []


def search_people(q: str, limit: int = 10) -> list[dict]:
    """People by name as written ('Marcel Oosenbrugh' finds 'Marcel R Oosenbrugh'): one row per name key with the appointment count."""
    q = (q or "").strip()
    words = re.sub(r"[^\w\- ]", " ", q.lower()).split()
    if len(words) < 1 or len(q) < 4 or "%" in q:
        return []
    last = words[-1]
    first = words[0] if len(words) > 1 else ""
    try:
        with db.conn() as conn:
            if not _ok(conn):
                return []
            rows = conn.execute("""SELECT pkey, max(name) AS name, count(*) AS appointments, count(DISTINCT company_number) AS companies,
                                          max(city) AS city, min(start_date) AS first_seen
                                   FROM de_reg.officer WHERE pkey LIKE %s AND pkey <> '' GROUP BY pkey
                                   ORDER BY count(*) DESC LIMIT %s""", (last + "|" + first + "%", limit)).fetchall()
            return [dict(r, name=redact(r["name"])) for r in rows]
    except Exception:
        return []


def company(num: str) -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        c = conn.execute("SELECT * FROM de_reg.company WHERE company_number = %s", (num,)).fetchone()
        if not c:
            return None
        off = conn.execute("""SELECT name, pkey, position, start_date, end_date, otype, city FROM de_reg.officer WHERE company_number = %s
                              ORDER BY (end_date IS NULL) DESC, start_date NULLS LAST, name""", (num,)).fetchall()
        same_addr = conn.execute("""SELECT company_number, name, status FROM de_reg.company WHERE address = %s AND company_number <> %s
                                    ORDER BY name LIMIT 25""", (c["address"], num)).fetchall() if c["address"] else []
        lei = None
        try:
            lei = conn.execute("""SELECT lei, name FROM gleif.entities WHERE country = 'DE' AND ra_entity_id = %s LIMIT 3""",
                               ((c["register_art"] or "") + " " + (c["register_nr"] or ""),)).fetchall()
            lei = [x for x in lei if x["name"] and c["name_core"] and c["name_core"].split(" ")[0] in x["name"].lower()]
        except Exception:
            lei = None
        return {"c": c, "officers": [dict(o, name=redact(o["name"])) for o in off], "same_addr": same_addr, "lei": lei or []}


def person(key: str) -> dict | None:
    if not key or "|" not in key:
        return None
    with db.conn() as conn:
        if not _ok(conn):
            return None
        rows = conn.execute("""SELECT o.name, o.position, o.start_date, o.end_date, o.city, c.company_number, c.name AS company, c.status, c.registered_office
                               FROM de_reg.officer o JOIN de_reg.company c USING (company_number)
                               WHERE o.pkey = %s ORDER BY (o.end_date IS NULL) DESC, o.start_date NULLS LAST, c.name LIMIT 500""", (key,)).fetchall()
        if not rows:
            return None
        return {"key": key, "rows": [dict(r, name=redact(r["name"])) for r in rows], "names": sorted({redact(r["name"]) for r in rows if r["name"]})}


def hub() -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        return {"meta": {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM de_reg.meta").fetchall()}}


@router.get("/de", response_class=HTMLResponse)
def hub_page(request: Request):
    d = hub()
    if d is None:
        raise HTTPException(404)
    return _render(request, "de_hub.html", **d)


@router.get("/de/search", response_class=HTMLResponse)
def search_page(request: Request, q: str = Query("", max_length=100), page: int = Query(1, ge=1, le=100)):
    n, rows = search_companies(q, page)
    people = search_people(q, 25) if page == 1 else []
    return _render(request, "de_search.html", q=q, n=n, rows=rows, people=people, page=page, pages=max(1, -(-n // PER_PAGE)))


@router.get("/de/company/{num}", response_class=HTMLResponse)
def company_page(request: Request, num: str):
    d = company(num)
    if not d:
        raise HTTPException(404)
    return _render(request, "de_company.html", **d)


@router.get("/de/person", response_class=HTMLResponse)
def person_page(request: Request, k: str = Query("", max_length=120)):
    d = person(k)
    if not d:
        raise HTTPException(404)
    return _render(request, "de_person.html", **d)
