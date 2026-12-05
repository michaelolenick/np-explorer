"""US public school districts (owner, 2026-12-05): /districts, /districts/{state}, /district/{leaid}.

Data in schema k12 (loader/k12.py): the federal Common Core of Data directory (every LEA), SAIPE poverty estimates and
Census F-33 finances, via the Urban Institute Education Data Portal. Los Altos was missing because "Schools" were only
colleges (IPEDS); a school district files no 990 or Form ADV, so no earlier source could hold it.
"""
from __future__ import annotations

import re

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

from app import db
from app.colleges import STATES

router = APIRouter()
PER_PAGE = 100
LEAID = re.compile(r"\d{7}")
SOURCE = "https://educationdata.urban.org/documentation/school-districts.html"
GENERIC = {"school", "schools", "district", "districts", "public", "the", "of", "unified", "independent", "isd", "usd", "sd", "k12", "k-12"}
AGENCY = {1: "Regular local school district", 2: "Local district within a supervisory union", 3: "Supervisory union",
          4: "Regional education service agency", 5: "State-operated agency", 6: "Federal agency", 7: "Charter agency",
          8: "Other education agency", 9: "Specialized public school district"}


def _ok(conn) -> bool:
    return conn.execute("SELECT to_regclass('k12.directory') AS t").fetchone()["t"] is not None


def clean(v):
    """The CCD codes missing/not-applicable as negative numbers (-1, -2, -3): never show them as money or counts."""
    return None if v is None or (isinstance(v, (int, float)) and v < 0) else v


def search(q: str, limit: int = 5) -> list[dict]:
    """Districts by name, best first (used by the site search)."""
    n = re.sub(r"[^a-z0-9 ]+", " ", q.lower())
    # "los altos school district" must find "Los Altos Elementary": drop the generic words, keep the place name
    n = " ".join(w for w in n.split() if w not in GENERIC)
    if len(n) < 3:
        return []
    with db.conn() as conn:
        if not _ok(conn):
            return []
        return conn.execute("""SELECT leaid, lea_name AS name, city_location AS city, state_location AS state, enrollment,
              county_name AS county, similarity(lower(lea_name), %(n)s) AS score
              FROM k12.directory
              WHERE lower(lea_name) LIKE %(like)s OR lower(lea_name) %% %(n)s
              ORDER BY (lower(lea_name) = %(n)s) DESC, score DESC, enrollment DESC NULLS LAST LIMIT %(lim)s""",
                            {"n": n, "like": "%" + n + "%", "lim": limit}).fetchall()


ORG_WORDS = ("school|schools|educat|foundation|pta|ptsa|pto|parent|booster|student|teacher|academ|learning|"
             "scholar|alumni|athletic|band|choir|music|library|literacy|fund")
TYPE_WORDS = {"elementary", "high", "union", "joint", "city", "county", "community", "consolidated", "area", "special",
              "central", "regional", "district", "unified", "independent", "public", "schools", "school", "r", "ii", "iii"}


def core(name: str) -> str:
    """The place part of a district name: 'Los Altos Elementary' -> 'los altos'."""
    ws = [w for w in re.sub(r"[^a-z0-9 ]+", " ", name.lower()).split() if w not in TYPE_WORDS and not w.isdigit()]
    return " ".join(ws)


def nonprofits(d: dict, limit: int = 30) -> list[dict]:
    """Nonprofits that look tied to the district: same state, the district's place name in the organization's name and a
    school-support word (foundation, PTA, boosters...). Same-city ones first. A name match, not a confirmed link."""
    c = core(d["lea_name"])
    if len(c) < 5:
        return []
    with db.conn() as conn:
        return conn.execute("""SELECT ein, name, city, ntee, latest_total_revenue AS revenue, latest_filing_year AS year,
              lower(city) = lower(%(city)s) AS same_city FROM organizations
              WHERE state = %(st)s AND name_norm LIKE %(like)s AND name_norm ~ %(words)s
              ORDER BY (lower(city) = lower(%(city)s)) DESC, latest_total_revenue DESC NULLS LAST LIMIT %(lim)s""",
                            {"st": d["state_location"], "city": d["city_location"] or "", "like": "%" + c + "%",
                             "words": r"\y(" + ORG_WORDS + ")", "lim": limit}).fetchall()


