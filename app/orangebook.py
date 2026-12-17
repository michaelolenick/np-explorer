"""FDA Orange Book (loader/orangebook.py): /orangebook (search and the patents expiring soon), /orangebook/application/<N-020610>,
/orangebook/patent/<number> and /orangebook/company/<key>. Source: U.S. Food and Drug Administration, Orange Book data files
(https://www.fda.gov/drugs/drug-approvals-and-databases/orange-book-data-files), public domain."""
from __future__ import annotations

import os
import re
import sys

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from app import db
from loader.orangebook import exclusivity_label  # noqa: F401  (used by the templates)

router = APIRouter()
PUBLIC = os.environ.get("ORANGEBOOK_PUBLIC", "1") == "1"
SOURCE = ("U.S. Food and Drug Administration, Orange Book: Approved Drug Products with Therapeutic Equivalence Evaluations "
          "(https://www.fda.gov/drugs/drug-approvals-and-databases/orange-book-data-files): approved drug products, the patents and the "
          "exclusivity the FDA lists for them. Public data of the U.S. government. Patent and exclusivity listings are submitted by the "
          "application holders; the FDA does not verify them, and the listing is not a legal determination.")
_KEY = re.compile(r"^[NAnaBb]-\d{3,6}$")
_PAT = re.compile(r"^[0-9A-Za-z]{5,12}$")


def ob_url(t: str, n: str) -> str:
    return f"https://www.accessdata.fda.gov/scripts/cder/ob/results_product.cfm?Appl_Type={t}&Appl_No={n}"


def patent_info_url(t: str, n: str, p: str, pat: str | None = None) -> str:
    return f"https://www.accessdata.fda.gov/scripts/cder/ob/patent_info.cfm?Product_No={p}&Appl_No={n}&appl_type={t}"


def uspto_url(pat: str) -> str:
    return f"https://ppubs.uspto.gov/pubwebapp/external.html?q={pat}.pn."


def _render(request: Request, template: str, **ctx) -> HTMLResponse:
    from app.main import render
    return render(request, template, ob=sys.modules[__name__], **ctx)


def _ok(conn) -> bool:
    return conn.execute("SELECT to_regclass('orangebook.applicants') IS NOT NULL AS t").fetchone()["t"]


def _gate():
    if not PUBLIC:
        raise HTTPException(404)


def for_patent(pid: str) -> list:
    """Orange Book listings of a USPTO patent number (shown on /patent/<n>)."""
    pid = (pid or "").strip()
    if not pid:
        return []
    try:
        with db.conn() as conn:
            if not _ok(conn):
                return []
            return conn.execute("""SELECT DISTINCT a.key, a.trade_name, a.ingredient, a.applicant_full, t.expires FROM orangebook.patents t
                                   JOIN orangebook.applications a ON a.appl_type = t.appl_type AND a.appl_no = t.appl_no
                                   WHERE t.patent_no = %s ORDER BY a.key LIMIT 20""", (pid,)).fetchall()
    except Exception:  # noqa: BLE001 - a section on someone else's page must never break it
        return []


def overview() -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        t = conn.execute("""SELECT (SELECT count(*) FROM orangebook.applications) AS applications, (SELECT count(*) FROM orangebook.products) AS products,
                                   (SELECT count(DISTINCT patent_no) FROM orangebook.patents) AS patents, (SELECT count(*) FROM orangebook.exclusivity) AS exclusivities,
                                   (SELECT count(*) FROM orangebook.applicants) AS applicants, (SELECT source_date FROM orangebook.loads WHERE name = 'products') AS source_date""").fetchone()
        soon = conn.execute("""SELECT a.key, a.trade_name, a.ingredient, a.applicant_full, a.applicant_norm, a.patents, a.last_patent_expiry, a.products
                               FROM orangebook.applications a WHERE a.last_patent_expiry BETWEEN current_date AND current_date + 365 AND a.active_products > 0
                               ORDER BY a.last_patent_expiry LIMIT 25""").fetchall()
        thick = conn.execute("""SELECT key, trade_name, ingredient, applicant_full, applicant_norm, patents, last_patent_expiry FROM orangebook.applications
                                ORDER BY patents DESC, key LIMIT 15""").fetchall()
    return {"totals": t, "soon": soon, "thick": thick}


