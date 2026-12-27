"""Alaska business and professional licenses (loader/alaska.py): /alaska-licenses (search, by program), /alaska-licenses/<kind>/<number>.
Source: Alaska Division of Corporations, Business and Professional Licensing (https://www.commerce.alaska.gov/cbp/main/dbDownload/)."""
from __future__ import annotations

import logging
import re
import sys
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from app import db
from loader.alaska import PAGE, RUN

router = APIRouter()
log = logging.getLogger("np.alaska")
SOURCE = "Alaska Division of Corporations, Business and Professional Licensing, license download files"
KINDS = {"business": "Business license", "professional": "Professional license"}
COLS = "kind, num, name, owners, is_org, program, type, status, issued, expires, city, state, entity_id"


def url(kind: str, num: str) -> str:
    return f"/alaska-licenses/{kind}/{quote(num, safe='')}"


def key_url(key: str) -> str:
    kind, _, num = key.partition(":")
    return url(kind, num)


def _render(request: Request, template: str, **ctx) -> HTMLResponse:
    from app.main import render
    return render(request, template, ak=sys.modules[__name__], **ctx)


def _ok(conn) -> bool:
    return conn.execute("SELECT to_regclass('alaska.licenses') IS NOT NULL AS t").fetchone()["t"]


def files(conn) -> dict:
    """{kind: the date of the file loaded}"""
    marks = {r["source"]: r["mark"] for r in conn.execute("SELECT source, mark FROM biz_runs WHERE source = ANY(%s)", (list(RUN.values()),)).fetchall()}
    return {k: (marks.get(s) or "").split("|")[0] for k, s in RUN.items()}


def overview() -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        programs = conn.execute("""SELECT program, count(*) AS n, count(*) FILTER (WHERE status = 'Active') AS active FROM alaska.licenses
                                   WHERE kind = 'professional' GROUP BY 1 ORDER BY 2 DESC, 1""").fetchall()
        n = conn.execute("SELECT count(*) AS n FROM alaska.licenses WHERE kind = 'business'").fetchone()["n"]
        return {"programs": programs, "n_business": n, "n_professional": sum(p["n"] for p in programs), "files": files(conn)}


def search(q: str, kind: str = "", program: str = "", limit: int = 200) -> list[dict]:
    """By license number, business name, or owner (names that start with q; an owner's whole name)."""
    from loader.recalls import core
    q = q.strip()
    c = core(q)
    if not program and len(c) < 3 and not re.fullmatch(r"[A-Za-z]*\d+", q):
        return []
    w, p = [], {"lim": limit, "num": q.upper(), "c": c, "like": re.sub(r"([%_\\])", r"\\\1", c) + "%"}
    if q:
        w.append("(num = %(num)s OR (%(c)s <> '' AND (name_core LIKE %(like)s OR owner_cores @> ARRAY[%(c)s])))")
    if kind in KINDS:
        w.append("kind = %(kind)s")
        p["kind"] = kind
    if program:
        w.append("program = %(program)s")
        p["program"] = program
    with db.conn() as conn:
        if not _ok(conn):
            return []
        return conn.execute(f"SELECT {COLS} FROM alaska.licenses WHERE {' AND '.join(w)} ORDER BY (name_core = %(c)s) DESC NULLS LAST, name, num LIMIT %(lim)s", p).fetchall()


def for_entity(state: str, entity_id: str) -> list[dict]:
    """The licenses of a business in the Alaska registry, for its page."""
    if state != "AK":
        return []
    try:
        with db.conn() as conn:
            if not _ok(conn):
                return []
            return conn.execute(f"SELECT {COLS} FROM alaska.licenses WHERE entity_id = %s ORDER BY kind, name, num LIMIT 100", (entity_id,)).fetchall()
    except Exception:  # noqa: BLE001
        log.exception("licenses of %s", entity_id)
        return []


@router.get("/alaska-licenses", response_class=HTMLResponse)
def hub_page(request: Request, q: str = Query("", max_length=120), kind: str = Query("", max_length=20), program: str = Query("", max_length=120)):
    data = overview()
    if data is None:
        raise HTTPException(404)
    found = search(q, kind, program) if q.strip() or program else None
    return _render(request, "alaska_licenses.html", q=q, kind=kind if kind in KINDS else "", program=program, found=found, **data)


@router.get("/alaska-licenses/{kind}/{num}", response_class=HTMLResponse)
def license_page(request: Request, kind: str, num: str):
    if kind not in KINDS:
        raise HTTPException(404)
    with db.conn() as conn:
        x = conn.execute("SELECT * FROM alaska.licenses WHERE kind = %s AND num = %s", (kind, num)).fetchone() if _ok(conn) else None
        if not x:
            raise HTTPException(404)
        entity = conn.execute("SELECT entity_id, name, entity_type, status FROM biz_entities WHERE state = 'AK' AND entity_id = %s",
                              (x["entity_id"],)).fetchone() if x["entity_id"] else None
        same = conn.execute(f"SELECT {COLS} FROM alaska.licenses WHERE owner_cores && %s AND NOT (kind = %s AND num = %s) ORDER BY kind, name, num LIMIT 50",
                            (x["owner_cores"], kind, num)).fetchall() if x["owner_cores"] else []
        day = files(conn)[kind]
    return _render(request, "alaska_license.html", x=x, entity=entity, same=same, day=day)