def hub() -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        totals = conn.execute("""SELECT count(*) AS n, count(*) FILTER (WHERE agency_type = 1) AS regular,
              coalesce(sum(enrollment) FILTER (WHERE enrollment > 0), 0) AS students, count(DISTINCT state_location) AS states
              FROM k12.directory""").fetchone()
        by_state = conn.execute("""SELECT state_location AS st, count(*) AS n, coalesce(sum(enrollment) FILTER (WHERE enrollment > 0), 0) AS students
              FROM k12.directory WHERE state_location IS NOT NULL GROUP BY 1 ORDER BY 1""").fetchall()
        biggest = conn.execute("""SELECT leaid, lea_name AS name, city_location AS city, state_location AS state, enrollment
              FROM k12.directory WHERE enrollment > 0 ORDER BY enrollment DESC LIMIT 25""").fetchall()
    return {"totals": totals, "by_state": by_state, "biggest": biggest}


def state_list(st: str, page: int) -> dict | None:
    st = st.upper()
    with db.conn() as conn:
        if not _ok(conn):
            return None
        total = conn.execute("SELECT count(*) AS n FROM k12.directory WHERE state_location = %s", (st,)).fetchone()["n"]
        if not total:
            return None
        rows = conn.execute("""SELECT leaid, lea_name AS name, city_location AS city, county_name AS county, enrollment,
              number_of_schools AS schools, agency_type FROM k12.directory WHERE state_location = %s
              ORDER BY enrollment DESC NULLS LAST, lea_name LIMIT %s OFFSET %s""",
                            (st, PER_PAGE, (max(page, 1) - 1) * PER_PAGE)).fetchall()
    return {"st": st, "state": STATES.get(st, st), "total": total, "rows": rows, "page": max(page, 1),
            "pages": max(1, -(-total // PER_PAGE))}


def detail(leaid: str) -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        d = conn.execute("SELECT * FROM k12.directory WHERE leaid = %s", (leaid,)).fetchone()
        if not d:
            return None
        pov = conn.execute("SELECT * FROM k12.saipe WHERE leaid = %s ORDER BY year DESC LIMIT 1", (leaid,)).fetchone() \
            if conn.execute("SELECT to_regclass('k12.saipe') AS t").fetchone()["t"] else None
        fin = conn.execute("SELECT * FROM k12.finance WHERE leaid = %s ORDER BY year DESC LIMIT 1", (leaid,)).fetchone() \
            if conn.execute("SELECT to_regclass('k12.finance') AS t").fetchone()["t"] else None
        nearby = conn.execute("""SELECT leaid, lea_name AS name, enrollment FROM k12.directory
              WHERE county_code = %s AND leaid <> %s ORDER BY enrollment DESC NULLS LAST LIMIT 12""",
                              (d["county_code"], leaid)).fetchall() if d.get("county_code") else []
    orgs = nonprofits(d)
    people = []
    if orgs:
        try:
            from app import queries
            by = queries.org_people([o["ein"] for o in orgs[:15]], per_org=3)
            names = {o["ein"]: o["name"] for o in orgs}
            people = [{**p, "org_name": names.get(p["ein"], "")} for ps in by.values() for p in ps]
            people.sort(key=lambda p: (p.get("total") or 0), reverse=True)
        except Exception:  # noqa: BLE001 - an extra; never fail the page
            people = []
    return {"d": d, "pov": pov, "fin": fin, "nearby": nearby, "orgs": orgs, "people": people[:30], "agency": AGENCY.get(int(d["agency_type"]) if d.get("agency_type") not in (None, "") else 0, ""),
            "state_name": STATES.get(d["state_location"], d["state_location"])}


def _render(request: Request, template: str, **ctx) -> HTMLResponse:
    from app.main import render
    return render(request, template, kd=__import__(__name__, fromlist=["x"]), **ctx)


@router.get("/districts", response_class=HTMLResponse)
def districts_home(request: Request, q: str = ""):
    h = hub()
    if h is None:
        raise HTTPException(404)
    found = search(q.strip(), 40) if q.strip() else []
    return _render(request, "districts.html", q=q.strip(), found=found, states=STATES, **h)


@router.get("/districts/{st}", response_class=HTMLResponse)
def districts_state(request: Request, st: str, page: int = 1):
    if not re.fullmatch(r"[A-Za-z]{2}", st):
        raise HTTPException(404)
    r = state_list(st, page)
    if r is None:
        raise HTTPException(404)
    return _render(request, "districts_state.html", **r)


@router.get("/district/{leaid}", response_class=HTMLResponse)
def district_page(request: Request, leaid: str):
    if not LEAID.fullmatch(leaid):
        raise HTTPException(404)
    r = detail(leaid)
    if r is None:
        raise HTTPException(404)
    return _render(request, "district.html", **r)
