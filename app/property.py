"""Property records and LLC unmasking: /property, /property/buyers, /property/networks, /property/network/<id>, /property/llc/<name>,
/property/county/<county> (owner, 2026-12-10).

Tables are in schema property (loader/property_*.py). Every figure shows its source record; a multi-parcel sale counts once
(property.deals). Networks are LLCs that share a mailing or registered-agent address (never a commercial agent), a parent is named only
where property.parent_links has a public record. Matching is deterministic; fuzzy candidates are queued (property.candidates), AI stays paused.
"""
from __future__ import annotations

import re
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from app import db, xlinks
from app.cache import ttl_lru

router = APIRouter()
PER = 50
CID = re.compile(r"[0-9a-f]{12}")


def _render(request, template, **ctx):
    from app.main import render
    return render(request, template, **ctx)


def _ok(conn) -> bool:
    return conn.execute("SELECT to_regclass('property.deals') AS t, to_regclass('property.cluster_summary') AS c").fetchone()["t"] is not None


def _since(y: int | None) -> str:
    return f"{int(y)}-01-01" if y else "1900-01-01"


@ttl_lru(ttl=3600)
def _overview() -> tuple:
    """The front page's figures. The 8 million registry entities are counted every eight hours by app/record_count.py: counting them here took
    longer than a page may (503 on 2026-12-27, timeouts on 2027-01-01)."""
    with db.conn() as conn:
        if not _ok(conn):
            raise HTTPException(404)
        tot = conn.execute("""SELECT (SELECT count(*) FROM property.transfers) AS transfers, (SELECT count(*) FROM property.parcels) AS parcels,
            coalesce((SELECT rows FROM site_counts WHERE key = 'property_entities'), (SELECT count(*) FROM property.entities)) AS entities, (SELECT count(*) FROM property.cluster_summary) AS networks,
            (SELECT count(*) FROM property.parent_links) AS parents""").fetchone()
        counties = conn.execute("""SELECT county, state, count(*) AS deals, sum(price) AS price FROM property.deals WHERE grantee_kind IN ('llc','corp','lp') GROUP BY 1,2 ORDER BY 3 DESC""").fetchall()
        tech = conn.execute("""SELECT grantee, county, state, sale_date, price, parcels, source_url FROM property.deals
            WHERE grantee_norm ~ '(^| )(GOOGLE|META PLATFORMS|FACEBOOK|AMAZON|AWS|MICROSOFT|ORACLE|APPLE) ' AND sale_date >= '2019-01-01' AND price > 1000000 ORDER BY sale_date DESC, price DESC LIMIT 25""").fetchall()
    return tot, counties, tech


@router.get("/property", response_class=HTMLResponse)
def hub(request: Request):
    tot, counties, tech = _overview()
    return _render(request, "property.html", tot=tot, counties=counties, tech=tech)


@router.get("/property/buyers", response_class=HTMLResponse)
def buyers(request: Request, county: str = "", kind: str = "llc", since: int = Query(2020, ge=1990, le=2100), by: str = "price", page: int = Query(1, ge=1, le=500)):
    kinds = {"llc": ("llc",), "all": ("llc", "corp", "lp", "trust", "person_or_other", "gov")}.get(kind, ("llc",))
    order = {"price": "price DESC NULLS LAST", "acres": "acres DESC NULLS LAST", "deals": "deals DESC"}.get(by, "price DESC NULLS LAST")
    with db.conn() as conn:
        if not _ok(conn):
            raise HTTPException(404)
        rows = conn.execute(f"""SELECT grantee_norm, max(grantee) AS grantee, count(*) AS deals, sum(parcels) AS parcels, sum(price) AS price, sum(acres) AS acres,
              max(sale_date) AS last_sale, array_agg(DISTINCT county) AS counties, min(source_url) AS source_url,
              (SELECT cluster_id FROM property.llc_clusters c WHERE c.member_norm = d.grantee_norm LIMIT 1) AS cluster_id
            FROM property.deals d WHERE grantee_kind = ANY(%s) AND sale_date >= %s AND (%s = '' OR county = %s)
            GROUP BY grantee_norm ORDER BY {order} LIMIT %s OFFSET %s""", (list(kinds), _since(since), county, county, PER, (page - 1) * PER)).fetchall()
    return _render(request, "property_buyers.html", rows=rows, county=county, kind=kind, since=since, by=by, page=page, per=PER)


