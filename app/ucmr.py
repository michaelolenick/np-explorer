"""EPA UCMR drinking water testing (loader/ucmr.py): /water (search, highest PFAS), /water/system/<PWSID>.
Source: U.S. EPA, Unregulated Contaminant Monitoring Rule occurrence data (https://www.epa.gov/dwucmr/occurrence-data-unregulated-contaminant-monitoring-rule), public domain."""
from __future__ import annotations

import os
import re
import sys

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from app import db
from loader.ucmr import PAGE

router = APIRouter()
PUBLIC = os.environ.get("UCMR_PUBLIC", "1") == "1"
SOURCE = ("U.S. Environmental Protection Agency, Unregulated Contaminant Monitoring Rule (UCMR) occurrence data, rounds 3 (2013-2015), 4 (2018-2020) and 5 "
          "(2023-2025) (" + PAGE + "). Public data of the U.S. government. Values are the highest result for each contaminant in a round, in nanograms "
          "per liter (parts per trillion) for PFAS and micrograms per liter for the rest; a result below the reporting level counts as not detected. "
          "EPA's April 2024 drinking water rule set limits of 4 ng/L for PFOA and PFOS and 10 ng/L for PFHxS, PFNA and HFPO-DA; the highest sample "
          "is shown here, which is not a finding that the system violated a limit.")
_PWS = re.compile(r"^[A-Za-z0-9]{9}$")
_ST = re.compile(r"^[A-Za-z]{2}$")
SIZES = {"VS": "Very small", "S": "Small", "M": "Medium", "L": "Large", "VL": "Very large"}


def ng(v):
    return None if v is None else float(v) * 1000


def _render(request: Request, template: str, **ctx) -> HTMLResponse:
    from app.main import render
    return render(request, template, uc=sys.modules[__name__], **ctx)


def _ok(conn) -> bool:
    return conn.execute("SELECT to_regclass('ucmr.systems') IS NOT NULL AS t").fetchone()["t"]


def _gate():
    if not PUBLIC:
        raise HTTPException(404)


def overview() -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        t = conn.execute("""SELECT count(*) AS systems, count(*) FILTER (WHERE pfas_detected > 0) AS pfas_systems, count(*) FILTER (WHERE pfoa_max >= 0.004 OR pfos_max >= 0.004) AS over4,
                                   (SELECT rows FROM ucmr.loads WHERE name = 'results') AS results FROM ucmr.systems""").fetchone()
        top = conn.execute("""SELECT pwsid, name, state, size, pfoa_max, pfos_max, pfas_detected FROM ucmr.systems WHERE greatest(pfoa_max, pfos_max) IS NOT NULL
                              ORDER BY greatest(pfoa_max, pfos_max) DESC, pwsid LIMIT 15""").fetchall()
    return {"totals": t, "top": top}


def search(q: str, state: str | None, limit: int = 100) -> list:
    from loader.recalls import core
    q = q.strip()
    if not q and not state:
        return []
    with db.conn() as conn:
        if not _ok(conn):
            return []
        cols = "pwsid, name, state, size, pfas_detected, pfoa_max, pfos_max"
        if re.fullmatch(r"\d{5}", q):
            return conn.execute(f"SELECT {cols} FROM ucmr.systems WHERE %s = ANY(zips) ORDER BY greatest(pfoa_max, pfos_max) DESC NULLS LAST LIMIT %s", (q, limit)).fetchall()
        if _PWS.match(q) and q[:2].isdigit():
            return conn.execute(f"SELECT {cols} FROM ucmr.systems WHERE pwsid = %s", (q.upper(),)).fetchall()
        w, p = [], {"lim": limit}
        if q:
            c = core(q)
            if len(c) < 3:
                return []
            w.append("name_norm LIKE %(c)s")
            p["c"] = c + "%"
        if state:
            w.append("state = %(st)s")
            p["st"] = state
        return conn.execute(f"SELECT {cols} FROM ucmr.systems WHERE {' AND '.join(w)} ORDER BY greatest(pfoa_max, pfos_max) DESC NULLS LAST, pwsid LIMIT %(lim)s", p).fetchall()


def system(pwsid: str) -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        s = conn.execute("SELECT * FROM ucmr.systems WHERE pwsid = %s", (pwsid,)).fetchone()
        if not s:
            return None
        rows = conn.execute("""SELECT round, contaminant, pfas, mrl, units, samples, detects, max_value, last_date FROM ucmr.results WHERE pwsid = %s
                               ORDER BY pfas DESC, detects DESC, max_value DESC NULLS LAST, round DESC, contaminant""", (pwsid,)).fetchall()
        same = conn.execute("""SELECT pwsid, name, pfoa_max, pfos_max FROM ucmr.systems WHERE name_norm = %s AND pwsid <> %s AND state IS NOT DISTINCT FROM %s ORDER BY pwsid LIMIT 10""",
                            (s["name_norm"], pwsid, s["state"])).fetchall() if s["name_norm"] else []
    return {"s": s, "rows": rows, "same": same}


@router.get("/water", response_class=HTMLResponse)
def hub_page(request: Request, q: str = Query("", max_length=120), state: str = Query("", max_length=2)):
    _gate()
    data = overview()
    if data is None:
        raise HTTPException(404)
    st = state.upper() if _ST.match(state) else None
    found = search(q, st) if q.strip() or st else None
    return _render(request, "water.html", q=q, state=st or "", found=found, **data)


@router.get("/water/system/{pwsid}", response_class=HTMLResponse)
def system_page(request: Request, pwsid: str):
    _gate()
    d = system(pwsid.upper()) if _PWS.match(pwsid) else None
    if not d:
        raise HTTPException(404)
    return _render(request, "water_system.html", **d)
