"""FCC radio licenses held by organizations (loader/fcculs.py): /spectrum (search), /spectrum/license/<usi>, /spectrum/licensee/<key>.
Source: Federal Communications Commission, Universal Licensing System complete license databases (https://www.fcc.gov/wireless/data/public-access-files-database-downloads), public domain."""
from __future__ import annotations

import os
import re
import sys

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from app import db
from loader.fcculs import GROUPS, LICENSE_PAGE, STATUS

router = APIRouter()
PUBLIC = os.environ.get("FCC_PUBLIC", "1") == "1"
DATASETS = "https://www.fcc.gov/wireless/data/public-access-files-database-downloads"
SOURCE = ("Federal Communications Commission (FCC), Universal Licensing System complete license databases (" + DATASETS + "). Public data of the U.S. government. "
          "Only licenses held by organizations are shown, for broadcast auxiliary, commercial and private land mobile, cellular, fixed microwave, paging, "
          "market-based and auction, MDS/ITFS and marine coast services; amateur, GMRS, ship and aircraft licenses, which are held by individuals, are not "
          "loaded, and no telephone numbers, e-mail addresses or street addresses are shown.")
_ST = re.compile(r"^[A-Za-z]{2}$")
_CALL = re.compile(r"^[A-Za-z0-9]{3,12}$")


def license_url(usi) -> str:
    return f"{LICENSE_PAGE}{usi}"


def status_label(s):
    return STATUS.get(s or "", s or "")


def group_label(g):
    return GROUPS.get(g, g)


def _render(request: Request, template: str, **ctx) -> HTMLResponse:
    from app.main import render
    return render(request, template, fc=sys.modules[__name__], **ctx)


def _ok(conn) -> bool:
    return conn.execute("SELECT to_regclass('fcc.licensees') IS NOT NULL AS t").fetchone()["t"]


def _gate():
    if not PUBLIC:
        raise HTTPException(404)


def overview() -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        t = conn.execute("""SELECT (SELECT rows FROM fcc.loads WHERE name = 'licenses') AS licenses, (SELECT source_date FROM fcc.loads WHERE name = 'licenses') AS source_date,
                                   count(*) AS licensees, sum(active) AS active FROM fcc.licensees""").fetchone()
        top = conn.execute("""SELECT ekey, name, state, active, licenses, grants_2y FROM fcc.licensees ORDER BY active DESC, ekey LIMIT 15""").fetchall()
    return {"totals": t, "top": top}


def search(q: str, state: str | None, limit: int = 80) -> dict:
    from loader.recalls import core
    q = q.strip()
    out = {"licensees": [], "licenses": []}
    if not q and not state:
        return out
    with db.conn() as conn:
        if not _ok(conn):
            return out
        if q and _CALL.match(q) and any(ch.isdigit() for ch in q):
            out["licenses"] = conn.execute("""SELECT usi, call_sign, licensee, ekey, grp, service, status, grant_date, expired FROM fcc.licenses WHERE call_sign = %s ORDER BY grant_date DESC NULLS LAST LIMIT 40""",
                                           (q.upper(),)).fetchall()
        c = core(q) if q else ""
        w, p = [], {"lim": limit}
        if q:
            if len(c) < 3:
                return out
            w.append("name_norm LIKE %(c)s")
            p["c"] = c + "%"
        if state:
            w.append("state = %(st)s")
            p["st"] = state
        out["licensees"] = conn.execute(f"SELECT ekey, name, state, city, active, licenses FROM fcc.licensees WHERE {' AND '.join(w)} ORDER BY active DESC, ekey LIMIT %(lim)s", p).fetchall()
    return out


def license(usi: int) -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        r = conn.execute("SELECT * FROM fcc.licenses WHERE usi = %s", (usi,)).fetchone()
        if not r:
            return None
        e = conn.execute("SELECT ekey, name, licenses, active FROM fcc.licensees WHERE ekey = %s", (r["ekey"],)).fetchone()
    return {"l": r, "e": e}


def licensee(key: str) -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        e = conn.execute("SELECT * FROM fcc.licensees WHERE ekey = %s", (key,)).fetchone()
        if not e:
            return None
        lic = conn.execute("""SELECT usi, call_sign, grp, service, status, grant_date, expired, city, state FROM fcc.licenses WHERE ekey = %s
                              ORDER BY (status = 'A') DESC, grant_date DESC NULLS LAST LIMIT 200""", (key,)).fetchall()
        states = conn.execute("SELECT state, count(*) AS n FROM fcc.licenses WHERE ekey = %s AND status = 'A' AND state IS NOT NULL GROUP BY 1 ORDER BY n DESC LIMIT 12", (key,)).fetchall()
    return {"e": e, "lic": lic, "states": states}


@router.get("/spectrum", response_class=HTMLResponse)
def hub_page(request: Request, q: str = Query("", max_length=120), state: str = Query("", max_length=2)):
    _gate()
    data = overview()
    if data is None:
        raise HTTPException(404)
    st = state.upper() if _ST.match(state) else None
    found = search(q, st) if q.strip() or st else None
    return _render(request, "spectrum.html", q=q, state=st or "", found=found, **data)


@router.get("/spectrum/license/{usi}", response_class=HTMLResponse)
def license_page(request: Request, usi: str):
    _gate()
    d = license(int(usi)) if usi.isdigit() and len(usi) <= 12 else None
    if not d:
        raise HTTPException(404)
    return _render(request, "spectrum_license.html", **d)


@router.get("/spectrum/licensee/{key:path}", response_class=HTMLResponse)
def licensee_page(request: Request, key: str):
    _gate()
    d = licensee(key)
    if not d:
        raise HTTPException(404)
    return _render(request, "spectrum_licensee.html", **d)