@router.get("/property/networks", response_class=HTMLResponse)
def networks(request: Request, by: str = "llcs", page: int = Query(1, ge=1, le=200)):
    order = {"llcs": "n_llcs DESC, price DESC NULLS LAST", "price": "price DESC NULLS LAST", "acres": "acres DESC NULLS LAST"}.get(by, "n_llcs DESC")
    with db.conn() as conn:
        if not _ok(conn):
            raise HTTPException(404)
        rows = conn.execute(f"SELECT * FROM property.cluster_summary WHERE deals > 0 ORDER BY {order} LIMIT %s OFFSET %s", (PER, (page - 1) * PER)).fetchall()
    return _render(request, "property_networks.html", rows=rows, by=by, page=page, per=PER)


@router.get("/property/network/{cid}", response_class=HTMLResponse)
def network(request: Request, cid: str):
    if not CID.fullmatch(cid):
        raise HTTPException(404)
    with db.conn() as conn:
        s = conn.execute("SELECT * FROM property.cluster_summary WHERE cluster_id = %s", (cid,)).fetchone() if _ok(conn) else None
        if not s:
            raise HTTPException(404)
        members = conn.execute("""SELECT c.member_norm, c.via, c.key, count(d.deed_no) AS deals, sum(d.price) AS price, max(d.sale_date) AS last_sale
            FROM property.llc_clusters c LEFT JOIN property.deals d ON d.grantee_norm = c.member_norm WHERE c.cluster_id = %s GROUP BY 1,2,3 ORDER BY price DESC NULLS LAST""", (cid,)).fetchall()
        deals = conn.execute("""SELECT d.* FROM property.deals d WHERE d.grantee_norm IN (SELECT member_norm FROM property.llc_clusters WHERE cluster_id = %s) ORDER BY sale_date DESC LIMIT 200""", (cid,)).fetchall()
    return _render(request, "property_network.html", s=s, members=members, deals=deals)


@router.get("/property/llc/{key:path}", response_class=HTMLResponse)
def llc(request: Request, key: str):
    key = re.sub(r"\s+", " ", key.upper()).strip()[:200]
    with db.conn() as conn:
        if not _ok(conn):
            raise HTTPException(404)
        deals = conn.execute("SELECT * FROM property.deals WHERE grantee_norm = %s ORDER BY sale_date DESC LIMIT 300", (key,)).fetchall()
        sold = conn.execute("SELECT * FROM property.deals WHERE grantor_norm = %s ORDER BY sale_date DESC LIMIT 100", (key,)).fetchall()
        ents = conn.execute("SELECT * FROM property.entities WHERE name_norm = %s LIMIT 20", (key,)).fetchall()
        parcels = conn.execute("SELECT * FROM property.parcels WHERE owner_norm = %s ORDER BY acres DESC NULLS LAST LIMIT 100", (key,)).fetchall()
        cl = conn.execute("SELECT s.* FROM property.llc_clusters c JOIN property.cluster_summary s USING (cluster_id) WHERE c.member_norm = %s LIMIT 1", (key,)).fetchone()
        parent = conn.execute("SELECT * FROM property.parent_links WHERE llc_norm = %s LIMIT 5", (key,)).fetchall()
        if not (deals or sold or ents or parcels):
            raise HTTPException(404)
    name = (deals[0]["grantee"] if deals else (ents[0]["name"] if ents else (parcels[0]["owner"] if parcels else key)))
    return _render(request, "property_llc.html", key=key, llc_name=name, deals=deals, sold=sold, ents=ents, parcels=parcels, cl=cl, parent=parent,
                   links=xlinks.links("property_llc", key))


@router.get("/property/county/{county}", response_class=HTMLResponse)
def county(request: Request, county: str, since: int = Query(2020, ge=1990, le=2100)):
    with db.conn() as conn:
        if not _ok(conn):
            raise HTTPException(404)
        rows = conn.execute("""SELECT d.grantee_norm, max(d.grantee) AS grantee, count(*) AS deals, sum(d.price) AS price, sum(d.acres) AS acres, max(d.sale_date) AS last_sale,
              c.cluster_id, s.n_llcs, s.parent, s.parent_url, min(d.source_url) AS source_url
            FROM property.deals d LEFT JOIN property.llc_clusters c ON c.member_norm = d.grantee_norm LEFT JOIN property.cluster_summary s ON s.cluster_id = c.cluster_id
            WHERE d.county = %s AND d.sale_date >= %s AND ((d.grantee_kind IN ('llc','corp','lp') AND d.ptype ILIKE 'Vacant%%')
                  OR d.grantee_norm ~ '(GOOGLE|META PLATFORMS|AMAZON|MICROSOFT|ORACLE)')
            GROUP BY d.grantee_norm, c.cluster_id, s.n_llcs, s.parent, s.parent_url ORDER BY price DESC NULLS LAST LIMIT 60""", (county, _since(since))).fetchall()
    if not rows:
        raise HTTPException(404)
    return _render(request, "property_county.html", county=county, since=since, rows=rows)
