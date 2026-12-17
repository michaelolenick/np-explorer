"""NHTSA vehicle safety (loader/nhtsa.py): /nhtsa (search), /nhtsa/recall/<campaign>, /nhtsa/investigation/<action>, /nhtsa/manufacturer/<key>
and /nhtsa/model/<make>/<model>. Source: National Highway Traffic Safety Administration flat files (https://www.nhtsa.gov/nhtsa-datasets-and-apis),
public domain."""
from __future__ import annotations

import os
import re
import sys

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from app import db

router = APIRouter()
PUBLIC = os.environ.get("NHTSA_PUBLIC", "1") == "1"
DATASETS = "https://www.nhtsa.gov/nhtsa-datasets-and-apis"
SOURCE = ("National Highway Traffic Safety Administration (NHTSA), Office of Defects Investigation flat files (https://www.nhtsa.gov/nhtsa-datasets-and-apis): "
          "safety recall campaigns, defect investigations and owner complaints. Public data of the U.S. government. Complaints are reports from vehicle "
          "owners, not findings by NHTSA; narratives, cities and vehicle identification numbers are not shown here.")
_CAMP = re.compile(r"^[0-9]{2}[A-Za-z][0-9]{3}[0-9A-Za-z]{0,3}$")
_ACTION = re.compile(r"^[A-Za-z]{2}[0-9]{2}[0-9]{3,4}$")


def recall_url(campno: str) -> str:
    return f"https://www.nhtsa.gov/recalls?nhtsaId={campno}"


def _render(request: Request, template: str, **ctx) -> HTMLResponse:
    from app.main import render
    return render(request, template, nh=sys.modules[__name__], **ctx)


def _ok(conn) -> bool:
    return conn.execute("SELECT to_regclass('nhtsa.manufacturers') IS NOT NULL AS t").fetchone()["t"]


def _gate():
    if not PUBLIC:
        raise HTTPException(404)


def overview() -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        t = conn.execute("""SELECT (SELECT count(*) FROM nhtsa.campaigns) AS campaigns, (SELECT sum(units) FROM nhtsa.campaigns) AS units,
                                   (SELECT count(*) FROM nhtsa.investigations) AS investigations, (SELECT count(*) FROM nhtsa.complaints) AS complaints,
                                   (SELECT sum(deaths) FROM nhtsa.complaints) AS deaths, (SELECT max(received) FROM nhtsa.complaints) AS last_complaint,
                                   (SELECT max(received) FROM nhtsa.campaigns) AS last_recall, (SELECT source_date FROM nhtsa.loads WHERE name = 'complaints') AS source_date""").fetchone()
        recent = conn.execute("""SELECT campno, mfr_name, mfr_norm, defect, units, received, makes, models FROM nhtsa.campaigns ORDER BY received DESC NULLS LAST, campno DESC LIMIT 12""").fetchall()
        mfrs = conn.execute("""SELECT key, name, campaigns, units, complaints, deaths FROM nhtsa.manufacturers WHERE campaigns > 0 ORDER BY campaigns DESC LIMIT 15""").fetchall()
    return {"totals": t, "recent": recent, "mfrs": mfrs}


def search(q: str, limit: int = 60) -> dict:
    from loader.recalls import core
    q = q.strip()
    out = {"campaigns": [], "mfrs": [], "models": []}
    if not q:
        return out
    with db.conn() as conn:
        if not _ok(conn):
            return out
        if _CAMP.match(q):
            out["campaigns"] = conn.execute("SELECT campno, mfr_name, defect, units, received FROM nhtsa.campaigns WHERE campno = %s", (q.upper(),)).fetchall()
            if out["campaigns"]:
                return out
        c = core(q)
        if len(c) >= 3:
            out["mfrs"] = conn.execute("SELECT key, name, campaigns, units, complaints FROM nhtsa.manufacturers WHERE key LIKE %s ORDER BY campaigns DESC, complaints DESC LIMIT 25", (c + "%",)).fetchall()
        if len(q) >= 2:
            u = q.upper()
            out["models"] = conn.execute("""SELECT make, model, complaints, deaths, recalls FROM nhtsa.models WHERE make = %s OR (make || ' ' || model) LIKE %s
                                            ORDER BY complaints DESC LIMIT %s""", (u, u + "%", limit)).fetchall()
    return out


def campaign(campno: str) -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        c = conn.execute("SELECT * FROM nhtsa.campaigns WHERE campno = %s", (campno,)).fetchone()
        if not c:
            return None
        veh = conn.execute("SELECT make, model, year, component FROM nhtsa.recall_vehicles WHERE campno = %s ORDER BY make, model, year LIMIT 300", (campno,)).fetchall()
        inv = conn.execute("SELECT action, subject, opened FROM nhtsa.investigations WHERE campno = %s ORDER BY opened", (campno,)).fetchall()
        m = conn.execute("SELECT key FROM nhtsa.manufacturers WHERE key = %s", (c["mfr_norm"],)).fetchone() if c["mfr_norm"] else None
    return {"c": c, "veh": veh, "inv": inv, "mfr": m}


