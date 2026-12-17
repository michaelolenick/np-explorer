"""FDA medical devices (loader/fdadevice.py): /devices (search), /devices/clearance/<k_number> (510(k)), /devices/recall/<res_number>,
/devices/company/<key> (a firm's clearances and recalls) and /devices/code/<product code>.
Source: U.S. Food and Drug Administration, openFDA device downloads (https://open.fda.gov/apis/device/), public domain."""
from __future__ import annotations

import os
import re
import sys

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from app import db

router = APIRouter()
PUBLIC = os.environ.get("FDADEVICE_PUBLIC", "1") == "1"
SOURCE = ("U.S. Food and Drug Administration, openFDA device data (https://open.fda.gov/apis/device/): the 510(k) premarket notification database, "
          "the CDRH Medical Device Recall database, the FDA Enforcement Report and the device classification database. Public data of the U.S. "
          "government. openFDA data are unvalidated: do not rely on it for decisions about medical care.")
_K = re.compile(r"^[A-Za-z]{1,3}\d{5,7}$")
_RES = re.compile(r"^Z-\d{3,5}-\d{4}$", re.I)
_CODE = re.compile(r"^[A-Za-z0-9]{3}$")


def k_url(k: str) -> str:
    return f"https://www.accessdata.fda.gov/scripts/cdrh/cfdocs/cfpmn/pmn.cfm?ID={k}"


def summary_url(k: str) -> str | None:
    """The 510(k) summary or statement PDF at accessdata.fda.gov (year folder from the K number; only K numbers have the PDFs)."""
    m = re.fullmatch(r"K(\d\d)\d{4}", k or "")
    return f"https://www.accessdata.fda.gov/cdrh_docs/pdf{m[1]}/{k}.pdf" if m else None


def recall_url(cfres_id: str | None) -> str | None:
    return f"https://www.accessdata.fda.gov/scripts/cdrh/cfdocs/cfRES/res.cfm?ID={cfres_id}" if cfres_id else None


def code_url(code: str) -> str:
    return f"https://www.accessdata.fda.gov/scripts/cdrh/cfdocs/cfpcd/classification.cfm?search={code}"


def _render(request: Request, template: str, **ctx) -> HTMLResponse:
    from app.main import render
    return render(request, template, fdv=sys.modules[__name__], **ctx)


def _ok(conn) -> bool:
    return conn.execute("SELECT to_regclass('fdadevice.firms') IS NOT NULL AS t").fetchone()["t"]


def _gate():
    if not PUBLIC:
        raise HTTPException(404)


def overview() -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        t = conn.execute("""SELECT (SELECT count(*) FROM fdadevice.clearances) AS clearances, (SELECT count(DISTINCT event_number) FROM fdadevice.recalls) AS recall_events,
                                   (SELECT count(*) FROM fdadevice.recalls) AS recall_products, (SELECT count(*) FROM fdadevice.firms) AS firms,
                                   (SELECT max(decision_date) FROM fdadevice.clearances) AS last_clearance, (SELECT max(initiated) FROM fdadevice.recalls) AS last_recall,
                                   (SELECT source_date FROM fdadevice.loads WHERE name = 'recall') AS exported""").fetchone()
        class1 = conn.execute("""SELECT res_number, firm, firm_norm, product_description, reason, initiated, status FROM fdadevice.recalls
                                 WHERE classification = 'Class I' ORDER BY initiated DESC NULLS LAST LIMIT 15""").fetchall()
        firms = conn.execute("""SELECT key, name, state, class1_events, recall_events, clearances FROM fdadevice.firms
                                WHERE class1_events > 0 ORDER BY class1_events DESC LIMIT 15""").fetchall()
        recent = conn.execute("""SELECT k_number, device_name, applicant, applicant_norm, decision_date, decision FROM fdadevice.clearances
                                 ORDER BY decision_date DESC NULLS LAST, k_number DESC LIMIT 10""").fetchall()
    return {"totals": t, "class1": class1, "firms": firms, "recent": recent}


