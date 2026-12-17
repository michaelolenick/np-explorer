"""ClinicalTrials.gov (loader/clinicaltrials.py): /trials (search), /trials/study/<NCT>, /trials/sponsor/<key>, /trials/condition/<key>.
Source: U.S. National Library of Medicine, ClinicalTrials.gov (https://clinicaltrials.gov, API v2), public domain."""
from __future__ import annotations

import os
import re
import sys

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from app import db
from loader.clinicaltrials import STATUS

router = APIRouter()
PUBLIC = os.environ.get("CLINICALTRIALS_PUBLIC", "1") == "1"
SOURCE = ("U.S. National Library of Medicine, ClinicalTrials.gov (https://clinicaltrials.gov, data API v2): studies are registered and updated by "
          "their sponsors and investigators; ClinicalTrials.gov does not verify them. Public data of the U.S. government.")
_NCT = re.compile(r"^NCT\d{8}$", re.I)


def study_url(nct: str) -> str:
    return f"https://clinicaltrials.gov/study/{nct}"


def status_label(s: str | None) -> str:
    return STATUS.get(s or "", (s or "").replace("_", " ").capitalize())


def phase_label(p: str | None) -> str:
    return (p or "").replace("PHASE", "Phase ").replace("EARLY_Phase ", "Early phase ").replace("NA", "Not applicable").replace(",", " /") if p else ""


def _render(request: Request, template: str, **ctx) -> HTMLResponse:
    from app.main import render
    return render(request, template, ct=sys.modules[__name__], **ctx)


def _ok(conn) -> bool:
    return conn.execute("SELECT to_regclass('ct.sponsors') IS NOT NULL AS t").fetchone()["t"]


def _gate():
    if not PUBLIC:
        raise HTTPException(404)


def overview() -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        t = conn.execute("""SELECT (SELECT count(*) FROM ct.studies) AS studies, (SELECT count(*) FROM ct.sponsors) AS sponsors,
                                   (SELECT count(*) FROM ct.studies WHERE results_overdue) AS overdue, (SELECT count(*) FROM ct.studies WHERE status = 'TERMINATED') AS terminated,
                                   (SELECT max(last_update) FROM ct.studies) AS last_update, (SELECT source_date FROM ct.loads WHERE name = 'studies') AS source_date""").fetchone()
        overdue = conn.execute("""SELECT key, name, class, results_overdue, studies FROM ct.sponsors WHERE results_overdue > 0 ORDER BY results_overdue DESC LIMIT 15""").fetchall()
        biggest = conn.execute("""SELECT key, name, class, studies, phase3, with_results FROM ct.sponsors ORDER BY studies DESC LIMIT 15""").fetchall()
    return {"totals": t, "overdue": overdue, "biggest": biggest}


def search(q: str, limit: int = 60) -> dict:
    from loader.recalls import core
    q = q.strip()
    out = {"studies": [], "sponsors": [], "conditions": []}
    if not q:
        return out
    with db.conn() as conn:
        if not _ok(conn):
            return out
        if _NCT.match(q):
            out["studies"] = conn.execute("SELECT nct_id, title, sponsor, status, phase, start_date FROM ct.studies WHERE nct_id = %s", (q.upper(),)).fetchall()
            return out
        c = core(q)
        if len(c) >= 3:
            out["sponsors"] = conn.execute("""SELECT key, name, class, studies, results_overdue FROM ct.sponsors WHERE key LIKE %s ORDER BY studies DESC LIMIT 25""", (c + "%",)).fetchall()
        k = re.sub(r"\s+", " ", q.lower())
        if len(k) >= 3:
            out["conditions"] = conn.execute("SELECT ckey, name, studies FROM ct.conditions WHERE ckey LIKE %s ORDER BY studies DESC LIMIT 25", (k + "%",)).fetchall()
            out["studies"] = conn.execute("""SELECT nct_id, title, sponsor, status, phase, start_date FROM ct.studies WHERE upper(title) LIKE %s
                                             ORDER BY last_update DESC NULLS LAST LIMIT %s""", (q.upper() + "%", limit)).fetchall()
    return out


