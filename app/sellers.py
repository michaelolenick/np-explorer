"""Selling stockholders named in SEC resale registration statements: /sellers, /sellers/issuer/<cik>, /sellers/holder?key=, /sellers/search (owner, 2026-12-11).

Tables are in schema sellers (loader/sellers.py: S-1, S-3, F-1, F-3, POSASR, POS AM, 424B ...). Every row links to the original filing on sec.gov.
Matching to the rest of FURP is deterministic: exact normalized name (xlinks, linker 'sellers') and the people index (/who), no AI.
"""
from __future__ import annotations

import re
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from app import db, xlinks

router = APIRouter()
PER = 100


def _render(request, template, **ctx):
    from app.main import render
    return render(request, template, **ctx)


def _norm(s: str) -> str:
    s = (s or "").upper().replace("&", " AND ")
    return re.sub(r"\s+", " ", re.sub(r"[^A-Z0-9 ]+", " ", s)).strip()


def _ok(conn) -> bool:
    return conn.execute("SELECT to_regclass('sellers.holders') AS t").fetchone()["t"] is not None


@router.get("/sellers", response_class=HTMLResponse)
def hub(request: Request):
    with db.conn() as conn:
        if not _ok(conn):
            raise HTTPException(404)
        conn.execute("SET LOCAL statement_timeout = 8000")
        tot = conn.execute("""SELECT (SELECT count(*) FROM sellers.filings) AS filings, (SELECT count(*) FROM sellers.filings WHERE n_rows > 0) AS with_tables,
            (SELECT count(*) FROM sellers.holders) AS rows, (SELECT count(DISTINCT cik) FROM sellers.holders) AS issuers,
            (SELECT count(*) FROM sellers.footnote_people) AS fn_people, (SELECT min(filed) FROM sellers.filings) AS first, (SELECT max(filed) FROM sellers.filings) AS last""").fetchone()
        recent = conn.execute("""SELECT cik, issuer, form, filed, n_rows, url, accession FROM sellers.filings WHERE n_rows > 0 ORDER BY filed DESC, n_rows DESC LIMIT 25""").fetchall()
        frequent = big = []
        if conn.execute("SELECT to_regclass('sellers.frequent') AS f").fetchone()["f"] is not None:
            frequent = conn.execute("SELECT * FROM sellers.frequent ORDER BY issuers DESC, shares DESC NULLS LAST LIMIT 30").fetchall()
            big = conn.execute("SELECT * FROM sellers.biggest_issuers ORDER BY holders DESC LIMIT 25").fetchall()
    return _render(request, "sellers.html", tot=tot, recent=recent, frequent=frequent, big=big)


@router.get("/sellers/search", response_class=HTMLResponse)
def search(request: Request, q: str = Query("", max_length=100)):
    q = q.strip()
    holders, issuers = [], []
    with db.conn() as conn:
        if not _ok(conn):
            raise HTTPException(404)
        conn.execute("SET LOCAL statement_timeout = 6000")
        if len(q) >= 2:
            holders = conn.execute("""SELECT name_norm, max(name_raw) AS name, count(DISTINCT cik) AS issuers, count(*) AS rows, max(filed) AS last, max(kind) AS kind
                FROM sellers.holders WHERE to_tsvector('simple', name_norm) @@ plainto_tsquery('simple', %s) GROUP BY name_norm ORDER BY 3 DESC, 4 DESC LIMIT 100""", (_norm(q),)).fetchall()
            issuers = conn.execute("""SELECT cik, max(issuer) AS issuer, count(DISTINCT accession) AS filings, max(filed) AS last FROM sellers.filings
                WHERE upper(issuer) LIKE %s AND n_rows > 0 GROUP BY cik ORDER BY 4 DESC LIMIT 30""", (_norm(q) + "%",)).fetchall()
    return _render(request, "sellers_search.html", q=q, holders=holders, issuers=issuers)