def search(q: str, limit: int = 60) -> dict:
    from loader.recalls import core
    q = q.strip()
    out = {"clearances": [], "recalls": [], "firms": [], "codes": []}
    if not q:
        return out
    with db.conn() as conn:
        if not _ok(conn):
            return out
        if _K.match(q):
            out["clearances"] = conn.execute("SELECT k_number, device_name, applicant, decision_date, decision, product_code FROM fdadevice.clearances WHERE k_number = %s", (q.upper(),)).fetchall()
            return out
        if _RES.match(q):
            out["recalls"] = conn.execute("SELECT res_number, firm, product_description, initiated, classification, status FROM fdadevice.recalls WHERE res_number = %s", (q.upper(),)).fetchall()
            return out
        if _CODE.match(q):
            out["codes"] = conn.execute("SELECT code, device_name, device_class, clearances, recalls FROM fdadevice.product_codes WHERE code = %s", (q.upper(),)).fetchall()
        c = core(q)
        if len(c) >= 3:
            out["firms"] = conn.execute("""SELECT key, name, state, clearances, recall_events, class1_events FROM fdadevice.firms WHERE key LIKE %s
                                           ORDER BY clearances + recall_events DESC LIMIT 25""", (c + "%",)).fetchall()
        if len(q) >= 3:
            out["codes"] += conn.execute("""SELECT code, device_name, device_class, clearances, recalls FROM fdadevice.product_codes
                                            WHERE device_name ILIKE %s ORDER BY clearances + recalls DESC LIMIT 25""", ("%" + q + "%",)).fetchall()
            out["clearances"] = conn.execute("""SELECT k_number, device_name, applicant, decision_date, decision, product_code FROM fdadevice.clearances
                                                WHERE upper(device_name) LIKE %s ORDER BY decision_date DESC NULLS LAST LIMIT %s""", (q.upper() + "%", limit)).fetchall()
    return out


def clearance(k: str) -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        c = conn.execute("""SELECT c.*, p.device_name AS code_name, p.definition, p.device_class AS code_class, p.regulation_number AS code_regulation, p.specialty
                            FROM fdadevice.clearances c LEFT JOIN fdadevice.product_codes p ON p.code = c.product_code WHERE c.k_number = %s""", (k,)).fetchone()
        if not c:
            return None
        recalls = conn.execute("""SELECT r.res_number, r.firm, r.product_description, r.initiated, r.classification, r.status, r.reason FROM fdadevice.recall_k rk
                                  JOIN fdadevice.recalls r ON r.res_number = rk.res_number WHERE rk.k_number = %s ORDER BY r.initiated DESC NULLS LAST LIMIT 100""", (k,)).fetchall()
        firm = conn.execute("SELECT key, name FROM fdadevice.firms WHERE key = %s", (c["applicant_norm"],)).fetchone() if c["applicant_norm"] else None
    return {"c": c, "recalls": recalls, "firm": firm}


def recall(res: str) -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        r = conn.execute("""SELECT r.*, p.device_name AS code_name, p.device_class AS code_class, p.regulation_number AS code_regulation
                            FROM fdadevice.recalls r LEFT JOIN fdadevice.product_codes p ON p.code = r.product_code WHERE r.res_number = %s""", (res,)).fetchone()
        if not r:
            return None
        ks = conn.execute("""SELECT c.k_number, c.device_name, c.applicant, c.decision_date FROM fdadevice.recall_k rk JOIN fdadevice.clearances c ON c.k_number = rk.k_number
                             WHERE rk.res_number = %s ORDER BY c.decision_date DESC""", (res,)).fetchall()
        siblings = conn.execute("""SELECT res_number, product_description, product_code FROM fdadevice.recalls WHERE event_number = %s AND res_number <> %s
                                   ORDER BY res_number LIMIT 50""", (r["event_number"], res)).fetchall() if r["event_number"] else []
        n_sib = conn.execute("SELECT count(*) AS n FROM fdadevice.recalls WHERE event_number = %s", (r["event_number"],)).fetchone()["n"] if r["event_number"] else 0
        firm = conn.execute("SELECT key, name FROM fdadevice.firms WHERE key = %s", (r["firm_norm"],)).fetchone() if r["firm_norm"] else None
    return {"r": r, "ks": ks, "siblings": siblings, "n_sib": n_sib, "firm": firm}