def search(q: str, limit: int = 60) -> dict:
    from loader.recalls import core
    q = q.strip()
    out = {"apps": [], "companies": [], "patents": []}
    if not q:
        return out
    with db.conn() as conn:
        if not _ok(conn):
            return out
        m = re.fullmatch(r"([NAna])?[- ]?(\d{3,6})", q)
        if m and (m[1] or len(m[2]) == 6):
            out["apps"] = conn.execute("SELECT key, trade_name, ingredient, applicant_full, patents, products FROM orangebook.applications WHERE appl_no = %s ORDER BY key",
                                       (m[2].zfill(6),)).fetchall()
            return out
        if re.fullmatch(r"(?:US)?[0-9,]{6,11}", q.upper()):
            pn = re.sub(r"\D", "", q)
            out["patents"] = conn.execute("""SELECT DISTINCT t.patent_no, t.expires FROM orangebook.patents t WHERE t.patent_no = %s""", (pn,)).fetchall()
        u = q.upper()
        out["apps"] = conn.execute("""SELECT key, trade_name, ingredient, applicant_full, patents, products FROM orangebook.applications
                                      WHERE upper(trade_name) LIKE %s OR upper(ingredient) LIKE %s ORDER BY patents DESC, key LIMIT %s""", (u + "%", u + "%", limit)).fetchall()
        c = core(q)
        if len(c) >= 3:
            out["companies"] = conn.execute("""SELECT key, name, applications, products, patents FROM orangebook.applicants WHERE key LIKE %s
                                               ORDER BY patents DESC LIMIT 25""", (c + "%",)).fetchall()
    return out


def application(key: str) -> dict | None:
    t, _, n = key.partition("-")
    with db.conn() as conn:
        if not _ok(conn):
            return None
        a = conn.execute("SELECT * FROM orangebook.applications WHERE appl_type = %s AND appl_no = %s", (t, n)).fetchone()
        if not a:
            return None
        prods = conn.execute("""SELECT * FROM orangebook.products WHERE appl_type = %s AND appl_no = %s ORDER BY product_no""", (t, n)).fetchall()
        pats = conn.execute("""SELECT * FROM orangebook.patents WHERE appl_type = %s AND appl_no = %s ORDER BY expires DESC NULLS LAST, patent_no, product_no""", (t, n)).fetchall()
        exc = conn.execute("""SELECT * FROM orangebook.exclusivity WHERE appl_type = %s AND appl_no = %s ORDER BY expires DESC NULLS LAST, code""", (t, n)).fetchall()
        site = {r["patent_no"] for r in conn.execute("SELECT patent_id AS patent_no FROM pat_patents WHERE patent_id = ANY(%s)", ([p["patent_no"] for p in pats],)).fetchall()} if pats else set()
    return {"a": a, "prods": prods, "pats": pats, "exc": exc, "site": site}


def patent(pat: str) -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        rows = conn.execute("""SELECT t.*, a.trade_name, a.ingredient, a.applicant_full, a.applicant_norm, a.key AS app_key FROM orangebook.patents t
                               JOIN orangebook.applications a ON a.appl_type = t.appl_type AND a.appl_no = t.appl_no
                               WHERE t.patent_no = %s ORDER BY a.key, t.product_no""", (pat,)).fetchall()
        if not rows:
            return None
        on_site = conn.execute("SELECT 1 FROM pat_patents WHERE patent_id = %s", (pat,)).fetchone() is not None
    return {"pat": pat, "rows": rows, "on_site": on_site}


def company(key: str) -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        c = conn.execute("SELECT * FROM orangebook.applicants WHERE key = %s", (key,)).fetchone()
        if not c:
            return None
        apps = conn.execute("""SELECT key, trade_name, ingredient, products, active_products, patents, last_patent_expiry, first_approval FROM orangebook.applications
                               WHERE applicant_norm = %s ORDER BY patents DESC, last_patent_expiry DESC NULLS LAST LIMIT 400""", (key,)).fetchall()
    return {"c": c, "apps": apps}


@router.get("/orangebook", response_class=HTMLResponse)
def hub_page(request: Request, q: str = Query("", max_length=120)):
    _gate()
    data = overview()
    if data is None:
        raise HTTPException(404)
    return _render(request, "orangebook.html", q=q, found=search(q) if q.strip() else None, **data)


@router.get("/orangebook/application/{key}", response_class=HTMLResponse)
def application_page(request: Request, key: str):
    _gate()
    d = application(key.upper()) if _KEY.match(key) else None
    if not d:
        raise HTTPException(404)
    return _render(request, "orangebook_application.html", **d)


@router.get("/orangebook/patent/{pat}", response_class=HTMLResponse)
def patent_page(request: Request, pat: str):
    _gate()
    d = patent(pat.upper()) if _PAT.match(pat) else None
    if not d:
        raise HTTPException(404)
    return _render(request, "orangebook_patent.html", **d)


@router.get("/orangebook/company/{key:path}", response_class=HTMLResponse)
def company_page(request: Request, key: str):
    _gate()
    d = company(key)
    if not d:
        raise HTTPException(404)
    return _render(request, "orangebook_company.html", **d)
