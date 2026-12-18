"""USAspending subawards (loader/usasub.py): /federal-spending/subawards (search, by agency, by state), /federal-spending/subawards/recipient/<key>
(a subawardee: who passed it money) and /federal-spending/subawards/prime/<key> (a prime awardee that passed money on).
Source: USAspending.gov, which gets subawards from the FFATA Subaward Reporting System on SAM.gov (public data of the U.S. government)."""
from __future__ import annotations

import re
import sys

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from app import db

router = APIRouter()
PUBLIC = True
SOURCE = ("USAspending.gov subaward data (https://www.usaspending.gov/download_center/custom_award_data), from the FFATA Subaward Reporting System on SAM.gov. Public data of the "
          "U.S. government. A subaward is money a prime awardee (the organization the agency paid directly) passes to another organization; amounts are what the prime "
          "awardee reported, they are self-reported, often late, and are not payments made by the agency. Totals leave out reported amounts over $10 billion and amounts larger than the prime award they sit under, which are almost always typing errors; a subaward can also be reported more than once, so totals can overstate. Officer names and pay reported with subawards are not shown.")
KIND = {"contract": "Subcontract", "assistance": "Subgrant"}
_ST = re.compile(r"^[A-Za-z]{2}$")
_KEY = re.compile(r"^[A-Za-z0-9:]{3,40}$")


def _render(request: Request, template: str, **ctx) -> HTMLResponse:
    from app.main import render
    return render(request, template, us=sys.modules[__name__], **ctx)


def _ok(conn) -> bool:
    return conn.execute("SELECT to_regclass('usasub.recipients') IS NOT NULL AS t").fetchone()["t"]


def overview() -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        t = conn.execute("""SELECT count(*) AS recipients, sum(subawards) AS subawards, sum(total) AS total, min(first_fy) AS first_fy, max(last_fy) AS last_fy,
                                   (SELECT max(loaded) FROM usasub.loads) AS updated FROM usasub.recipients""").fetchone()
        top = conn.execute("SELECT rkey, name, state, total, subawards, n_primes, top_agency FROM usasub.recipients ORDER BY total DESC NULLS LAST LIMIT 15").fetchall()
        ag = conn.execute("SELECT agency, subawards, total, n_recipients, top_recipient FROM usasub.agencies ORDER BY total DESC NULLS LAST LIMIT 40").fetchall()
        st = conn.execute("SELECT state, subawards, total, n_recipients, top_recipient FROM usasub.states ORDER BY total DESC NULLS LAST LIMIT 60").fetchall()
        pr = conn.execute("SELECT pkey, name, subawards, total, n_recipients, top_agency FROM usasub.primes ORDER BY total DESC NULLS LAST LIMIT 15").fetchall()
    return {"totals": t, "top": top, "agencies": ag, "states": st, "primes": pr}


def search(q: str, state: str | None, agency: str | None, limit: int = 100) -> list:
    from loader.recalls import core
    c = core(q) if q.strip() else ""
    w, p = [], {"lim": limit}
    if q.strip():
        if len(c) < 3:
            return []
        w.append("name_norm LIKE %(c)s")
        p["c"] = c + "%"
    if state:
        w.append("state = %(st)s")
        p["st"] = state
    if agency:
        w.append("top_agency = %(ag)s")
        p["ag"] = agency
    if not w:
        return []
    with db.conn() as conn:
        if not _ok(conn):
            return []
        return conn.execute(f"SELECT rkey, name, state, city, total, subawards, n_primes, top_agency FROM usasub.recipients WHERE {' AND '.join(w)} ORDER BY total DESC NULLS LAST LIMIT %(lim)s", p).fetchall()


