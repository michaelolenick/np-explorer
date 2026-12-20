"""Legal entity identifiers and corporate parents (GLEIF Golden Copy): /gleif, /gleif/search, /gleif/lei/<lei>.

Tables are in schema gleif (loader/gleif.py): entities (Level 1 reference data), relationships (Level 2: directly and ultimately
consolidated by, branches, fund managers), parents (one row per entity with its direct and ultimate parent) and meta. Cross-links to
companies, lobbying clients, campaign committees, EPA defendants and FERC parties come from the xref engine (xlinks kind gleif).
Source: Global Legal Entity Identifier Foundation, https://www.gleif.org (CC0 1.0).
"""
from __future__ import annotations

import re
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from app import db

router = APIRouter()
LEI = re.compile(r"[0-9A-Za-z]{20}")
PER_PAGE = 50


def _ok(conn) -> bool:
    return conn.execute("SELECT to_regclass('gleif.parents') AS t").fetchone()["t"] is not None


def _render(request: Request, template: str, **ctx) -> HTMLResponse:
    from app.main import render
    return render(request, template, gleif=__import__(__name__, fromlist=["x"]), **ctx)


def qs(**kw) -> str:
    kw = {k: v for k, v in kw.items() if v not in (None, "", 1)}
    return ("?" + urlencode(kw)) if kw else ""


def record_url(lei: str) -> str:
    return "https://search.gleif.org/#/record/" + lei


def hub() -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        meta = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM gleif.meta").fetchall()}
        biggest = conn.execute("""SELECT p.ultimate_parent AS lei, e.name, e.country, e.region, count(*) AS n FROM gleif.parents p
                                  JOIN gleif.entities e ON e.lei = p.ultimate_parent WHERE e.country = 'US'
                                  GROUP BY 1, 2, 3, 4 ORDER BY n DESC LIMIT 25""").fetchall()
        return {"meta": meta, "biggest": biggest}


def search(q: str, country: str, page: int) -> dict:
    q = q.strip()
    out = {"rows": [], "n": 0}
    if len(q) < 3:
        return out
    where, args = ["lower(name) LIKE %s"], ["%" + q.lower() + "%"]
    if country:
        where.append("country = %s")
        args.append(country)
    w = " AND ".join(where)
    with db.conn() as conn:
        if not _ok(conn):
            return out
        out["n"] = conn.execute(f"SELECT count(*) AS n FROM (SELECT 1 FROM gleif.entities WHERE {w} LIMIT 5000) z", args).fetchone()["n"]
        out["rows"] = conn.execute(f"""SELECT e.lei, e.name, e.city, e.region, e.country, e.category, e.status,
                                              (SELECT count(*) FROM gleif.parents c WHERE c.direct_parent = e.lei) AS subs
                                       FROM gleif.entities e WHERE {w.replace('name', 'e.name')}
                                       ORDER BY (e.country = 'US') DESC, (e.status = 'ACTIVE') DESC, e.name
                                       LIMIT {PER_PAGE} OFFSET {(page - 1) * PER_PAGE}""", args).fetchall()
    return out


def search_hits(q: str, limit: int = 10) -> list[dict]:
    """Main-search block: legal entities (LEI) whose name contains the text, active and US first (owner, 2026-12-20: Oosenbrugh found nothing)."""
    q = (q or "").strip()
    if len(q) < 4 or "%" in q or "_" in q:
        return []
    try:
        with db.conn() as conn:
            if not _ok(conn):
                return []
            return conn.execute("""SELECT e.lei, e.name, e.city, e.region, e.country, e.category, e.status, e.ra_id, e.ra_entity_id
                                   FROM gleif.entities e WHERE lower(e.name) LIKE %s
                                   ORDER BY (e.status = 'ACTIVE') DESC, (e.country = 'US') DESC, e.name LIMIT %s""",
                                ("%" + q.lower() + "%", limit)).fetchall()
    except Exception:
        return []


def entity(lei: str) -> dict | None:
    lei = lei.upper()
    with db.conn() as conn:
        if not _ok(conn):
            return None
        e = conn.execute("SELECT * FROM gleif.entities WHERE lei = %s", (lei,)).fetchone()
        if not e:
            return None
        par = conn.execute("SELECT direct_parent, ultimate_parent FROM gleif.parents WHERE child = %s", (lei,)).fetchone() or {}
        names = {}
        for k in ("direct_parent", "ultimate_parent"):
            if par.get(k):
                names[k] = conn.execute("SELECT lei, name, country, region FROM gleif.entities WHERE lei = %s", (par[k],)).fetchone()
        subs = conn.execute("""SELECT e.lei, e.name, e.country, e.region, e.city FROM gleif.parents p JOIN gleif.entities e ON e.lei = p.child
                               WHERE p.direct_parent = %s ORDER BY e.name LIMIT 100""", (lei,)).fetchall()
        n_direct = conn.execute("SELECT count(*) AS n FROM gleif.parents WHERE direct_parent = %s", (lei,)).fetchone()["n"]
        n_ult = conn.execute("SELECT count(*) AS n FROM gleif.parents WHERE ultimate_parent = %s", (lei,)).fetchone()["n"]
        other = conn.execute("""SELECT r.type, r.parent AS lei, x.name FROM gleif.relationships r LEFT JOIN gleif.entities x ON x.lei = r.parent
                                WHERE r.child = %s AND r.status = 'ACTIVE' AND r.type NOT LIKE '%%CONSOLIDATED%%' LIMIT 10""", (lei,)).fetchall()
        return {"e": e, "parent": names.get("direct_parent"), "ultimate": names.get("ultimate_parent"), "subs": subs,
                "n_direct": n_direct, "n_ult": n_ult, "other": other,
                "meta": {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM gleif.meta").fetchall()}}


@router.get("/gleif", response_class=HTMLResponse)
def hub_page(request: Request):
    d = hub()
    if d is None:
        raise HTTPException(404)
    return _render(request, "gleif.html", **d)


@router.get("/gleif/search", response_class=HTMLResponse)
def search_page(request: Request, q: str = Query("", max_length=100), country: str = Query("", max_length=2), page: int = Query(1, ge=1, le=100)):
    country = country.upper() if re.fullmatch(r"[A-Za-z]{2}", country) else ""
    d = search(q, country, page)
    return _render(request, "gleif_search.html", q=q, country=country, page=page, pages=max(1, -(-d["n"] // PER_PAGE)), **d)


@router.get("/gleif/lei/{lei}", response_class=HTMLResponse)
def entity_page(request: Request, lei: str):
    if not LEI.fullmatch(lei):
        raise HTTPException(404)
    d = entity(lei)
    if not d:
        raise HTTPException(404)
    return _render(request, "gleif_entity.html", **d)
