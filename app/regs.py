"""Federal rulemaking dockets and who commented (loader/regs.py): /regulations (search, by agency), /regulations/docket/<id>, /regulations/commenter/<name>.
Source: Regulations.gov API (https://open.gsa.gov/api/regulationsgov/). Only organizations are named; private people's comments are only counted."""
from __future__ import annotations

import re
import sys
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from app import db
from loader.regs import norm

router = APIRouter()
SOURCE = "Regulations.gov (U.S. General Services Administration)"
AGENCIES = {"EPA": "Environmental Protection Agency", "DOE": "Department of Energy", "EERE": "Energy Efficiency and Renewable Energy (DOE)", "DOI": "Department of the Interior",
            "NRC": "Nuclear Regulatory Commission", "PHMSA": "Pipeline and Hazardous Materials Safety Administration", "USDA": "Department of Agriculture",
            "FWS": "Fish and Wildlife Service", "NOAA": "National Oceanic and Atmospheric Administration", "BLM": "Bureau of Land Management", "FS": "Forest Service",
            "BOEM": "Bureau of Ocean Energy Management", "BSEE": "Bureau of Safety and Environmental Enforcement", "OSM": "Surface Mining Reclamation and Enforcement"}


def docket_url(i: str) -> str:
    return "/regulations/docket/" + quote(i, safe="")


def org_url(key: str) -> str:
    return "/regulations/commenter/" + quote(key, safe="")


def _render(request: Request, template: str, **ctx) -> HTMLResponse:
    from app.main import render
    return render(request, template, rg=sys.modules[__name__], **ctx)


def _ok(conn) -> bool:
    return conn.execute("SELECT to_regclass('regs.agency_state') IS NOT NULL AS t").fetchone()["t"]


def back_to(conn, agency: str = ""):
    """The day the comments are loaded back to while the history is still coming in; None when all of it is there."""
    return conn.execute("SELECT max(cursor)::date AS d FROM regs.agency_state WHERE part = 'old' AND NOT done AND (%s = '' OR agency = %s)", (agency, agency)).fetchone()["d"]


@router.get("/regulations", response_class=HTMLResponse)
def hub_page(request: Request, q: str = Query("", max_length=200), agency: str = Query("", max_length=10)):
    q, agency, found, orgs = q.strip(), agency if agency in AGENCIES else "", None, []
    with db.conn() as conn:
        if not _ok(conn):
            raise HTTPException(404)
        agencies = conn.execute("""SELECT agency, count(*) AS n, coalesce(sum(n_comments), 0) AS c, coalesce(sum(n_org_comments), 0) AS o FROM regs.dockets
                                   GROUP BY 1 ORDER BY 2 DESC""").fetchall()
        if q or agency:
            words = [f"%{re.sub(r'([%_])', r'', w)}%" for w in q.split()][:8]
            found = conn.execute("""SELECT * FROM regs.dockets WHERE (%(a)s = '' OR agency = %(a)s) AND (upper(id) = upper(%(q)s) OR title ILIKE ALL (%(w)s::text[]))
                                    ORDER BY modified DESC NULLS LAST, id LIMIT 200""", {"a": agency, "q": q, "w": words}).fetchall()
            if len(norm(q)) >= 3:
                orgs = conn.execute("""SELECT norm, min(commenter) AS name, count(*) AS n, count(DISTINCT docket_id) AS dockets FROM regs.comments
                                       WHERE norm LIKE %s AND (%s = '' OR agency = %s) GROUP BY 1 ORDER BY 3 DESC, 1 LIMIT 50""", (norm(q) + "%", agency, agency)).fetchall()
        busy = [] if found is not None else conn.execute("""SELECT * FROM regs.dockets WHERE n_comments > 0 ORDER BY n_comments DESC, id LIMIT 25""").fetchall()
        back = back_to(conn, agency)
    return _render(request, "regulations.html", q=q, agency=agency, agencies=agencies, found=found, orgs=orgs, busy=busy, back=back)


@router.get("/regulations/docket/{docket}", response_class=HTMLResponse)
def docket_page(request: Request, docket: str):
    with db.conn() as conn:
        x = conn.execute("SELECT * FROM regs.dockets WHERE id = %s", (docket,)).fetchone() if _ok(conn) else None
        if not x:
            raise HTTPException(404)
        rows = conn.execute("""SELECT id, posted, commenter, norm FROM regs.comments WHERE docket_id = %s AND commenter IS NOT NULL AND withdrawn IS NOT TRUE
                               ORDER BY posted DESC NULLS LAST, commenter, id LIMIT 1000""", (docket,)).fetchall()
        n = conn.execute("SELECT count(*) AS n, count(commenter) AS o, min(posted) AS a, max(posted) AS b FROM regs.comments WHERE docket_id = %s", (docket,)).fetchone()
        back = back_to(conn, x["agency"])
    return _render(request, "regulations_docket.html", x=x, rows=rows, n=n, back=back)


@router.get("/regulations/commenter/{key}", response_class=HTMLResponse)
def commenter_page(request: Request, key: str):
    with db.conn() as conn:
        rows = conn.execute("""SELECT c.id, c.posted, c.commenter, c.docket_id, c.agency, d.title FROM regs.comments c JOIN regs.dockets d ON d.id = c.docket_id
                               WHERE c.norm = %s AND c.withdrawn IS NOT TRUE ORDER BY c.posted DESC NULLS LAST, c.id LIMIT 1000""", (key,)).fetchall() if _ok(conn) else []
        if not rows:
            raise HTTPException(404)
        back = back_to(conn)
    return _render(request, "regulations_commenter.html", key=key, name=rows[0]["commenter"], rows=rows, back=back)