def recipient(key: str) -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        r = conn.execute("SELECT * FROM usasub.recipients WHERE rkey = %s", (key.upper() if not key.startswith("n:") else key,)).fetchone()
        if not r:
            return None
        rows = conn.execute("""SELECT kind, fy, action_date, agency, sub_agency, prime_name, prime_uei, prime_key, amount, description, permalink, sub_type
                               FROM usasub.awards WHERE rkey = %s ORDER BY (amount BETWEEN 0 AND 1e10 AND (prime_amount IS NULL OR prime_amount <= 0 OR amount <= prime_amount * 1.01)) DESC, amount DESC NULLS LAST LIMIT 100""", (r["rkey"],)).fetchall()
        years = conn.execute("""SELECT fy, kind, sum(CASE WHEN amount BETWEEN 0 AND 1e10 AND (prime_amount IS NULL OR prime_amount <= 0 OR amount <= prime_amount * 1.01) THEN amount END) AS total, count(*) AS n FROM usasub.awards WHERE rkey = %s AND fy IS NOT NULL GROUP BY 1, 2 ORDER BY 1 DESC, 2""",
                             (r["rkey"],)).fetchall()
        primes = conn.execute("""SELECT prime_name, prime_uei, sum(CASE WHEN amount BETWEEN 0 AND 1e10 AND (prime_amount IS NULL OR prime_amount <= 0 OR amount <= prime_amount * 1.01) THEN amount END) AS total, count(*) AS n FROM usasub.awards WHERE rkey = %s AND prime_name IS NOT NULL
                                 GROUP BY 1, 2 ORDER BY 3 DESC NULLS LAST LIMIT 15""", (r["rkey"],)).fetchall()
        fed = None
        if r["uei"]:       # the same Unique Entity ID as a prime awardee in the USAspending prime awards (index usa_awards_uei)
            fed = conn.execute("SELECT recipient_uei FROM usa_awards WHERE recipient_uei = %s LIMIT 1", (r["uei"],)).fetchone()
        org = conn.execute("SELECT ein, name FROM organizations WHERE ein = %s", (r["ein"],)).fetchone() if r["ein"] else None
    by_year: dict = {}
    for y in years:
        e = by_year.setdefault(y["fy"], {"fy": y["fy"], "contract": 0, "assistance": 0, "n": 0})
        e[y["kind"]] += y["total"] or 0
        e["n"] += y["n"]
    return {"r": r, "rows": rows, "years": list(by_year.values()), "primes": primes, "fed": fed["recipient_uei"] if fed else None, "org": org}


def prime(key: str) -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        p = conn.execute("SELECT * FROM usasub.primes WHERE pkey = %s", (key.upper() if not key.startswith("n:") else key,)).fetchone()
        if not p:
            return None
        if p["uei"]:
            w, a = "prime_uei = %s", p["uei"]
        else:
            w, a = "prime_name = %s AND prime_uei IS NULL", p["name"]
        subs = conn.execute(f"""SELECT rkey, sub_name, state, sum(CASE WHEN amount BETWEEN 0 AND 1e10 AND (prime_amount IS NULL OR prime_amount <= 0 OR amount <= prime_amount * 1.01) THEN amount END) AS total, count(*) AS n, max(permalink) AS permalink FROM usasub.awards WHERE {w}
                                GROUP BY 1, 2, 3 ORDER BY 4 DESC NULLS LAST LIMIT 100""", (a,)).fetchall()
        fed = conn.execute("SELECT recipient_uei FROM usa_awards WHERE recipient_uei = %s LIMIT 1", (p["uei"],)).fetchone() if p["uei"] else None
    return {"p": p, "subs": subs, "fed": fed["recipient_uei"] if fed else None}


@router.get("/federal-spending/subawards", response_class=HTMLResponse)
def hub_page(request: Request, q: str = Query("", max_length=120), state: str = Query("", max_length=2), agency: str = Query("", max_length=120)):
    data = overview()
    if data is None:
        raise HTTPException(404)
    st = state.upper() if _ST.match(state) else None
    ag = agency.strip() or None
    found = search(q, st, ag) if q.strip() or st or ag else None
    return _render(request, "usasub.html", q=q, state=st or "", agency=ag or "", found=found, **data)


@router.get("/federal-spending/subawards/recipient/{key}", response_class=HTMLResponse)
def recipient_page(request: Request, key: str):
    d = recipient(key) if _KEY.match(key) else None
    if not d:
        raise HTTPException(404)
    return _render(request, "usasub_recipient.html", **d)


@router.get("/federal-spending/subawards/prime/{key}", response_class=HTMLResponse)
def prime_page(request: Request, key: str):
    d = prime(key) if _KEY.match(key) else None
    if not d:
        raise HTTPException(404)
    return _render(request, "usasub_prime.html", **d)