@router.get("/sellers/issuer/{cik}", response_class=HTMLResponse)
def issuer(request: Request, cik: int, form: str = ""):
    with db.conn() as conn:
        if not _ok(conn):
            raise HTTPException(404)
        conn.execute("SET LOCAL statement_timeout = 8000")
        filings = conn.execute("""SELECT accession, form, filed, n_rows, url FROM sellers.filings WHERE cik = %s ORDER BY filed DESC""", (cik,)).fetchall()
        if not filings:
            raise HTTPException(404)
        name = conn.execute("SELECT issuer FROM sellers.filings WHERE cik = %s ORDER BY filed DESC LIMIT 1", (cik,)).fetchone()["issuer"]
        rows = conn.execute("""SELECT DISTINCT ON (h.name_norm) h.id, h.name_norm, h.name_raw, h.kind, h.shares_before, h.shares_offered, h.shares_after, h.pct_before, h.pct_after,
              h.footnote_text, h.form, h.filed, h.url, h.accession,
              (SELECT count(DISTINCT accession) FROM sellers.holders x WHERE x.cik = h.cik AND x.name_norm = h.name_norm) AS in_filings,
              (SELECT string_agg(DISTINCT p.person, '; ') FROM sellers.footnote_people p WHERE p.holder_id = h.id) AS people
            FROM sellers.holders h WHERE h.cik = %s ORDER BY h.name_norm, h.filed DESC, h.id DESC""", (cik,)).fetchall()
        rows = sorted(rows, key=lambda r: -(r["shares_offered"] or r["shares_before"] or 0))
        fx = conn.execute("""SELECT kind, key, name FROM xref_names WHERE cik = %s AND kind IN ('sec','ipo_company','formd','gleif') LIMIT 6""", (str(cik),)).fetchall()
        links = []
        for x in fx:
            t = xlinks.TARGETS.get(x["kind"])
            if t:
                links.append({"label": t[0], "name": x["name"], "url": t[1](x["key"], x["name"])})
    return _render(request, "sellers_issuer.html", cik=cik, issuer_name=name, filings=filings, rows=rows, links=links)


@router.get("/sellers/holder", response_class=HTMLResponse)
def holder(request: Request, key: str = Query("", max_length=160)):
    key = _norm(key)
    if not key:
        raise HTTPException(404)
    with db.conn() as conn:
        if not _ok(conn):
            raise HTTPException(404)
        conn.execute("SET LOCAL statement_timeout = 8000")
        rows = conn.execute("""SELECT h.id, h.cik, h.issuer, h.form, h.filed, h.accession, h.name_raw, h.kind, h.shares_before, h.shares_offered, h.shares_after,
              h.pct_before, h.pct_after, h.footnote_text, h.url FROM sellers.holders h WHERE h.name_norm = %s ORDER BY h.filed DESC, h.id DESC LIMIT 400""", (key,)).fetchall()
        ppl = conn.execute("""SELECT p.person, p.person_norm, p.role, h.issuer, h.cik, h.url, h.form, h.filed FROM sellers.footnote_people p JOIN sellers.holders h ON h.id = p.holder_id
              WHERE h.name_norm = %s ORDER BY h.filed DESC""", (key,)).fetchall()
        # this name as a person named in somebody else's footnote
        behind = conn.execute("""SELECT h.name_norm, max(h.name_raw) AS entity, max(p.person) AS person_name, p.role, count(DISTINCT h.cik) AS issuers, max(h.filed) AS last FROM sellers.footnote_people p
              JOIN sellers.holders h ON h.id = p.holder_id WHERE p.person_norm = %s GROUP BY h.name_norm, p.role ORDER BY 5 DESC LIMIT 50""", (key,)).fetchall()
        if not rows and not behind:
            raise HTTPException(404)
        links = xlinks.links("sec_seller", key)
    name = rows[0]["name_raw"] if rows else behind[0]["person_name"]
    kind = rows[0]["kind"] if rows else "person"
    issuers = len({r["cik"] for r in rows})
    donations, same_name = [], []
    if kind == "person":
        try:
            from app import who
            if who.ready():
                for c in who.search(name).get("cards", []):
                    if c.get("tier", 9) > 2:
                        continue
                    for r in c["rows"]:
                        if r["src"] in ("secsell", "secfn"):
                            continue
                        row = {"label": r["label"], "org": r.get("org"), "role": r.get("role"), "place": ", ".join(x for x in (r.get("city"), r.get("state")) if x),
                               "years": who.yrs(r), "amount": r.get("amount"), "url": who.src_url(r)}
                        (donations if r["group"] == "donations" else same_name).append(row)
        except Exception:  # noqa: BLE001 - an extra block; never fail the page
            pass
    return _render(request, "sellers_holder.html", key=key, donations=donations[:25], same_name=same_name[:25], holder_name=name, kind=kind, rows=rows, ppl=ppl, behind=behind, links=links, issuers=issuers,
                   who_url="/who?q=" + quote(name) if kind == "person" else None)