def study(nct: str) -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        s = conn.execute("SELECT * FROM ct.studies WHERE nct_id = %s", (nct,)).fetchone()
        if not s:
            return None
        locs = conn.execute("SELECT facility, city, state, country FROM ct.locations WHERE nct_id = %s ORDER BY country, state NULLS LAST, city, facility LIMIT 200", (nct,)).fetchall()
        sp = conn.execute("SELECT key, name FROM ct.sponsors WHERE key = %s", (s["sponsor_norm"],)).fetchone() if s["sponsor_norm"] else None
        conds = conn.execute("SELECT ckey, name FROM ct.conditions WHERE ckey IN (SELECT ckey FROM ct.study_conditions WHERE nct_id = %s) ORDER BY studies DESC", (nct,)).fetchall()
    return {"s": s, "locs": locs, "sp": sp, "conds": conds}


def sponsor(key: str) -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        c = conn.execute("SELECT * FROM ct.sponsors WHERE key = %s", (key,)).fetchone()
        if not c:
            return None
        rows = conn.execute("""SELECT nct_id, title, status, phase, start_date, enrollment, results_overdue, has_results FROM ct.studies WHERE sponsor_norm = %s
                               ORDER BY results_overdue DESC, last_update DESC NULLS LAST LIMIT 300""", (key,)).fetchall()
        statuses = conn.execute("SELECT status, count(*) AS n FROM ct.studies WHERE sponsor_norm = %s GROUP BY 1 ORDER BY 2 DESC", (key,)).fetchall()
    return {"c": c, "rows": rows, "statuses": statuses}


def condition(key: str) -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        c = conn.execute("SELECT * FROM ct.conditions WHERE ckey = %s", (key,)).fetchone()
        if not c:
            return None
        rows = conn.execute("""SELECT s.nct_id, s.title, s.sponsor, s.sponsor_norm, s.status, s.phase, s.start_date FROM ct.study_conditions sc JOIN ct.studies s ON s.nct_id = sc.nct_id
                               WHERE sc.ckey = %s ORDER BY s.last_update DESC NULLS LAST LIMIT 200""", (key,)).fetchall()
        sponsors = conn.execute("""SELECT s.sponsor_norm AS key, max(s.sponsor) AS name, count(*) AS n FROM ct.study_conditions sc JOIN ct.studies s ON s.nct_id = sc.nct_id
                                   WHERE sc.ckey = %s AND s.sponsor_norm IS NOT NULL GROUP BY 1 ORDER BY n DESC LIMIT 12""", (key,)).fetchall()
    return {"c": c, "rows": rows, "sponsors": sponsors}


@router.get("/trials", response_class=HTMLResponse)
def hub_page(request: Request, q: str = Query("", max_length=120)):
    _gate()
    data = overview()
    if data is None:
        raise HTTPException(404)
    return _render(request, "trials.html", q=q, found=search(q) if q.strip() else None, **data)


@router.get("/trials/study/{nct}", response_class=HTMLResponse)
def study_page(request: Request, nct: str):
    _gate()
    d = study(nct.upper()) if _NCT.match(nct) else None
    if not d:
        raise HTTPException(404)
    return _render(request, "trial_study.html", **d)


@router.get("/trials/sponsor/{key:path}", response_class=HTMLResponse)
def sponsor_page(request: Request, key: str):
    _gate()
    d = sponsor(key)
    if not d:
        raise HTTPException(404)
    return _render(request, "trial_sponsor.html", **d)


@router.get("/trials/condition/{key:path}", response_class=HTMLResponse)
def condition_page(request: Request, key: str):
    _gate()
    d = condition(key)
    if not d:
        raise HTTPException(404)
    return _render(request, "trial_condition.html", **d)