def company(key: str) -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        f = conn.execute("SELECT * FROM fdadevice.firms WHERE key = %s", (key,)).fetchone()
        if not f:
            return None
        cl = conn.execute("""SELECT k_number, device_name, decision_date, decision, product_code, review_days FROM fdadevice.clearances WHERE applicant_norm = %s
                             ORDER BY decision_date DESC NULLS LAST LIMIT 300""", (key,)).fetchall()
        rc = conn.execute("""SELECT res_number, product_description, initiated, classification, status, reason, product_code FROM fdadevice.recalls WHERE firm_norm = %s
                             ORDER BY (classification = 'Class I') DESC NULLS LAST, initiated DESC NULLS LAST LIMIT 300""", (key,)).fetchall()
        codes = conn.execute("""SELECT p.code, p.device_name, count(*) AS n FROM fdadevice.clearances c JOIN fdadevice.product_codes p ON p.code = c.product_code
                                WHERE c.applicant_norm = %s GROUP BY 1, 2 ORDER BY n DESC LIMIT 15""", (key,)).fetchall()
    return {"f": f, "cl": cl, "rc": rc, "codes": codes}


def code(c: str) -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        p = conn.execute("SELECT * FROM fdadevice.product_codes WHERE code = %s", (c,)).fetchone()
        if not p:
            return None
        cl = conn.execute("""SELECT k_number, device_name, applicant, applicant_norm, decision_date, decision FROM fdadevice.clearances WHERE product_code = %s
                             ORDER BY decision_date DESC NULLS LAST LIMIT 100""", (c,)).fetchall()
        rc = conn.execute("""SELECT res_number, firm, firm_norm, product_description, initiated, classification, status FROM fdadevice.recalls WHERE product_code = %s
                             ORDER BY initiated DESC NULLS LAST LIMIT 100""", (c,)).fetchall()
        firms = conn.execute("""SELECT f.key, f.name, count(*) AS n FROM fdadevice.clearances c JOIN fdadevice.firms f ON f.key = c.applicant_norm
                                WHERE c.product_code = %s GROUP BY 1, 2 ORDER BY n DESC LIMIT 15""", (c,)).fetchall()
    return {"p": p, "cl": cl, "rc": rc, "firms": firms}


@router.get("/devices", response_class=HTMLResponse)
def hub_page(request: Request, q: str = Query("", max_length=120)):
    _gate()
    data = overview()
    if data is None:
        raise HTTPException(404)
    found = search(q) if q.strip() else None
    return _render(request, "devices.html", q=q, found=found, **data)


@router.get("/devices/clearance/{k}", response_class=HTMLResponse)
def clearance_page(request: Request, k: str):
    _gate()
    d = clearance(k.upper()) if _K.match(k) else None
    if not d:
        raise HTTPException(404)
    return _render(request, "device_clearance.html", **d)


@router.get("/devices/recall/{res}", response_class=HTMLResponse)
def recall_page(request: Request, res: str):
    _gate()
    d = recall(res.upper()) if _RES.match(res) else None
    if not d:
        raise HTTPException(404)
    return _render(request, "device_recall.html", **d)


@router.get("/devices/company/{key:path}", response_class=HTMLResponse)
def company_page(request: Request, key: str):
    _gate()
    d = company(key)
    if not d:
        raise HTTPException(404)
    return _render(request, "device_company.html", **d)


@router.get("/devices/code/{c}", response_class=HTMLResponse)
def code_page(request: Request, c: str):
    _gate()
    d = code(c.upper()) if _CODE.match(c) else None
    if not d:
        raise HTTPException(404)
    return _render(request, "device_code.html", **d)
