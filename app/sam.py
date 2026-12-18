"""SAM.gov entity registrations (loader/sam.py): /federal-contractors (search), /federal-contractors/<uei>.
Source: SAM.gov public entity extract, U.S. General Services Administration (https://sam.gov/data-services/Entity%20Registration/Public%20V2), FOIA-public registration data."""
from __future__ import annotations

import os
import re
import sys

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from app import db
from loader.sam import BUSINESS, PURPOSE, SOURCE_URL, STATUS, STRUCTURE

router = APIRouter()
PUBLIC = os.environ.get("SAM_PUBLIC", "1") == "1"
SOURCE = ("SAM.gov public entity extract, U.S. General Services Administration (" + SOURCE_URL + "): organizations registered to do business with the U.S. government, "
          "refreshed monthly. Registrations are self-reported and renewed yearly; an expired registration is shown as expired. Points of contact, mailing addresses and the street "
          "address of sole proprietorships are not shown.")
_ST = re.compile(r"^[A-Za-z]{2}$")
_UEI = re.compile(r"^[A-Za-z0-9]{12}$")
_CAGE = re.compile(r"^[A-Za-z0-9]{5}$")
_NAICS = re.compile(r"^\d{2,6}$")


def sam_url(uei) -> str:
    return f"https://sam.gov/entity/{uei}/coreData"


def status_label(s):
    return STATUS.get((s or "")[:1], s or "")


def purpose_label(p):
    return PURPOSE.get(p or "", p or "")


def structure_label(s):
    return STRUCTURE.get(s or "", s or "")


def biz_labels(s):
    return [BUSINESS.get(c, c) for c in (s or "").split("~") if c]


def naics_list(s):
    out = []
    for c in (s or "").split("~"):
        c = c.strip().rstrip("YN")
        if c and c not in out:
            out.append(c)
    return out[:30]


def _render(request: Request, template: str, **ctx) -> HTMLResponse:
    from app.main import render
    return render(request, template, sm=sys.modules[__name__], **ctx)


def _ok(conn) -> bool:
    return conn.execute("SELECT to_regclass('sam.entities') IS NOT NULL AS t").fetchone()["t"]


def _gate():
    if not PUBLIC:
        raise HTTPException(404)


_CACHE: dict = {}


def overview() -> dict | None:
    import time
    hit = _CACHE.get("o")
    if hit and time.time() - hit[0] < 3600:
        return hit[1]
    data = _overview()
    if data is not None:
        _CACHE["o"] = (time.time(), data)
    return data


def _overview() -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        t = conn.execute("""SELECT (SELECT rows FROM sam.loads WHERE name = 'entities') AS entities, (SELECT source_date FROM sam.loads WHERE name = 'entities') AS source_date,
                                   (SELECT count(*) FROM sam.entities WHERE status = 'A') AS active""").fetchone()
        top = conn.execute("""SELECT e.uei, e.name, e.state, e.city, t.total, t.n_awards FROM sam.fed_totals t JOIN sam.entities e ON e.uei = t.uei
                              WHERE e.status = 'A' ORDER BY t.total DESC LIMIT 15""").fetchall()
        states = conn.execute("""SELECT state, count(*) AS n FROM sam.entities WHERE status = 'A' AND state IS NOT NULL GROUP BY 1 ORDER BY 2 DESC""").fetchall()
    return {"totals": t, "top": top, "states": states}


def search(q: str, state: str | None, naics: str, active_only: bool, limit: int = 80) -> dict:
    from loader.recalls import core
    q = q.strip()
    out = {"entities": []}
    if not (q or state or naics):
        return out
    with db.conn() as conn:
        if not _ok(conn):
            return out
        w, p = [], {"lim": limit}
        if q:
            if _UEI.match(q) and any(ch.isdigit() for ch in q) and q.upper() == q:
                w.append("e.uei = %(uei)s")
                p["uei"] = q
            elif _CAGE.match(q) and any(ch.isdigit() for ch in q) and q.upper() == q:
                w.append("e.cage = %(cage)s")
                p["cage"] = q
            else:
                c = core(q)
                if len(c) < 3:
                    return out
                w.append("e.name_norm LIKE %(c)s")
                p["c"] = c + "%"
        if state:
            w.append("e.state = %(st)s")
            p["st"] = state
        if naics:
            w.append("e.naics = %(na)s")
            p["na"] = naics
        if active_only:
            w.append("e.status = 'A'")
        out["entities"] = conn.execute(f"""SELECT e.uei, e.name, e.city, e.state, e.status, e.cage, e.naics, e.expires, t.total
                                           FROM sam.entities e LEFT JOIN sam.fed_totals t ON t.uei = e.uei WHERE {' AND '.join(w)}
                                           ORDER BY t.total DESC NULLS LAST, e.uei LIMIT %(lim)s""", p).fetchall()
    return out


def entity(uei: str) -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        e = conn.execute("SELECT * FROM sam.entities WHERE uei = %s", (uei,)).fetchone()
        if not e:
            return None
        t = conn.execute("SELECT * FROM sam.fed_totals WHERE uei = %s", (uei,)).fetchone()
        sb = None
        if conn.execute("SELECT to_regclass('sbir.firms') IS NOT NULL AS t").fetchone()["t"]:
            sb = conn.execute("SELECT fkey, name, awards, total FROM sbir.firms WHERE uei = %s LIMIT 1", (uei,)).fetchone()
        years = conn.execute("""SELECT fiscal_year, kind, sum(obligation) AS total, count(*) AS n FROM usa_awards WHERE recipient_uei = %s
                                GROUP BY 1, 2 ORDER BY 1 DESC, 2 LIMIT 40""", (uei,)).fetchall() if t else []
    return {"e": e, "t": t, "sbir": sb, "years": years}


@router.get("/federal-contractors", response_class=HTMLResponse)
def hub_page(request: Request, q: str = Query("", max_length=120), state: str = Query("", max_length=2), naics: str = Query("", max_length=6),
             all: int = Query(0, ge=0, le=1)):
    _gate()
    data = overview()
    if data is None:
        raise HTTPException(404)
    st = state.upper() if _ST.match(state) else None
    na = naics if _NAICS.match(naics) else ""
    found = search(q, st, na, not all) if (q.strip() or st or na) else None
    return _render(request, "sam.html", q=q, state=st or "", naics=na, all=all, found=found, **data)


@router.get("/federal-contractors/{uei}", response_class=HTMLResponse)
def entity_page(request: Request, uei: str):
    _gate()
    d = entity(uei.upper()) if _UEI.match(uei) else None
    if not d:
        raise HTTPException(404)
    return _render(request, "sam_entity.html", **d)