def investigation(action: str) -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        i = conn.execute("SELECT * FROM nhtsa.investigations WHERE action = %s", (action,)).fetchone()
        if not i:
            return None
        camp = conn.execute("SELECT campno, units, received FROM nhtsa.campaigns WHERE campno = %s", (i["campno"],)).fetchone() if i["campno"] else None
        m = conn.execute("SELECT key FROM nhtsa.manufacturers WHERE key = %s", (i["mfr_norm"],)).fetchone() if i["mfr_norm"] else None
    return {"i": i, "camp": camp, "mfr": m}


def manufacturer(key: str) -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        m = conn.execute("SELECT * FROM nhtsa.manufacturers WHERE key = %s", (key,)).fetchone()
        if not m:
            return None
        camps = conn.execute("""SELECT campno, defect, units, received, makes, models FROM nhtsa.campaigns WHERE mfr_norm = %s ORDER BY received DESC NULLS LAST LIMIT 200""", (key,)).fetchall()
        invs = conn.execute("SELECT action, kind, subject, opened, closed FROM nhtsa.investigations WHERE mfr_norm = %s ORDER BY opened DESC NULLS LAST LIMIT 100", (key,)).fetchall()
        models = conn.execute("""SELECT make, model, count(*) AS complaints, coalesce(sum(deaths), 0) AS deaths FROM nhtsa.complaints WHERE mfr_norm = %s AND make IS NOT NULL AND model IS NOT NULL
                                 GROUP BY 1, 2 ORDER BY complaints DESC LIMIT 25""", (key,)).fetchall()
    return {"m": m, "camps": camps, "invs": invs, "models": models}


def model(make: str, mdl: str) -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        m = conn.execute("SELECT * FROM nhtsa.models WHERE make = %s AND model = %s", (make, mdl)).fetchone()
        if not m:
            return None
        years = conn.execute("""SELECT year, count(*) AS complaints, count(*) FILTER (WHERE crash) AS crashes, count(*) FILTER (WHERE fire) AS fires,
                                       coalesce(sum(injured), 0) AS injuries, coalesce(sum(deaths), 0) AS deaths FROM nhtsa.complaints
                                WHERE make = %s AND model = %s GROUP BY year ORDER BY year DESC NULLS LAST""", (make, mdl)).fetchall()
        comps = conn.execute("""SELECT component, count(*) AS n FROM nhtsa.complaints WHERE make = %s AND model = %s AND component IS NOT NULL GROUP BY 1 ORDER BY n DESC LIMIT 12""",
                             (make, mdl)).fetchall()
        recalls = conn.execute("""SELECT c.campno, c.defect, c.units, c.received, c.mfr_name, c.mfr_norm FROM nhtsa.campaigns c
                                  WHERE c.campno IN (SELECT campno FROM nhtsa.recall_vehicles WHERE make = %s AND model = %s) ORDER BY c.received DESC NULLS LAST LIMIT 100""", (make, mdl)).fetchall()
        invs = conn.execute("""SELECT action, kind, subject, opened FROM nhtsa.investigations WHERE %s = ANY(makes) AND %s = ANY(models) ORDER BY opened DESC NULLS LAST LIMIT 50""", (make, mdl)).fetchall()
    return {"m": m, "years": years, "comps": comps, "recalls": recalls, "invs": invs}


@router.get("/nhtsa", response_class=HTMLResponse)
def hub_page(request: Request, q: str = Query("", max_length=120)):
    _gate()
    data = overview()
    if data is None:
        raise HTTPException(404)
    return _render(request, "nhtsa.html", q=q, found=search(q) if q.strip() else None, **data)


@router.get("/nhtsa/recall/{campno}", response_class=HTMLResponse)
def recall_page(request: Request, campno: str):
    _gate()
    d = campaign(campno.upper()) if _CAMP.match(campno) else None
    if not d:
        raise HTTPException(404)
    return _render(request, "nhtsa_recall.html", **d)


@router.get("/nhtsa/investigation/{action}", response_class=HTMLResponse)
def investigation_page(request: Request, action: str):
    _gate()
    d = investigation(action.upper()) if _ACTION.match(action) else None
    if not d:
        raise HTTPException(404)
    return _render(request, "nhtsa_investigation.html", **d)


@router.get("/nhtsa/manufacturer/{key:path}", response_class=HTMLResponse)
def manufacturer_page(request: Request, key: str):
    _gate()
    d = manufacturer(key)
    if not d:
        raise HTTPException(404)
    return _render(request, "nhtsa_manufacturer.html", **d)


@router.get("/nhtsa/model/{make}/{mdl:path}", response_class=HTMLResponse)
def model_page(request: Request, make: str, mdl: str):
    _gate()
    d = model(make, mdl) or model(make.upper(), mdl.upper())
    if not d:
        raise HTTPException(404)
    return _render(request, "nhtsa_model.html", **d)
