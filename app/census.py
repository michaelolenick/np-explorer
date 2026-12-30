"""Census cross-reference pages (owner, 2026-11-12): /census and the "The area" section on entity pages.

The census tables are IPUMS NHGIS extracts (loader/nhgis.py, schema nhgis); loader/census.py ties them to every
FURP record that has an address (census_links) and keeps the headline measures per state, county, place and tract
in census_area. This module reads those tables only, so pages work (with less on them) while the nightly load is
still filling the census tables: a measure whose table has not loaded shows "not loaded yet".

Pages: /census (the states, a US map), /census/<st> (counties, a choropleth), /census/<st>/<county> (tracts and
places), /census/<st>/place/<place>, /census/tract/<geoid>, /census/tables (the NHGIS catalog), /census/area
(find an area by ZIP or city), and a map export (CSV or GeoJSON) under each page's /map. Every page lists the
FURP records in the area: nonprofits, their highest-paid people, contractors, schools, lobbying clients, Form D
issuers, federal recipients, committees... each linking to its FURP page.
Data: IPUMS NHGIS (the citation is CITATION, also on /data). Maps: app/census_map.py.
"""

from __future__ import annotations

import logging
import os
import re
import sys
from urllib.parse import quote, urlencode

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from app import db
from app.fmt import money
from app.cache import ttl_lru
from loader.census import MEASURES, geoid_of, gisjoin, place_short

log = logging.getLogger("np.census")
router = APIRouter()
PUBLIC = os.environ.get("CENSUS_PUBLIC", "1") == "1"
CITATION = ("Jonathan Schroeder, David Van Riper, Steven Manson, Grace Cooper, Zachary Krause, Tracy Kugler, Tsu Zhu, "
            "and Steven Ruggles. IPUMS National Historical Geographic Information System: Version 21.0 [dataset]. "
            "Minneapolis, MN: IPUMS. 2026. http://doi.org/10.18128/D050.V21.0")
CITATION_URL = "http://doi.org/10.18128/D050.V21.0"
SOURCE = ("Census figures are from IPUMS NHGIS: the American Community Survey 2020-2024 five-year estimates (ACS table "
          "codes shown with each figure) and the 2020 decennial census (Demographic and Housing Characteristics), by "
          "state, county, place and census tract. FURP records are placed by ZIP code (the Census Bureau's 2020 "
          "ZCTA-to-county and ZCTA-to-tract relationship files: the county or tract holding most of the ZIP's land) "
          "and by city name (Census place names, normalized), so a record's tract is its ZIP's main tract, not its "
          "street's.")
ACS_YEAR = "2024"
ACS_LABEL = "ACS 2020-2024"
DEFAULT_MEASURE = "population"
MAP_MEASURES = ["population", "median_hh_income", "poverty_rate", "median_age", "bachelors_share", "median_home_value",
                "renter_share", "hispanic_share", "black_share", "white_share", "unemployment_rate", "over_65_share"]
LEVEL_LABEL = {"state": "state", "county": "county", "place": "place (city or town)", "tract": "census tract"}
TRACT_NOTE = "the tract holding most of the record's ZIP code (FURP does not geocode street addresses)"

# Record kinds in census_links (loader/census.py SOURCES): label, the page for a key, the value's label and format.
KINDS = {
    "org": ("Nonprofits", lambda k: f"/org/{k}", "Revenue (latest return)", "money"),
    "contractor": ("Nonprofit contractors", lambda k: f"/contractor/{k}", "Paid by nonprofits", "money"),
    "college": ("Colleges and schools", lambda k: f"/institution/{k}", "Enrollment", "num"),
    "formd": ("Form D issuers", lambda k: f"/corporate/form-d/cik/{k}", "Amount sold", "money"),
    "lda_client": ("Lobbying clients", lambda k: f"/lobbying/client/{k}", "Lobbying spent", "money"),
    "fec_committee": ("Political committees", lambda k: f"/politics/committee/{k}", "", "num"),
    "f5500": ("Form 5500 plan sponsors", lambda k: f"/form5500/sponsor/{k}", "Plans", "num"),
    "op_recipient": ("Open Payments recipients", lambda k: f"/openpayments/recipient/{k}", "Industry payments", "money"),
    "recallfirm": ("Food recall firms", lambda k: f"/recalls/firm/{k}", "Recalls", "num"),
    "ip_firm": ("Patent and trademark owners", lambda k: f"/business/USPTO/{k}", "Patents and marks", "num"),
    "ipo": ("IPO registrants", lambda k: f"/ipos/{k}", "Filings", "num"),
    "fed": ("Federal award recipients", lambda k: "/federal-spending?" + urlencode({"q": k.split("|")[0]}),
            "Federal awards", "money"),
    "biz": ("State business registrations", lambda k: "/business/" + k.split(":", 1)[0] + "/" + quote(k.split(":", 1)[1], safe=""),
            "", "num"),
}
KIND_ORDER = list(KINDS)
MEASURE_INFO = {m[0]: {"key": m[0], "table": m[1], "label": m[3], "fmt": m[4], "note": m[5]} for m in MEASURES}
FACT_GROUPS = [
    ("People", ["population", "pop2020", "median_age", "under_18_share", "over_65_share", "households", "foreign_born_share"]),
    ("Money", ["median_hh_income", "median_family_income", "per_capita_income", "poverty_rate", "unemployment_rate",
               "labor_force", "mean_commute"]),
    ("Education", ["bachelors_share"]),
    ("Housing", ["housing_units", "owner_share", "renter_share", "median_home_value", "median_rent"]),
    ("Race and ethnicity", ["white_share", "black_share", "hispanic_share", "asian_share", "native_share"]),
]
MEASURE_INFO["pop2020"] = {"key": "pop2020", "table": "P1", "label": "Population, 2020 census", "fmt": "num",
                           "note": "2020 decennial census count (DHC table P1)", "dhc": True}
_ST = re.compile(r"^[A-Za-z]{2}$")
_SLUG = re.compile(r"^[a-z0-9-]{1,90}$")
_GEOID = re.compile(r"^\d{11}$")
_ZIP = re.compile(r"^\s*(\d{5})(?:-\d{4})?\s*$")
TOP = 10
RANK_HARD_MAX = 100

# --- the nation (owner, 2026-11-13: "list counties with the highest share of foreign-born residents" must rank every
#     county in the country; census_area has no nation row, so one is built from the states: counts summed, rates
#     population-weighted, medians left blank) --------------------------------------------------------------------
NATION_WORDS = {"united states", "the united states", "united states of america", "the united states of america", "us",
                "u.s.", "usa", "u.s.a.", "u.s", "america", "the country", "the nation", "the whole country", "nationwide",
                "national", "nationally", "all states", "every state", "the us", "the usa", "entire country", "entire us",
                "country", "nation", "across the country", "across the us", "across the united states"}
NATION_MIN_POP = {"county": 10_000, "place": 10_000, "tract": 1_000}   # nationwide rankings skip the tiniest areas
_COUNT_KEYS = ("population", "pop2020", "households", "housing_units", "labor_force")


def is_nation(place: str | None) -> bool:
    p = re.sub(r"[\s,]+", " ", (place or "").strip().lower()).strip(" .")
    return p in NATION_WORDS or p.replace(".", "") in ("us", "usa", "the us", "the usa")


@ttl_lru(ttl=600, maxsize=4)
def nation_area() -> dict | None:
    """The United States as an area: counts summed over the states, rates weighted by population, medians blank."""
    rows = states()
    if not rows:
        return None
    a = {"level": "nation", "name": "United States", "short_name": "United States", "gisjoin": "US", "stusab": "US",
         "state_fips": None, "county_fips": None, "place_fips": None, "tract": None, "geoid": "", "slug": "us",
         "lat": None, "lon": None, "aland": None, "updated": None, "n_states": len(rows)}
    for k, info in MEASURE_INFO.items():
        if k in _COUNT_KEYS:
            vals = [float(r[k]) for r in rows if r.get(k) is not None]
            a[k] = sum(vals) if vals else None
        elif info["fmt"] in ("pct", "years"):
            w = [(float(r[k]), float(r.get("population") or 0)) for r in rows if r.get(k) is not None]
            tot = sum(p for _, p in w)
            a[k] = (sum(v * p for v, p in w) / tot) if tot else None
        else:
            a[k] = None            # a median (income, home value, rent) has no national figure in these tables
    return a


def _render(request: Request, template: str, **ctx) -> HTMLResponse:
    from app.main import render
    return render(request, template, census=sys.modules[__name__], **ctx)


# --- what is loaded -----------------------------------------------------------------------------------------------------

@ttl_lru(ttl=300)
def ready() -> bool:
    try:
        with db.conn() as conn:
            return bool(conn.execute("SELECT to_regclass('census_area') IS NOT NULL AND EXISTS (SELECT 1 FROM census_area) AS ok"
                                     ).fetchone()["ok"])
    except Exception:  # noqa: BLE001
        return False


@ttl_lru(ttl=300)
def loaded_measures() -> set[str]:
    """The measures whose census table has loaded (any value at the state level)."""
    if not ready():
        return set()
    cols = ["pop2020"] + [m[0] for m in MEASURES]
    try:
        with db.conn() as conn:
            r = conn.execute("SELECT " + ", ".join(f"count({c}) AS {c}" for c in cols)
                             + " FROM census_area WHERE level = 'state'").fetchone()
    except Exception:  # noqa: BLE001
        return set()
    return {c for c in cols if (r[c] or 0) > 0}


@ttl_lru(ttl=600)
def tables_loaded() -> list[dict]:
    """The NHGIS catalog: every census table loaded so far, with its description and universe."""
    try:
        with db.conn() as conn:
            if not conn.execute("SELECT to_regclass('nhgis.tables') AS t").fetchone()["t"]:
                return []
            return [dict(r) for r in conn.execute(
                "SELECT dataset, source_code, nhgis_code, description, universe, n_variables FROM nhgis.tables "
                "ORDER BY dataset, source_code").fetchall()]
    except Exception:  # noqa: BLE001
        return []


# --- areas --------------------------------------------------------------------------------------------------------------

def url_for(a: dict | None) -> str | None:
    if not a:
        return None
    st = (a.get("stusab") or "").lower()
    if a["level"] == "nation":
        return "/census"
    if a["level"] == "state":
        return f"/census/{st}"
    if a["level"] == "county":
        return f"/census/{st}/{a['slug']}"
    if a["level"] == "place":
        return f"/census/{st}/place/{a['slug']}"
    return f"/census/tract/{a['geoid']}"


def display_name(a: dict | None) -> str:
    if not a:
        return ""
    if a["level"] == "place":
        return f"{place_short(a['short_name'])}, {a['stusab']}"
    if a["level"] == "county":
        return f"{a['short_name']}, {a['stusab']}"
    return a["name"] or a["gisjoin"]


def census_gov_url(a: dict, table: str) -> str:
    """The same table for the same area at data.census.gov, so every figure links to its census table."""
    prefix = {"nation": "0100000US", "state": "0400000US", "county": "0500000US", "place": "1600000US", "tract": "1400000US"}[a["level"]]
    if table == "P1":
        return f"https://data.census.gov/table/DECENNIALDHC2020.P1?g={prefix}{a['geoid']}"
    return f"https://data.census.gov/table/ACSDT5Y{ACS_YEAR}.{table}?g={prefix}{a['geoid']}"


@ttl_lru(ttl=600, maxsize=4096)
def area(gj: str) -> dict | None:
    if not gj or not ready():
        return None
    with db.conn() as conn:
        r = conn.execute("SELECT * FROM census_area WHERE gisjoin = %s", (gj,)).fetchone()
    return dict(r) if r else None


@ttl_lru(ttl=600, maxsize=4096)
def find(level: str, st: str | None = None, slug: str | None = None, geoid: str | None = None) -> dict | None:
    if not ready():
        return None
    with db.conn() as conn:
        if level == "tract":
            r = conn.execute("SELECT * FROM census_area WHERE level = 'tract' AND geoid = %s", (geoid,)).fetchone()
        else:
            r = conn.execute("SELECT * FROM census_area WHERE level = %s AND stusab = %s AND slug = %s",
                             (level, (st or "").upper(), slug)).fetchone()
    return dict(r) if r else None


def parents(a: dict) -> dict:
    """The state (and county) an area sits in."""
    out = {"state": None, "county": None}
    if a["level"] != "state":
        out["state"] = area(gisjoin("state", a["state_fips"]))
    if a["level"] in ("tract", "place") and a.get("county_fips"):
        out["county"] = area(gisjoin("county", a["state_fips"] + a["county_fips"]))
    return out


@ttl_lru(ttl=600, maxsize=512)
def children(level: str, state_fips: str | None = None, county_fips: str | None = None, limit: int | None = None,
             order: str = "name") -> list[dict]:
    """The states; a state's counties or places; a county's tracts or places."""
    if not ready():
        return []
    sql, params = "SELECT * FROM census_area WHERE level = %s", [level]
    if state_fips:
        sql += " AND state_fips = %s"
        params.append(state_fips)
    if county_fips:
        sql += " AND county_fips = %s"
        params.append(county_fips)
    sql += " ORDER BY " + ("population DESC NULLS LAST, name" if order == "population" else "name")
    if limit:
        sql += " LIMIT %s"
        params.append(limit)
    with db.conn(timeout="20s") as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


@ttl_lru(ttl=600, maxsize=64)
def states() -> list[dict]:
    return children("state")


# --- the FURP records in an area ----------------------------------------------------------------------------------------

LEVEL_COL = {"state": "state_gj", "county": "county_gj", "place": "place_gj", "tract": "tract_gj"}


@ttl_lru(ttl=600, maxsize=4096)
def furp_summary(gj: str) -> list[dict]:
    """Per record kind: how many, their total, the biggest (census_area_furp)."""
    try:
        with db.conn() as conn:
            if not conn.execute("SELECT to_regclass('census_area_furp') AS t").fetchone()["t"]:
                return []
            rows = conn.execute("SELECT * FROM census_area_furp WHERE gisjoin = %s", (gj,)).fetchall()
    except Exception:  # noqa: BLE001
        return []
    by = {r["kind"]: dict(r) for r in rows}
    out = []
    for kind in KIND_ORDER:
        r = by.get(kind)
        if not r or kind not in KINDS:
            continue
        label, url, vlabel, vfmt = KINDS[kind]
        out.append({**r, "label": label, "value_label": vlabel, "fmt": vfmt, "top_url": url(r["top_key"]) if r.get("top_key") else None})
    return out


@ttl_lru(ttl=600, maxsize=4096)
def furp_top(gj: str, level: str, kind: str, limit: int = TOP) -> list[dict]:
    """The biggest records of one kind in the area, each with its page."""
    if kind not in KINDS or level not in LEVEL_COL:
        return []
    label, url, vlabel, vfmt = KINDS[kind]
    try:
        with db.conn() as conn:
            rows = conn.execute(f"""SELECT key, name, city, state, value, how FROM census_links
                                    WHERE {LEVEL_COL[level]} = %s AND kind = %s
                                    ORDER BY value DESC NULLS LAST, name LIMIT %s""", (gj, kind, limit)).fetchall()
    except Exception:  # noqa: BLE001
        return []
    return [{**dict(r), "url": url(r["key"])} for r in rows]


@ttl_lru(ttl=600, maxsize=4096)
def top_people(gj: str, level: str, limit: int = TOP) -> list[dict]:
    """The highest-paid people on 990s in the area (latest year each; census_area_people)."""
    col = {"state": ("state_gj", "rank_state"), "county": ("county_gj", "rank_county"), "place": ("place_gj", "rank_place")}.get(level)
    if not col:
        return []
    try:
        with db.conn() as conn:
            if not conn.execute("SELECT to_regclass('census_area_people') AS t").fetchone()["t"]:
                return []
            rows = conn.execute(f"SELECT * FROM census_area_people WHERE {col[0]} = %s AND {col[1]} <= %s ORDER BY {col[1]}",
                                (gj, limit)).fetchall()
    except Exception:  # noqa: BLE001
        return []
    return [dict(r) for r in rows]


@ttl_lru(ttl=600, maxsize=1024)
def points(gj: str, level: str, kind: str = "org", limit: int = 1500) -> list[dict]:
    """The area's records of one kind grouped by ZIP code, at the ZIP's center, for the map."""
    if kind not in KINDS or level not in LEVEL_COL:
        return []
    try:
        with db.conn(timeout="10s") as conn:
            rows = conn.execute(f"""SELECT l.zip5, count(*) AS n, sum(l.value) AS total, z.lat, z.lon
                                    FROM census_links l JOIN geo_zips z ON z.zip5 = l.zip5
                                    WHERE l.{LEVEL_COL[level]} = %s AND l.kind = %s
                                    GROUP BY l.zip5, z.lat, z.lon ORDER BY n DESC LIMIT %s""", (gj, kind, limit)).fetchall()
    except Exception:  # noqa: BLE001
        return []
    label = KINDS[kind][0].lower()
    return [{"lon": r["lon"], "lat": r["lat"], "n": r["n"], "url": f"/nearby?q={r['zip5']}" if kind == "org" else None,
             "label": f"ZIP {r['zip5']}: {r['n']:,} {label}" + (f", {_money(r['total'])}" if r["total"] else "")} for r in rows]


def _money(v) -> str:
    return money(v)


# --- facts and comparisons ------------------------------------------------------------------------------------------------

def facts(a: dict, loaded: set[str] | None = None) -> list[dict]:
    """The area's headline figures in groups, each with the census table it came from and a link to that table."""
    loaded = loaded if loaded is not None else loaded_measures()
    out = []
    for group, keys in FACT_GROUPS:
        rows = []
        for k in keys:
            info = MEASURE_INFO[k]
            rows.append({**info, "value": a.get(k), "loaded": k in loaded, "url": census_gov_url(a, info["table"])})
        out.append({"group": group, "rows": rows})
    return out


def fmt(v, kind: str) -> str:
    if v is None:
        return "-"
    v = float(v)
    if kind == "money":
        return money(v)
    if kind == "pct":
        return f"{v:.1f}%"
    if kind == "years":
        return f"{v:.1f}"
    if kind == "multiple":
        return f"{v:,.1f}x"
    return f"{v:,.0f}"


def compare(a: dict, numbers: dict) -> list[dict]:
    """FURP-style cross-references between an entity's numbers and its area: pay as a multiple of the local median
    household income, revenue per resident, the budget as a share of the area's household income, employees per
    1,000 residents. numbers: revenue, pay, pay_name, employees, awards, spent (any may be missing)."""
    out = []
    pop, inc, hh, pov = a.get("population"), a.get("median_hh_income"), a.get("households"), a.get("poverty_rate")
    where = display_name(a)
    pay = numbers.get("pay")
    if pay and inc:
        out.append({"text": f"{numbers.get('pay_name') or 'The top-paid person'} was paid {fmt(pay, 'money')}, "
                            f"{float(pay) / float(inc):,.1f} times the median household income in {where} "
                            f"({fmt(inc, 'money')})" + (f", where {fmt(pov, 'pct')} of residents live in poverty" if pov is not None else "")
                            + ".", "value": float(pay) / float(inc), "kind": "pay_vs_income"})
    rev = numbers.get("revenue")
    if rev and pop:
        out.append({"text": f"Revenue of {fmt(rev, 'money')} is {fmt(float(rev) / float(pop), 'money')} per resident of "
                            f"{where} (population {fmt(pop, 'num')}).", "value": float(rev) / float(pop), "kind": "revenue_per_resident"})
    if rev and inc and hh:
        total_income = float(inc) * float(hh)
        if total_income > 0:
            out.append({"text": f"That revenue equals {100 * float(rev) / total_income:.2f}% of all household income in "
                                f"{where} ({fmt(hh, 'num')} households at the median {fmt(inc, 'money')}, about "
                                f"{fmt(total_income, 'money')}).", "value": 100 * float(rev) / total_income, "kind": "revenue_vs_income"})
    emp = numbers.get("employees")
    if emp and pop:
        out.append({"text": f"{fmt(emp, 'num')} employees is {1000 * float(emp) / float(pop):,.1f} per 1,000 residents of {where}.",
                    "value": 1000 * float(emp) / float(pop), "kind": "employees_per_1000"})
    awards = numbers.get("awards")
    if awards and pop:
        out.append({"text": f"Federal awards of {fmt(awards, 'money')} come to {fmt(float(awards) / float(pop), 'money')} "
                            f"per resident of {where}.", "value": float(awards) / float(pop), "kind": "awards_per_resident"})
    spent = numbers.get("spent")
    if spent and inc:
        out.append({"text": f"Lobbying spending of {fmt(spent, 'money')} is {float(spent) / float(inc):,.0f} times the "
                            f"median household income in {where}.", "value": float(spent) / float(inc), "kind": "spent_vs_income"})
    return out


# --- an entity's area (the "The area" section) ----------------------------------------------------------------------------

@ttl_lru(ttl=600, maxsize=8192)
def link_for(kind: str, key: str) -> dict | None:
    try:
        with db.conn() as conn:
            if not conn.execute("SELECT to_regclass('census_links') AS t").fetchone()["t"]:
                return None
            r = conn.execute("SELECT * FROM census_links WHERE kind = %s AND key = %s", (kind, str(key))).fetchone()
    except Exception:  # noqa: BLE001
        return None
    return dict(r) if r else None


def link_for_address(zip5: str | None, city: str | None, state: str | None) -> dict | None:
    """The same link computed on the fly from an address (records not in census_links: registry entities,
    people's own addresses...)."""
    from app.geo import place_norm
    st = (state or "").strip().upper()[:2]
    z = (re.match(r"\s*(\d{5})", str(zip5 or "")) or [None, None])[1]
    if not ready() or not (st or z):
        return None
    out = {"kind": "address", "key": None, "state": st or None, "zip5": z, "city": city, "state_gj": None, "county_gj": None,
           "place_gj": None, "tract_gj": None, "how": None}
    try:
        with db.conn() as conn:
            if st:
                r = conn.execute("SELECT gisjoin FROM census_area WHERE level = 'state' AND stusab = %s", (st,)).fetchone()
                out["state_gj"] = r["gisjoin"] if r else None
            if z:
                r = conn.execute("SELECT gisjoin FROM census_zip_county WHERE zip5 = %s AND dominant", (z,)).fetchone()
                out["county_gj"] = r["gisjoin"] if r else None
                r = conn.execute("SELECT gisjoin FROM census_zip_tract WHERE zip5 = %s AND dominant", (z,)).fetchone()
                out["tract_gj"] = r["gisjoin"] if r else None
            if city and st:
                r = conn.execute("""SELECT a.gisjoin, a.county_fips, a.state_fips FROM geo_places gp
                                    JOIN census_area a ON a.level = 'place' AND a.gisjoin = 'G' || left(gp.geoid, 2) || '0' || substr(gp.geoid, 3)
                                    WHERE gp.state = %s AND gp.place_norm = %s""", (st, place_norm(city))).fetchone()
                if r:
                    out["place_gj"] = r["gisjoin"]
                    if not out["county_gj"] and r["county_fips"]:
                        out["county_gj"] = gisjoin("county", r["state_fips"] + r["county_fips"])
    except Exception:  # noqa: BLE001
        log.exception("census: address lookup")
        return None
    out["how"] = ("zip+city" if out["county_gj"] and out["place_gj"] and z else "zip" if z and out["county_gj"]
                  else "city" if out["place_gj"] else "state" if out["state_gj"] else None)
    return out if out["how"] else None


def _fred_for_link(link: dict | None) -> dict | None:
    """The compact "Economy now (FRED)" block for an entity's county (app/fred.py; owner, 2026-11-13)."""
    from app import fred
    return fred.for_link(link)


def _fred_for_area(a: dict | None) -> dict | None:
    from app import fred
    return fred.for_area(a)


def section(kind: str, key=None, zip5: str | None = None, city: str | None = None, state: str | None = None,
            numbers: dict | None = None, map: bool = True) -> dict | None:
    """Everything the "The area" section of an entity page needs: the areas it sits in (finest first), the facts
    at each level, the cross-reference comparisons and a locator map. None when nothing can be placed."""
    if not PUBLIC or not ready():
        return None
    try:
        link = link_for(kind, str(key)) if key is not None else None
        if not link:
            link = link_for_address(zip5, city, state)
        if not link:
            return None
        levels = [(lv, area(link.get(LEVEL_COL[lv]))) for lv in ("tract", "place", "county", "state")]
        levels = [(lv, a) for lv, a in levels if a]
        if not levels:
            return None
        finest = levels[0]
        loaded = loaded_measures()
        cols = [{"level": lv, "label": LEVEL_LABEL[lv], "area": a, "url": url_for(a), "name": display_name(a)} for lv, a in levels]
        rows = []
        for group, keys in FACT_GROUPS:
            for k in keys:
                if k not in loaded:
                    continue
                info = MEASURE_INFO[k]
                rows.append({**info, "vals": [{"v": a.get(k), "url": census_gov_url(a, info["table"])} for _, a in levels]})
        comp_area = next((a for lv, a in levels if lv in ("place", "county")), finest[1])
        comps = compare(comp_area, numbers or {}) if numbers else []
        locator = None
        if map:
            from app import census_map
            county = next((a for lv, a in levels if lv == "county"), None)
            cshape = census_map.shape(county["gisjoin"]) if county else None
            pshape = census_map.shape(link["place_gj"]) if link.get("place_gj") else None
            tshape = census_map.shape(link["tract_gj"]) if link.get("tract_gj") else None
            pt = None
            if link.get("zip5"):
                with db.conn() as conn:
                    z = conn.execute("SELECT lon, lat FROM geo_zips WHERE zip5 = %s", (link["zip5"],)).fetchone()
                pt = (z["lon"], z["lat"]) if z else None
            locator = census_map.locator(cshape, pshape, tshape, pt) if cshape else None
        how = {"zip+city": "placed by its ZIP code (county and tract) and city name (place)",
               "zip": "placed by its ZIP code", "city": "placed by its city name",
               "state": "placed by its state only"}.get(link.get("how"), "")
        return {"finest": finest[1], "finest_level": finest[0], "finest_url": url_for(finest[1]),
                "finest_name": display_name(finest[1]), "cols": cols, "rows": rows, "compare": comps, "map": locator,
                "how": how, "tract_note": TRACT_NOTE if finest[0] == "tract" else None, "link": link,
                "fred": _fred_for_link(link),
                "missing": [MEASURE_INFO[k]["label"] for k in ("median_hh_income", "poverty_rate", "bachelors_share",
                                                                "median_home_value") if k not in loaded]}
    except Exception:  # noqa: BLE001 - an extra section; never fail the page
        log.exception("census: section %s %s", kind, key)
        return None


def org_numbers(ein: str) -> dict:
    """The figures an organization page compares with its area: latest revenue and employees, the top-paid person."""
    out = {}
    try:
        with db.conn() as conn:
            o = conn.execute("SELECT latest_total_revenue, latest_num_employees FROM organizations WHERE ein = %s", (ein,)).fetchone()
            if o:
                out = {"revenue": o["latest_total_revenue"], "employees": o["latest_num_employees"]}
            p = conn.execute("""SELECT name_raw, coalesce(comp_org, 0) + coalesce(comp_related, 0) + coalesce(other_comp, 0) AS total
                                FROM people WHERE ein = %s AND NOT is_duplicate
                                  AND tax_year = (SELECT max(tax_year) FROM people WHERE ein = %s AND NOT is_duplicate)
                                ORDER BY 2 DESC LIMIT 1""", (ein, ein)).fetchone()
            if p and p["total"]:
                out.update({"pay": p["total"], "pay_name": p["name_raw"]})
    except Exception:  # noqa: BLE001
        pass
    return out


def person_section(cluster_id: int) -> dict | None:
    """A person's area: through the organization of their latest filing, with their pay against its median income."""
    if not PUBLIC or not ready():
        return None
    try:
        with db.conn() as conn:
            r = conn.execute("""SELECT p.ein, p.name_raw, p.tax_year,
                                       coalesce(p.comp_org, 0) + coalesce(p.comp_related, 0) + coalesce(p.other_comp, 0) AS total
                                FROM people p JOIN person_cluster_members m ON m.person_id = p.id
                                WHERE m.cluster_id = %s AND NOT p.is_duplicate ORDER BY p.tax_year DESC, total DESC LIMIT 1""",
                             (cluster_id,)).fetchone()
    except Exception:  # noqa: BLE001
        return None
    if not r:
        return None
    s = section("org", r["ein"], numbers={"pay": r["total"], "pay_name": r["name_raw"]} if r["total"] else None)
    if s:
        s["via_org"] = r["ein"]
    return s


# --- lookups for search and the API -----------------------------------------------------------------------------------

STATE_NAMES = {"AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California", "CO": "Colorado",
               "CT": "Connecticut", "DE": "Delaware", "DC": "District of Columbia", "FL": "Florida", "GA": "Georgia",
               "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas",
               "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan",
               "MN": "Minnesota", "MS": "Mississippi", "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada",
               "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York", "NC": "North Carolina",
               "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island",
               "SC": "South Carolina", "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont",
               "VA": "Virginia", "WA": "Washington", "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming", "PR": "Puerto Rico"}
_STATE_BY_NAME = {v.lower(): k for k, v in STATE_NAMES.items()}


def state_code(s: str | None) -> str | None:
    s = (s or "").strip()
    if _ST.match(s) and s.upper() in STATE_NAMES:
        return s.upper()
    return _STATE_BY_NAME.get(s.lower())


def lookup(q: str, state: str | None = None, limit: int = 10) -> list[dict]:
    """Areas by name: "Austin, TX", "Cook County", "Texas", a ZIP, an 11-digit tract GEOID."""
    q = (q or "").strip()[:120]
    if not q or not ready():
        return []
    if is_nation(q):
        a = nation_area()
        return [a] if a else []
    m = _ZIP.match(q)
    if m:
        with db.conn() as conn:
            rows = conn.execute("""SELECT a.* FROM census_zip_county zc JOIN census_area a ON a.gisjoin = zc.gisjoin
                                   WHERE zc.zip5 = %s ORDER BY zc.share DESC LIMIT %s""", (m.group(1), limit)).fetchall()
        return [dict(r) for r in rows]
    if _GEOID.match(q):
        a = find("tract", geoid=q)
        return [a] if a else []
    st = state_code(state)
    name = q
    m = re.match(r"^(.+?)[,\s]+([A-Za-z]{2}|[A-Za-z ]{4,20})$", q)
    if m and state_code(m.group(2)):
        name, st = m.group(1).strip(" ,"), state_code(m.group(2))
    if not st and state_code(name):
        a = find("state", state_code(name), state_code(name).lower())
        return [a] if a else []
    from app.geo import place_norm
    norm = place_norm(name)
    county = re.sub(r"\s+(county|parish|borough|census area|municipio)$", "", name.strip(), flags=re.I)
    with db.conn(timeout="10s") as conn:
        rows = conn.execute("""
            SELECT a.*, CASE WHEN a.level = 'county' THEN 0 ELSE 1 END AS lv
            FROM census_area a
            WHERE a.level IN ('county', 'place') AND (%(st)s::text IS NULL OR a.stusab = %(st)s)
              AND (a.slug = %(slug)s OR (a.level = 'county' AND lower(a.short_name) IN (%(cty)s, %(cty)s || ' county', %(cty)s || ' parish'))
                   OR (a.level = 'place' AND census_city_norm(a.short_name) = %(norm)s)
                   OR (a.level = 'county' AND census_city_norm(a.short_name) = %(norm)s))
            ORDER BY (a.slug = %(slug)s) DESC, a.population DESC NULLS LAST LIMIT %(lim)s""",
            {"st": st, "slug": re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-"), "cty": county.lower(), "norm": norm,
             "lim": limit}).fetchall()
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    # One exact match by slug in a named state is the answer ("Austin, TX" is Austin city, not Austin County).
    return [{**dict(r), "exact": bool(st) and r["slug"] == slug and r["level"] == "place"} for r in rows]


def area_out(a: dict, with_records: bool = True) -> dict:
    """An area for the JSON API and MCP: facts, each with its table, and the FURP records in it."""
    from app.public_api import SITE_URL
    loaded = loaded_measures()
    p = parents(a)
    out = {"name": display_name(a), "level": a["level"], "gisjoin": a["gisjoin"], "geoid": a["geoid"], "state": a["stusab"],
           "url": SITE_URL + (url_for(a) or ""), "state_url": SITE_URL + url_for(p["state"]) if p["state"] else None,
           "county": display_name(p["county"]) if p["county"] else (a["short_name"] if a["level"] == "county" else None),
           "county_url": SITE_URL + url_for(p["county"]) if p["county"] else None,
           "facts": {k: {"value": float(a[k]) if a.get(k) is not None else None, "label": MEASURE_INFO[k]["label"],
                         "unit": MEASURE_INFO[k]["fmt"], "table": MEASURE_INFO[k]["table"],
                         "table_url": census_gov_url(a, MEASURE_INFO[k]["table"])}
                     for k in MEASURE_INFO if k in loaded},
           "measures_not_loaded_yet": [MEASURE_INFO[k]["label"] for k in MEASURE_INFO if k not in loaded],
           "source": SOURCE, "citation": CITATION}
    from app import fred
    out["economy"] = fred.api_out(fred.for_area(a))      # FRED: the current economy of the county or state (2026-11-13)
    if with_records:
        out["furp_records"] = [{"kind": s["kind"], "label": s["label"], "count": s["n"], "total": float(s["total"]) if s["total"] else None,
                                "biggest": {"name": s["top_name"], "url": SITE_URL + s["top_url"] if s["top_url"] else None,
                                            "value": float(s["top_value"]) if s["top_value"] else None}}
                               for s in furp_summary(a["gisjoin"])]
        out["top_nonprofits"] = [{"name": r["name"], "city": r["city"], "revenue": float(r["value"]) if r["value"] else None,
                                  "url": SITE_URL + r["url"]} for r in furp_top(a["gisjoin"], a["level"], "org")]
        out["highest_paid_people"] = [{"name": r["name"], "title": r["title"], "organization": r["org_name"], "year": r["tax_year"],
                                       "pay": float(r["total"]), "url": SITE_URL + f"/person/{r['cluster_id']}",
                                       "pay_vs_median_household_income": round(float(r["total"]) / float(a["median_hh_income"]), 1)
                                       if a.get("median_hh_income") else None}
                                      for r in top_people(a["gisjoin"], a["level"])]
    return out


def api_area(q: str | None = None, zip5: str | None = None, city: str | None = None, state: str | None = None,
             gisjoin_: str | None = None) -> dict:
    """The JSON API's area lookup: by GISJOIN, ZIP, city and state, or a free-text name."""
    if not PUBLIC or not ready():
        raise HTTPException(503, "the census tables are still loading; try again later")
    a = None
    if gisjoin_:
        a = area(gisjoin_)
    elif zip5 or (city and state):
        link = link_for_address(zip5, city, state)
        if link:
            for lv in ("place", "county", "state") if city else ("county", "state"):
                a = area(link.get(LEVEL_COL[lv]))
                if a:
                    break
    elif q:
        hits = lookup(q, state)
        a = hits[0] if hits else None
    if not a:
        raise HTTPException(404, "no such area; pass a ZIP, a city and state, a county or place name, or a GISJOIN")
    return area_out(a)


def api_search(q: str, limit: int = 10) -> list[dict]:
    """Dataset search for app/public_api.py: areas by name, each with its URL."""
    from app.public_api import SITE_URL
    return [{"name": display_name(a), "level": a["level"], "state": a["stusab"], "gisjoin": a["gisjoin"],
             "population": float(a["population"]) if a.get("population") else None, "url": SITE_URL + url_for(a)}
            for a in lookup(q, limit=limit)]


def entity_area(kind: str, key) -> dict | None:
    """The API's census_area block on a profile: the finest area the record was placed in, with the facts."""
    if not PUBLIC or not ready():
        return None
    link = link_for(kind, str(key))
    if not link:
        return None
    for lv in ("place", "county", "state"):
        a = area(link.get(LEVEL_COL[lv]))
        if a:
            out = area_out(a, with_records=False)
            out["placed_by"] = link.get("how")
            t = area(link.get("tract_gj")) if link.get("tract_gj") else None
            if t:
                out["tract"] = {"geoid": t["geoid"], "name": t["name"], "note": TRACT_NOTE,
                                "facts": {k: float(t[k]) for k in ("population", "median_hh_income", "poverty_rate", "median_age")
                                          if t.get(k) is not None}}
            return out
    return None


# --- search: "median income in Cook County", "median rent in Austin", "poverty rate of Mississippi counties" -------------

# Measure words (owner, 2026-11-13: education, housing, poverty, income, race, age and commute questions about places
# are census questions, never unknowns). None means "the facts, no one measure first". Bare words that usually mean
# a charity search (children, seniors, housing, immigrants, workers) are left out on purpose; their "share",
# "population" and "rate" forms are in.
MEASURE_WORDS = {
    "population": "population", "people": "population", "residents": "population", "how many people live": "population",
    "how many people": "population", "number of people": "population", "number of residents": "population",
    "income": "median_hh_income", "incomes": "median_hh_income", "household income": "median_hh_income",
    "median income": "median_hh_income", "median household income": "median_hh_income", "typical income": "median_hh_income",
    "how rich is": "median_hh_income", "how wealthy is": "median_hh_income",
    "median family income": "median_family_income", "family income": "median_family_income",
    "per capita income": "per_capita_income", "income per capita": "per_capita_income", "income per person": "per_capita_income",
    # FRED measures (app/fred.py; 2026-11-13): the census answer carries the FRED block, so these words map to the
    # nearest ACS measure and the current figures come with it.
    "per capita personal income": "per_capita_income", "personal income per capita": "per_capita_income",
    "personal income": "per_capita_income", "income per head": "per_capita_income",
    "house price index": "median_home_value", "home price index": "median_home_value", "housing price index": "median_home_value",
    "house price trend": "median_home_value", "home price trend": "median_home_value",
    "current unemployment": "unemployment_rate", "current unemployment rate": "unemployment_rate",
    "latest unemployment": "unemployment_rate", "latest unemployment rate": "unemployment_rate", "unemployment now": "unemployment_rate",
    "unemployment trend": "unemployment_rate", "unemployment history": "unemployment_rate", "jobless": "unemployment_rate",
    "economy": None, "the economy": None, "local economy": None, "economic conditions": None, "how is the economy": None,
    "households": "households", "number of households": "households", "how many households": "households",
    "poverty": "poverty_rate", "poverty rate": "poverty_rate", "poverty level": "poverty_rate", "people in poverty": "poverty_rate",
    "share in poverty": "poverty_rate", "percent in poverty": "poverty_rate", "how poor is": "poverty_rate",
    "median age": "median_age", "age": "median_age", "average age": "median_age", "how old are people": "median_age",
    "how old is the population": "median_age",
    "median home value": "median_home_value", "home value": "median_home_value", "home values": "median_home_value",
    "home prices": "median_home_value", "house prices": "median_home_value", "housing prices": "median_home_value",
    "median house price": "median_home_value", "median home price": "median_home_value",
    "median rent": "median_rent", "median gross rent": "median_rent", "rent": "median_rent", "rents": "median_rent",
    "rent prices": "median_rent", "cost of rent": "median_rent", "average rent": "median_rent", "typical rent": "median_rent",
    "housing units": "housing_units", "number of homes": "housing_units", "number of housing units": "housing_units",
    "how many homes": "housing_units", "how many housing units": "housing_units", "housing stock": "housing_units",
    "homeowners": "owner_share", "homeowner": "owner_share", "homeownership": "owner_share", "home ownership": "owner_share",
    "homeownership rate": "owner_share", "home ownership rate": "owner_share", "owner-occupied share": "owner_share",
    "owner occupied share": "owner_share", "share of homeowners": "owner_share", "percent homeowners": "owner_share",
    "renters": "renter_share", "renter": "renter_share", "renter share": "renter_share", "share of renters": "renter_share",
    "share renting": "renter_share", "percent renters": "renter_share", "percent renting": "renter_share",
    "education": "bachelors_share", "education level": "bachelors_share", "education levels": "bachelors_share",
    "educational attainment": "bachelors_share", "ed levels": "bachelors_share", "how educated is": "bachelors_share",
    "bachelor's": "bachelors_share", "bachelors": "bachelors_share", "bachelor's degree": "bachelors_share",
    "bachelors degree": "bachelors_share", "bachelor's degree share": "bachelors_share", "bachelors degree share": "bachelors_share",
    "bachelor's degrees": "bachelors_share", "bachelor's degree rate": "bachelors_share", "share with a bachelor's degree": "bachelors_share",
    "share with a bachelor's": "bachelors_share", "percent with a bachelor's degree": "bachelors_share", "degree share": "bachelors_share",
    "college degree": "bachelors_share", "college degrees": "bachelors_share", "college degree share": "bachelors_share",
    "college graduates": "bachelors_share", "college educated": "bachelors_share", "college-educated share": "bachelors_share",
    "share of college graduates": "bachelors_share", "percent college educated": "bachelors_share",
    "unemployment": "unemployment_rate", "unemployment rate": "unemployment_rate", "jobless rate": "unemployment_rate",
    "percent unemployed": "unemployment_rate", "share unemployed": "unemployment_rate",
    "labor force": "labor_force", "labour force": "labor_force", "size of the labor force": "labor_force",
    "civilian labor force": "labor_force", "workforce size": "labor_force",
    "commute": "mean_commute", "commute time": "mean_commute", "commute times": "mean_commute", "mean commute": "mean_commute",
    "average commute": "mean_commute", "travel time to work": "mean_commute", "commuting time": "mean_commute",
    "race": "white_share", "racial makeup": "white_share", "racial breakdown": "white_share", "racial composition": "white_share",
    "race and ethnicity": "white_share", "ethnicity": "hispanic_share", "ethnic makeup": "hispanic_share",
    "demographics": None, "census": None, "census data": None, "census facts": None, "demographic data": None,
    "demographic profile": None, "census profile": None,
    "white share": "white_share", "white population": "white_share", "percent white": "white_share", "share white": "white_share",
    "black share": "black_share", "black population": "black_share", "percent black": "black_share", "share black": "black_share",
    "african american share": "black_share", "african american population": "black_share", "african-american population": "black_share",
    "hispanic share": "hispanic_share", "hispanic population": "hispanic_share", "percent hispanic": "hispanic_share",
    "share hispanic": "hispanic_share", "latino share": "hispanic_share", "latino population": "hispanic_share",
    "percent latino": "hispanic_share", "hispanic or latino share": "hispanic_share",
    "asian share": "asian_share", "asian population": "asian_share", "percent asian": "asian_share", "share asian": "asian_share",
    "native american share": "native_share", "native american population": "native_share", "american indian population": "native_share",
    "american indian share": "native_share", "percent native american": "native_share",
    "foreign-born share": "foreign_born_share", "foreign born share": "foreign_born_share", "foreign-born": "foreign_born_share",
    "foreign born": "foreign_born_share", "foreign-born population": "foreign_born_share", "foreign born population": "foreign_born_share",
    "percent foreign born": "foreign_born_share", "percent foreign-born": "foreign_born_share", "share foreign born": "foreign_born_share",
    "immigrant share": "foreign_born_share", "immigrant population": "foreign_born_share", "share of immigrants": "foreign_born_share",
    "percent immigrants": "foreign_born_share", "how many immigrants live": "foreign_born_share",
    "foreign-born residents": "foreign_born_share", "foreign born residents": "foreign_born_share",
    "immigrant residents": "foreign_born_share", "born abroad": "foreign_born_share",
    "residents born abroad": "foreign_born_share", "people born abroad": "foreign_born_share", "foreign-born people": "foreign_born_share",
    "foreign born people": "foreign_born_share", "born outside the us": "foreign_born_share", "born outside the united states": "foreign_born_share",
    "foreign-born rate": "foreign_born_share", "share of foreign born": "foreign_born_share", "share of foreign-born": "foreign_born_share",
    "poverty rates": "poverty_rate", "poor residents": "poverty_rate", "people below the poverty line": "poverty_rate",
    "below the poverty line": "poverty_rate", "poverty share": "poverty_rate",
    "average commute time": "mean_commute", "mean commute time": "mean_commute", "commute length": "mean_commute",
    "time to work": "mean_commute", "drive to work": "mean_commute",
    "travel time": "mean_commute", "commute minutes": "mean_commute",
    "older residents": "over_65_share", "joblessness": "unemployment_rate", "college graduates share": "bachelors_share",
    "ed level": "bachelors_share", "schooling": "bachelors_share", "home owners": "owner_share",
    "house values": "median_home_value", "home price": "median_home_value",
    "under 18": "under_18_share", "share under 18": "under_18_share", "percent under 18": "under_18_share",
    "children share": "under_18_share", "share of children": "under_18_share", "child population": "under_18_share",
    "percent children": "under_18_share", "youth population": "under_18_share", "how many children live": "under_18_share",
    "over 65": "over_65_share", "65 and over": "over_65_share", "65 and older": "over_65_share", "share over 65": "over_65_share",
    "percent over 65": "over_65_share", "senior population": "over_65_share", "share of seniors": "over_65_share",
    "percent seniors": "over_65_share", "elderly population": "over_65_share", "elderly share": "over_65_share",
    "retiree share": "over_65_share", "older population": "over_65_share", "how many seniors live": "over_65_share",
}
_M_ALT = "|".join(re.escape(w) for w in sorted(MEASURE_WORDS, key=len, reverse=True))
_CHILD_WORDS = {"counties": "county", "parishes": "county", "boroughs": "county", "cities": "place", "towns": "place",
                "places": "place", "tracts": "tract", "census tracts": "tract", "neighborhoods": "tract", "neighbourhoods": "tract"}
_CHILD_ALT = "|".join(sorted(_CHILD_WORDS, key=len, reverse=True))
_PLACE_END = (r"(?:county|parish|borough|city|town|village|township|" + "|".join(re.escape(s.lower()) for s in sorted(STATE_NAMES.values(), key=len, reverse=True))
              + r"|,\s*[A-Za-z]{2}|\d{5})")
# "<measure> (of|in|for|at|across) <place>[ counties]"
QUESTION = re.compile(r"^\s*(?:what(?:'s| is| are| was|s)\s+(?:the\s+)?|how\s+(?:much|high|big|large|low)\s+is\s+(?:the\s+)?)?"
                      r"(?P<m>" + _M_ALT + r")(?:\s+(?:is|are|rate|share|level|levels|figures?|numbers?|stats?|statistics|data))?"
                      r"\s+(?:of|in|for|at|across|around|within)\s+(?:the\s+)?(?P<place>[^?]+?)\s*\??\s*$", re.I)
# "<place> poverty rate", "Travis County's median rent" (the place must end like a place: County, a state name, ", TX")
QUESTION_PLACE_FIRST = re.compile(r"^\s*(?:what(?:'s| is| are| was)\s+)?(?P<place>[^?]+?" + _PLACE_END + r")(?:'s|s')?\s+"
                                  r"(?P<m>" + _M_ALT + r")\s*\??\s*$", re.I)
# "Mississippi counties by poverty rate", "counties in Texas ranked by median income", "poorest counties in Mississippi"
QUESTION_RANKED = re.compile(r"^\s*(?:(?:what|which)\s+(?:are\s+)?(?:the\s+)?)?(?:(?P<place0>[^?]+?)\s+)?(?P<c>" + _CHILD_ALT + r")"
                             r"(?:\s+(?:in|of|across)\s+(?P<place1>[^?]+?))?\s+(?:ranked\s+|sorted\s+|ordered\s+)?by\s+(?:their\s+)?"
                             r"(?P<m>" + _M_ALT + r")(?:\s+(?:lowest|highest)\s+first)?\s*\??\s*$", re.I)
QUESTION_SUPERLATIVE = re.compile(r"^\s*(?:(?:what|which)\s+(?:are\s+)?)?(?:the\s+)?(?P<adj>poorest|richest|wealthiest|most educated|"
                                  r"least educated|best educated|oldest|youngest|most expensive|cheapest|most diverse|most hispanic|"
                                  r"most latino|most black|most asian|most foreign-born|most foreign born|most immigrant|most rural|"
                                  r"highest.poverty|lowest.poverty|highest.income|lowest.income|highest.rent|lowest.rent|"
                                  r"highest.unemployment|lowest.unemployment)\s+(?P<c>" + _CHILD_ALT + r")\s+(?:in|of|across)\s+"
                                  r"(?:the\s+)?(?P<place>[^?]+?)\s*\??\s*$", re.I)
SUPERLATIVES = {"poorest": ("poverty_rate", False), "richest": ("median_hh_income", False), "wealthiest": ("median_hh_income", False),
                "most educated": ("bachelors_share", False), "best educated": ("bachelors_share", False),
                "least educated": ("bachelors_share", True), "oldest": ("median_age", False), "youngest": ("median_age", True),
                "most expensive": ("median_home_value", False), "cheapest": ("median_home_value", True),
                "most diverse": ("white_share", True), "most hispanic": ("hispanic_share", False), "most latino": ("hispanic_share", False),
                "most black": ("black_share", False), "most asian": ("asian_share", False), "most foreign-born": ("foreign_born_share", False),
                "most foreign born": ("foreign_born_share", False), "most immigrant": ("foreign_born_share", False),
                "most rural": ("population", True), "highest poverty": ("poverty_rate", False), "lowest poverty": ("poverty_rate", True),
                "highest income": ("median_hh_income", False), "lowest income": ("median_hh_income", True),
                "highest rent": ("median_rent", False), "lowest rent": ("median_rent", True),
                "highest unemployment": ("unemployment_rate", False), "lowest unemployment": ("unemployment_rate", True)}
_CHILD_SUFFIX = re.compile(r"(?:'s|s')?\s+(?P<c>" + _CHILD_ALT + r")\s*$", re.I)
# "how educated is Travis County", "how big is Austin", "how old is Florida's population"
HOW_WORDS = {"educated": "bachelors_share", "rich": "median_hh_income", "wealthy": "median_hh_income", "poor": "poverty_rate",
             "old": "median_age", "young": "median_age", "big": "population", "large": "population", "populous": "population",
             "expensive": "median_home_value", "diverse": "white_share", "hispanic": "hispanic_share", "white": "white_share",
             "black": "black_share", "asian": "asian_share"}
QUESTION_HOW = re.compile(r"^\s*how\s+(?P<w>" + "|".join(HOW_WORDS) + r")\s+(?:is|are)\s+(?:the\s+)?(?:people\s+(?:of|in)\s+|residents\s+"
                          r"(?:of|in)\s+|population\s+(?:of|in)\s+)?(?P<place>[^?]+?)(?:'s\s+(?:people|residents|population))?\s*\??\s*$", re.I)
RANK_MAX = 25
# "list counties with the highest share of foreign-born residents", "which counties have the longest average commute?",
# "counties in Texas with the lowest poverty rate": a ranking with or without a place (none = the whole country)
RANK_WORDS = {"immigrants": "foreign_born_share", "immigrant": "foreign_born_share", "seniors": "over_65_share",
              "elderly": "over_65_share", "retirees": "over_65_share", "children": "under_18_share", "kids": "under_18_share",
              "minors": "under_18_share", "young people": "under_18_share", "unemployed": "unemployment_rate",
              "degrees": "bachelors_share", "renting": "renter_share", "owners": "owner_share", "commutes": "mean_commute",
              "commuting": "mean_commute"}
_RANK_ALT = "|".join(re.escape(w) for w in sorted({**MEASURE_WORDS, **RANK_WORDS}, key=len, reverse=True))
QUESTION_NATION_RANKED = re.compile(
    r"^\s*(?:(?:list|show|rank|name|find|give me|give|get)\s+(?:me\s+)?|(?:what|which)\s+(?:are\s+)?)?(?:the\s+)?(?:top\s+)?"
    r"(?:(?P<n>\d{1,3})\s+)?(?:(?P<place0>[^?]+?)\s+)??(?P<c>" + _CHILD_ALT + r")"
    r"(?:\s+(?:in|of|across)\s+(?P<place1>[^?]+?))?\s+(?:with|that have|which have|having|have|has|by|where)\s+(?:the\s+)?"
    r"(?P<dir>highest|lowest|largest|smallest|biggest|greatest|most|least|longest|shortest|top|bottom|fewest)\s+"
    r"(?:shares?\s+of\s+|rates?\s+of\s+|percent(?:age)?\s+of\s+|proportion\s+of\s+|number\s+of\s+|average\s+|mean\s+|median\s+)?"
    r"(?P<m>" + _RANK_ALT + r")(?:\s+(?:residents|people|population|rate|rates|share|shares|time|times|level|levels))?\s*\??\s*$", re.I)
_LOW_DIRS = {"lowest", "smallest", "least", "shortest", "bottom", "fewest"}
# "compare poverty rate in Monroe County, Indiana and Travis County, Texas"
QUESTION_COMPARE = re.compile(
    r"^\s*compare\s+(?:the\s+)?(?P<m>" + _RANK_ALT + r")(?:\s+(?:rate|rates|share|shares|level|levels))?\s+(?:in|of|for|between|across)\s+"
    r"(?P<a>[^?]+?)\s+(?:and|vs\.?|versus|with|to|against)\s+(?P<b>[^?]+?)\s*\??\s*$", re.I)
# "food banks in the poorest counties", "hospitals in the richest counties in Ohio": organizations ranked by their
# county's measure (an orgs_in_topic intent with area_measure; app/ask.py runs it through rank_topic_by_area)
QUESTION_ORGS_BY_AREA = re.compile(
    r"^\s*(?:(?:list|show|find|which|what)\s+(?:are\s+)?(?:the\s+)?)?(?P<kw>[^?]+?)\s+(?:in|of|from)\s+(?:the\s+)?(?P<adj>poorest|richest|"
    r"wealthiest|most educated|least educated|best educated|oldest|youngest|most expensive|cheapest|most diverse|most hispanic|"
    r"most latino|most black|most asian|most foreign-born|most foreign born|most immigrant|most rural|highest.poverty|lowest.poverty|"
    r"highest.income|lowest.income|highest.rent|lowest.rent|highest.unemployment|lowest.unemployment)\s+counties"
    r"(?:\s+(?:in|of)\s+(?P<st>[A-Za-z .]+?))?\s*\??\s*$", re.I)


def _measure_key(word: str) -> str | None:
    w = re.sub(r"\s+", " ", (word or "").lower().replace("’", "'")).strip(" ,.?")
    if w in MEASURE_WORDS:
        return MEASURE_WORDS[w]
    w2 = re.sub(r"\s+(?:residents|people|population|rate|rates|share|shares|time|times|level|levels)$", "", w)
    w2 = re.sub(r"^(?:the\s+)?(?:shares?\s+of\s+|rates?\s+of\s+|percent(?:age)?\s+of\s+|average\s+|mean\s+)", "", w2)
    return (MEASURE_WORDS.get(w2) or MEASURE_WORDS.get(w2 + " share") or MEASURE_WORDS.get(w2 + " rate")
            or RANK_WORDS.get(w) or RANK_WORDS.get(w2))


def org_question(q: str) -> dict | None:
    """"Food banks in the poorest counties" -> an orgs_in_topic intent ranked by the county's poverty rate."""
    if not PUBLIC:
        return None
    m = QUESTION_ORGS_BY_AREA.match((q or "").strip())
    if not m:
        return None
    adj = re.sub(r"[-\s]+", " ", m.group("adj").lower())
    if adj not in SUPERLATIVES:
        return None
    key, lowest = SUPERLATIVES[adj]
    st = state_code(m.group("st")) if m.group("st") else None
    kw = re.sub(r"^(?:all\s+|the\s+)", "", m.group("kw").strip(" ,"), flags=re.I)
    return {"intent": "orgs_in_topic", "keywords": kw[:80], "state": st, "min_revenue": None, "max_revenue": None,
            "area_measure": key, "area_lowest_first": lowest}


def _place_and_children(place: str, children: str | None = None) -> tuple[str, str | None]:
    """"Mississippi counties" -> ("Mississippi", "county"); "the city of Austin" -> ("Austin", None)."""
    place = re.sub(r"^(?:the\s+)?(?:city|town|county|state)\s+of\s+", "", place.strip(" ,"), flags=re.I)
    m = _CHILD_SUFFIX.search(place)
    if m:
        children = _CHILD_WORDS[m.group("c").lower()]
        place = place[:m.start()].strip(" ,")
    return place, children


def question(q: str) -> dict | None:
    """A census question as an intent for app/ask.py, or None: "median rent in Austin, TX" (one measure of one place),
    "poverty rate of Mississippi counties" and "poorest counties in Mississippi" (a state's counties ranked by it)."""
    if not PUBLIC:
        return None
    q = (q or "").strip()
    m = QUESTION_COMPARE.match(q)
    if m and _measure_key(m.group("m")):
        return {"intent": "census_area", "place": m.group("a").strip(" ,"), "measure": _measure_key(m.group("m")),
                "compare_with": m.group("b").strip(" ,.")}
    m = QUESTION_NATION_RANKED.match(q)
    if m and _measure_key(m.group("m")):
        place = (m.group("place1") or m.group("place0") or "").strip(" ,")
        if place:
            place, _ = _place_and_children(place)
        out = {"intent": "census_area", "place": place or "United States", "measure": _measure_key(m.group("m")),
               "children": _CHILD_WORDS[m.group("c").lower()], "lowest_first": m.group("dir").lower() in _LOW_DIRS}
        if m.group("n"):
            out["limit"] = max(1, min(int(m.group("n")), RANK_HARD_MAX))
        return out
    m = QUESTION_SUPERLATIVE.match(q)
    if m and re.sub(r"[-\s]+", " ", m.group("adj").lower()) in SUPERLATIVES:
        key, lowest = SUPERLATIVES[re.sub(r"[-\s]+", " ", m.group("adj").lower())]
        place, _ = _place_and_children(m.group("place"))
        return {"intent": "census_area", "place": place, "measure": key, "children": _CHILD_WORDS[m.group("c").lower()],
                "lowest_first": lowest}
    m = QUESTION_RANKED.match(q)
    if m and (m.group("place0") or m.group("place1")):
        place, _ = _place_and_children(m.group("place1") or m.group("place0"))
        return {"intent": "census_area", "place": place, "measure": _measure_key(m.group("m")),
                "children": _CHILD_WORDS[m.group("c").lower()], "lowest_first": bool(re.search(r"lowest\s+first", q, re.I))}
    m = QUESTION_HOW.match(q)
    if m:
        place, _ = _place_and_children(m.group("place"))
        return {"intent": "census_area", "place": place, "measure": HOW_WORDS[m.group("w").lower()]} if place else None
    m = QUESTION.match(q) or QUESTION_PLACE_FIRST.match(q)
    if not m:
        return None
    place, children = _place_and_children(m.group("place"))
    if not place:
        return None
    out = {"intent": "census_area", "place": place, "measure": _measure_key(m.group("m"))}
    if children:
        out["children"] = children
    return out


def ranked(a: dict, level: str, measure: str, lowest_first: bool = False, limit: int | None = RANK_MAX) -> list[dict]:
    """A state's counties or places, a county's places or tracts, or, for the nation, every county, city or tract
    in the country, ranked by one measure in SQL. Nationwide, areas under NATION_MIN_POP residents are left out so
    the tiniest places do not crowd the top (2026-11-13)."""
    if measure not in MEASURE_INFO or level not in ("county", "place", "tract") or not ready():
        return []
    where, params = ["level = %s", f"{measure} IS NOT NULL"], [level]
    if a["level"] == "state":
        where.append("state_fips = %s")
        params.append(a["state_fips"])
    elif a["level"] == "county" and level in ("place", "tract"):
        where += ["state_fips = %s", "county_fips = %s"]
        params += [a["state_fips"], a["county_fips"]]
    elif a["level"] == "nation":
        where.append("population >= %s")
        params.append(NATION_MIN_POP[level])
    else:
        return []
    if level == "tract":
        where.append("population > 0")
    params.append(max(1, min(int(limit or RANK_MAX), RANK_HARD_MAX)))
    sql = (f"SELECT * FROM census_area WHERE {' AND '.join(where)} "
           f"ORDER BY {measure} {'ASC' if lowest_first else 'DESC'}, name LIMIT %s")
    with db.conn(timeout="20s") as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def rank_topic_by_area(t: dict, measure: str, lowest_first: bool = False) -> dict:
    """A topic search's organizations ranked by a census measure of their county ("food banks in the poorest
    counties"): each row gets its county, a link and the value; rows whose county is unknown go last."""
    rows = t.get("rows") or []
    if measure not in MEASURE_INFO or not rows or not ready():
        return t
    eins = [r.get("ein") for r in rows if r.get("ein")]
    with db.conn(timeout="20s") as conn:
        found = {r["ein"]: r for r in conn.execute(
            f"SELECT l.key AS ein, a.short_name, a.stusab, a.slug, a.population, a.{measure} AS v "
            "FROM census_links l JOIN census_area a ON a.gisjoin = l.county_gj "
            "WHERE l.kind = 'org' AND a.level = 'county' AND l.key = ANY(%s)", (eins,)).fetchall()}
    for r in rows:
        c = found.get(r.get("ein"))
        r["county_name"] = f"{c['short_name']}, {c['stusab']}" if c else None
        r["county_url"] = drill_url(f"/census/{c['stusab'].lower()}/{c['slug']}", topic=" ".join(t.get("words") or []),
                                    measure=measure, kind="org") if c else None       # the link keeps the topic (2026-11-13)
        r["area_value"] = c["v"] if c else None
    rows.sort(key=lambda r: (r["area_value"] is None, (float(r["area_value"]) if lowest_first else -float(r["area_value"]))
                             if r["area_value"] is not None else 0, r.get("name") or ""))
    t["area_rank"] = {"measure": measure, "label": MEASURE_INFO[measure]["label"], "fmt": MEASURE_INFO[measure]["fmt"],
                      "lowest_first": lowest_first, "placed": sum(1 for r in rows if r["area_value"] is not None)}
    return t


SUGGESTIONS = [("Which counties have the highest poverty rate?", "poverty_rate"),
               ("Counties with the highest share of foreign-born residents", "foreign_born_share"),
               ("Which counties have the longest average commute?", "mean_commute"),
               ("Richest counties in Texas", "median_hh_income"), ("Median rent in Austin, TX", "median_rent"),
               ("Most educated cities in California", "bachelors_share"), ("Poorest counties in Mississippi", "poverty_rate"),
               ("Food banks in the poorest counties", "poverty_rate"),
               ("Compare poverty rate in Cook County, Illinois and Travis County, Texas", "poverty_rate")]


def suggestions(measure: str | None = None, limit: int = 4) -> list[dict]:
    """Census questions that do return rows, the asked-for measure's first: what a "No results" page offers
    instead of an unrelated idea (owner, 2026-11-13)."""
    from urllib.parse import quote
    if not PUBLIC or not ready():
        return []
    ordered = [s for s in SUGGESTIONS if s[1] == measure] + [s for s in SUGGESTIONS if s[1] != measure]
    return [{"question": q, "url": "/search?q=" + quote(q)} for q, _ in ordered[:limit]]


def answer(intent: dict) -> dict:
    """The search result for a census question: the area, its facts (the asked-for measure's group first), the FURP
    records in it, a map link, and, when asked, its counties, cities or tracts ranked by the measure."""
    place = intent.get("place") or ("United States" if intent.get("children") else "")
    hits = lookup(place, intent.get("state"))
    if not hits:
        return {"kind": "none"}
    a = hits[0]
    nation = a["level"] == "nation"
    measure = intent.get("measure") if intent.get("measure") in MEASURE_INFO else None
    fs = facts(a)
    group = next((g for g, keys in FACT_GROUPS if measure in keys), None) if measure else None
    if group:
        fs = [g for g in fs if g["group"] == group] + [g for g in fs if g["group"] != group]
    out = {"kind": "census", "area": a, "url": url_for(a), "facts": fs, "measure": measure, "group": group,
           "summary": [] if nation else furp_summary(a["gisjoin"]),
           "top_orgs": [] if nation else furp_top(a["gisjoin"], a["level"], "org", TOP if measure else 25),
           "people": [] if nation else top_people(a["gisjoin"], a["level"], 10), "others": [] if nation else hits[1:6],
           "total": 1, "name": display_name(a), "nation": nation,
           "map_url": ("/census/map" + (f"?m={measure}" if measure in MAP_MEASURES else "")) if nation
           else (url_for(a) + f"?m={measure}") if measure and a["level"] in ("state", "county") and measure in MAP_MEASURES
           else url_for(a)}
    out["economy"] = _fred_for_area(a)        # "Economy now (FRED)": unemployment, income, population, house prices
    level = intent.get("children")
    if level and measure:
        rows = ranked(a, level, measure, bool(intent.get("lowest_first")), intent.get("limit") or RANK_MAX)
        if rows:
            out.update(ranked=rows, ranked_level=level, ranked_label={"county": "counties", "place": "cities and towns",
                                                                      "tract": "census tracts"}[level],
                       lowest_first=bool(intent.get("lowest_first")),
                       ranked_note=(f"{'counties' if level == 'county' else 'cities and towns' if level == 'place' else 'tracts'} "
                                    f"with {NATION_MIN_POP[level]:,} or more residents") if nation else None)
    other = intent.get("compare_with")
    if other:                                 # "compare poverty rate in Monroe County, Indiana and Travis County, Texas"
        hb = lookup(other, intent.get("compare_state"))
        if hb:
            b = hb[0]
            keys = ([measure] if measure else []) + [k for _, ks in FACT_GROUPS for k in ks if k != measure]
            out["compare"] = {"b": b, "name_b": display_name(b), "url_b": url_for(b), "rows": [
                {"key": k, **MEASURE_INFO[k], "va": a.get(k), "vb": b.get(k), "url_a": census_gov_url(a, MEASURE_INFO[k]["table"]),
                 "url_b": census_gov_url(b, MEASURE_INFO[k]["table"])}
                for k in keys if a.get(k) is not None or b.get(k) is not None]}
            out["total"] = 2
    return out


def place_facts(city: str | None, state: str | None) -> dict | None:
    """For an organizations-in-a-place search result: the place's (or state's) headline facts, in one line."""
    if not PUBLIC or not ready() or not (state or city):
        return None
    try:
        a = None
        if city and state:
            link = link_for_address(None, city, state)
            a = area(link["place_gj"]) if link and link.get("place_gj") else None
        if not a and state and state_code(state):
            a = find("state", state_code(state), state_code(state).lower())
        if not a:
            return None
        loaded = loaded_measures()
        keys = [k for k in ("population", "median_hh_income", "poverty_rate", "median_age", "bachelors_share") if k in loaded]
        return {"area": a, "name": display_name(a), "url": url_for(a), "summary": furp_summary(a["gisjoin"]),
                "lines": [{"label": MEASURE_INFO[k]["label"], "value": fmt(a.get(k), MEASURE_INFO[k]["fmt"]),
                           "url": census_gov_url(a, MEASURE_INFO[k]["table"])} for k in keys if a.get(k) is not None]}
    except Exception:  # noqa: BLE001
        return None


# --- the places behind a result list (owner, 2026-11-13: "make sure to show demographic data") -------------------------
#
# Every result list (search, /ask, the API and the MCP search tool) gets a compact census panel: the rows are placed
# (by their census_links row when they have one, else by ZIP, city and state), grouped by county (and the city most
# of them are in), and the top areas are shown with the measures that fit the question: a question about schools
# shows education, one about shelters shows housing, one about food banks shows poverty. One batch of small queries
# per result list, cached a few minutes; nothing when the census is not loaded.

TOPIC_MEASURES = [      # (topic, pattern over the question, measures in column order); first match wins
    ("housing", r"housing|homeless|shelter|\brents?\b|rental|mortgage|affordab|landlord|evict|tenant|home ?owner|habitat for "
                r"humanity|real estate|apartment|housing authorit",
     ["housing_units", "owner_share", "renter_share", "median_home_value", "median_rent", "median_hh_income"]),
    ("education", r"school|college|universit|student|degree|graduat|literacy|tuition|educat|scholarship|academ|teacher|campus|"
                  r"faculty|alumni|\bk-?12\b|charter",
     ["bachelors_share", "median_hh_income", "poverty_rate", "under_18_share"]),
    ("immigration", r"immigra|refugee|migrant|asylum|language|\besl\b|foreign.born|newcomer|resettle|citizenship|naturaliz",
     ["foreign_born_share", "hispanic_share", "asian_share", "population", "median_hh_income"]),
    ("seniors", r"senior|\bag(?:e)?ing\b|elder|retire|older adult|nursing home|assisted living|hospice|alzheimer|dementia|"
                r"\b65\b|medicare",
     ["over_65_share", "median_age", "median_hh_income", "poverty_rate"]),
    ("children", r"child|youth|\bkids?\b|famil|\bteens?\b|juvenile|foster|day ?care|parent|\bboys\b|\bgirls\b|pediatric|adoption|"
                 r"head start|scouts?\b",
     ["under_18_share", "households", "median_family_income", "poverty_rate"]),
    ("health", r"health|hospital|medicaid|clinic|medical|patient|\bnurs|disease|mental|physician|doctor|cancer|addiction|rehab|"
               r"opioid|diabetes|dental",
     ["poverty_rate", "over_65_share", "foreign_born_share", "median_hh_income", "population"]),
    ("jobs", r"\bjobs?\b|workforce|\bemploy(?:ment|ers?|ability)\b|unemploy|\blabor\b|\bworkers?\b|career|vocation|\bunions?\b|wage|"
             r"commut|job training|apprentice",
     ["unemployment_rate", "labor_force", "mean_commute", "median_hh_income"]),
    ("race", r"\brace\b|racial|civil rights|\bblack\b|african.american|naacp|hispanic|latin[oax]s?\b|\basian\b|native american|"
             r"tribal|\btribes?\b|american indian|\bequity\b|diversity|minority|urban league",
     ["white_share", "black_share", "hispanic_share", "asian_share", "native_share"]),
    ("poverty", r"poverty|\bpoor\b|\bfood\b|hunger|hungry|welfare|pantry|pantries|soup kitchen|low.income|needy|basic needs|"
                r"charit|relief|salvation army|united way|goodwill|\bmeals?\b|benevolen",
     ["poverty_rate", "median_hh_income", "per_capita_income", "population"]),
]
DEFAULT_MEASURES = ["population", "median_hh_income", "poverty_rate", "bachelors_share"]
PLACES_MAX = 8          # areas shown
PLACES_ROWS = 60        # rows placed (the page's rows and a little more)
_URL_KINDS = [(re.compile(r"^/org/(\d{9})(?:[/?#]|$)"), "org"),
              (re.compile(r"^/institution/(?:[a-z0-9-]+-)?(\d+)(?:[/?#]|$)"), "college"),
              (re.compile(r"^/contractor/(?:[a-z0-9-]+-)?(\d+)(?:[/?#]|$)"), "contractor"),
              (re.compile(r"^/recalls/firm/([^/?#]+)"), "recallfirm"),
              (re.compile(r"^/form5500/sponsor/(\d+)"), "f5500"),
              (re.compile(r"^/lobbying/client/(?:[a-z0-9-]+-)?(\d+)(?:[/?#]|$)"), "lda_client")]
_NO_PLACES = {"census", "compare", "documents", "unsupported", "empty", "none", "listed_at", "registration", "buybacks",
              "org_unknown", "org_choices", "school_choices"}


def topic(question: str) -> dict:
    """The measures that fit a question's subject: {"topic", "measures"}."""
    q = (question or "").lower()
    for name, pat, keys in TOPIC_MEASURES:
        if re.search(pat, q):
            return {"topic": name, "measures": list(keys)}
    return {"topic": "general", "measures": list(DEFAULT_MEASURES)}


def _placement(r: dict) -> tuple | None:
    """How one result row is placed: ("link", kind, key) for a record in census_links; ("addr", zip5, city, state)
    otherwise; None when the row has no place at all."""
    if not isinstance(r, dict):
        return None
    ein = r.get("ein") or r.get("grantor_ein") or r.get("recipient_org") or r.get("recipient_ein")
    if not ein and r.get("org_totals"):
        ein = ((r["org_totals"] or [{}])[0] or {}).get("ein")
    if not ein and isinstance(r.get("org_url"), str):
        m = _URL_KINDS[0][0].match(r["org_url"])
        ein = m.group(1) if m else None
    if ein and re.fullmatch(r"\d{9}", str(ein)):
        return ("link", "org", str(ein))
    if r.get("unitid"):
        return ("link", "college", str(r["unitid"]))
    if r.get("firm_id"):
        return ("link", "recallfirm", str(r["firm_id"]))
    for u in (r.get("subject_url"), r.get("url"), r.get("org_url")):
        if isinstance(u, str):
            u = re.sub(r"^https?://[^/]+", "", u)          # the API's absolute URLs
            for pat, kind in _URL_KINDS:
                m = pat.match(u)
                if m:
                    return ("link", kind, m.group(1))
    z = (re.match(r"\s*(\d{5})", str(r.get("zip") or r.get("zip5") or "")) or [None, None])[1]
    city = (r.get("city") or "").strip().upper() or None
    state = r.get("state") or ((r.get("states") or [None])[0] if isinstance(r.get("states"), list) else None)
    state = (str(state or "").strip().upper()[:2]) or None
    if z or (city and state) or state:
        return ("addr", z, city if state else None, state)
    return None


def _numbers(r: dict, kind: str | None) -> tuple:
    """(pay, pay_name, revenue) a row carries: one year's pay (never a lifetime total), the latest revenue."""
    pay = None
    for k in ("pay", "latest_pay", "max_comp", "total_pay", "top_pay"):
        if r.get(k):
            try:
                pay = float(r[k])
                break
            except (TypeError, ValueError):
                pass
    if pay is None and kind in ("top_paid", "coaches", "payroll") and r.get("value"):
        try:
            pay = float(r["value"])
        except (TypeError, ValueError):
            pay = None
    rev = None
    for k in ("latest_total_revenue", "revenue", "total_revenue"):
        if r.get(k):
            try:
                rev = float(r[k])
                break
            except (TypeError, ValueError):
                pass
    name = r.get("pay_name") or r.get("display_name") or r.get("subject_name") or r.get("person_name") or r.get("name_raw")
    if not name and r.get("name") and pay:
        # An organization row carrying its top pay (topic rows: top_pay, top_title): name the role, not the organization.
        name = (f"{(r.get('top_title') or 'The top-paid person').strip()} at {r['name']}" if r.get("top_pay") or r.get("ein")
                else r["name"])
    if name and pay and re.search(r"\d|\bsched\b|\bsee\b|\bschedule\b", str(name), re.I):
        name = "The top-paid person listed"          # a filing's "See Sched O" placeholder, not a name
    return (pay, str(name)[:100] if name and pay else None, rev)


def _resolve(placements: tuple) -> list[dict | None]:
    """The state, county and place GISJOINs of each placement, in a few batched queries."""
    by_kind: dict[str, set] = {}
    zips, cities = set(), set()
    for p in placements:
        if not p:
            continue
        if p[0] == "link":
            by_kind.setdefault(p[1], set()).add(p[2])
        else:
            if p[1]:
                zips.add(p[1])
            if p[2] and p[3]:
                cities.add((p[3], p[2]))
    links: dict = {}
    zip_county: dict = {}
    city_place: dict = {}
    st_gj = {s["stusab"]: s["gisjoin"] for s in states()}
    from app.geo import place_norm
    with db.conn(timeout="10s") as conn:
        for kind, keys in by_kind.items():
            for row in conn.execute("SELECT key, zip5, city, state, state_gj, county_gj, place_gj FROM census_links "
                                    "WHERE kind = %s AND key = ANY(%s)", (kind, list(keys))).fetchall():
                links[(kind, row["key"])] = dict(row)
        # Links placed by state only still get a county through their ZIP; records with no link go by address.
        for lk in links.values():
            if not lk.get("county_gj") and lk.get("zip5"):
                zips.add(lk["zip5"])
        if zips:
            for row in conn.execute("SELECT zip5, gisjoin FROM census_zip_county WHERE zip5 = ANY(%s) AND dominant",
                                    (list(zips),)).fetchall():
                zip_county[row["zip5"]] = row["gisjoin"]
        if cities:
            want = {f"{st}|{place_norm(city)}": (st, city) for st, city in cities}
            for row in conn.execute("""SELECT gp.state, gp.place_norm, a.gisjoin, a.state_fips, a.county_fips FROM geo_places gp
                                       JOIN census_area a ON a.level = 'place' AND a.gisjoin = 'G' || left(gp.geoid, 2) || '0' || substr(gp.geoid, 3)
                                       WHERE gp.state || '|' || gp.place_norm = ANY(%s)""", (list(want),)).fetchall():
                key = want.get(f"{row['state']}|{row['place_norm']}")
                if key and key not in city_place:
                    city_place[key] = {"place_gj": row["gisjoin"],
                                       "county_gj": gisjoin("county", row["state_fips"] + row["county_fips"]) if row["county_fips"] else None}
    out = []
    for p in placements:
        if not p:
            out.append(None)
            continue
        if p[0] == "link":
            lk = links.get((p[1], p[2]))
            if not lk:
                out.append(None)
                continue
            r = {"state_gj": lk.get("state_gj"), "county_gj": lk.get("county_gj") or zip_county.get(lk.get("zip5") or ""),
                 "place_gj": lk.get("place_gj")}
        else:
            z, city, st = p[1], p[2], p[3]
            cp = city_place.get((st, city)) if city and st else None
            r = {"state_gj": st_gj.get(st) if st else None, "county_gj": zip_county.get(z or "") or (cp or {}).get("county_gj"),
                 "place_gj": (cp or {}).get("place_gj")}
        out.append(r if any(r.values()) else None)
    return out


@ttl_lru(ttl=300, maxsize=256)
def _places(topic_name: str, measures: tuple, placements: tuple, numbers: tuple, kind: str | None) -> dict | None:
    loaded = loaded_measures()
    keys = [k for k in measures if k in loaded]
    if not keys:
        return None
    resolved = _resolve(placements)
    groups: dict = {}
    place_count: dict = {}
    placed = 0
    for res, num in zip(resolved, numbers):
        if not res:
            continue
        gj = res.get("county_gj") or res.get("state_gj")
        if not gj:
            continue
        placed += 1
        g = groups.setdefault(gj, {"n": 0, "revenue": 0.0, "pay": None, "pay_name": None})
        g["n"] += 1
        pay, pay_name, rev = num
        if rev:
            g["revenue"] += rev
        if pay and (g["pay"] is None or pay > g["pay"]):
            g["pay"], g["pay_name"] = pay, pay_name
        if res.get("place_gj"):
            place_count[res["place_gj"]] = place_count.get(res["place_gj"], 0) + 1
    if not groups:
        return None
    top = sorted(groups, key=lambda k: (-groups[k]["n"], -groups[k]["revenue"]))[:PLACES_MAX]
    dominant = max(place_count, key=place_count.get) if place_count else None
    if dominant and place_count[dominant] * 2 < placed:
        dominant = None                 # a city leads only when most of the rows are in it
    want = list(top) + ([dominant] if dominant else [])
    with db.conn(timeout="10s") as conn:
        areas = {r["gisjoin"]: dict(r) for r in conn.execute("SELECT * FROM census_area WHERE gisjoin = ANY(%s)", (want,)).fetchall()}
    states_in = sorted({a["stusab"] for a in areas.values() if a.get("stusab")})
    reference = area(gisjoin("state", areas[top[0]]["state_fips"])) if len(states_in) == 1 and areas.get(top[0]) \
        and areas[top[0]]["level"] != "state" else None

    def row(gj: str, n: int | None) -> dict | None:
        a = areas.get(gj)
        if not a:
            return None
        first = keys[0]
        return {"gisjoin": gj, "name": display_name(a), "level": LEVEL_LABEL[a["level"]], "url": url_for(a),
                "map_url": (url_for(a) + f"?m={first}") if a["level"] in ("state", "county") and first in MAP_MEASURES else url_for(a),
                "n": n, "share": round(100.0 * n / placed) if n and placed else None,
                "vals": {k: a.get(k) for k in keys}, "fmt": {k: fmt(a.get(k), MEASURE_INFO[k]["fmt"]) for k in keys},
                "table_urls": {k: census_gov_url(a, MEASURE_INFO[k]["table"]) for k in keys}, "state": a.get("stusab")}
    out_areas = []
    if dominant and dominant not in top:
        d = row(dominant, place_count[dominant])
        if d:
            d["lead"] = True
            out_areas.append(d)
    for gj in top:
        r = row(gj, groups[gj]["n"])
        if r:
            out_areas.append(r)
    if not out_areas:
        return None
    comps = []
    lead = areas.get(top[0])
    g = groups[top[0]]
    label = {"org": "nonprofits", "orgs": "nonprofits", "topic": "nonprofits", "similar": "nonprofits", "category_answer": "nonprofits",
             "person_orgs": "nonprofits", "daf_orgs": "sponsors", "funders": "funders", "funders_like": "funders", "people": "people",
             "top_paid": "people", "org_people": "people", "vendors": "vendors", "payroll": "people", "coaches": "coaches",
             "board": "entries", "school": "schools", "school_choices": "schools", "recalls": "firms"}.get(kind or "", "records")
    if lead:
        if g["pay"] and lead.get("median_hh_income"):
            comps += [c["text"] for c in compare(lead, {"pay": g["pay"], "pay_name": g["pay_name"]}) if c["kind"] == "pay_vs_income"]
        if g["revenue"] and lead.get("population") and float(lead["population"]) > 0:
            where = display_name(lead)
            n = g["n"]
            comps.append(f"The {n} {label if n != 1 else label.rstrip('s')} listed in {where} report {fmt(g['revenue'], 'money')} in "
                         f"revenue together, {fmt(g['revenue'] / float(lead['population']), 'money')} per resident "
                         f"(population {fmt(lead['population'], 'num')}).")
        if reference and keys[0] in ("poverty_rate", "bachelors_share", "median_hh_income", "unemployment_rate", "foreign_born_share",
                                     "renter_share", "median_rent", "over_65_share", "under_18_share") \
                and lead.get(keys[0]) is not None and reference.get(keys[0]) is not None:
            info = MEASURE_INFO[keys[0]]
            lv, sv = float(lead[keys[0]]), float(reference[keys[0]])
            if sv:
                rel = "above" if lv > sv * 1.05 else "below" if lv < sv * 0.95 else "about the same as"
                comps.append(f"{info['label']} in {display_name(lead)}, where most of these {label} are, is {fmt(lv, info['fmt'])}, "
                             f"{rel} the {display_name(reference)} figure of {fmt(sv, info['fmt'])}.")
    ref_row = None
    if reference:
        ref_row = {"name": display_name(reference), "url": url_for(reference), "level": "state", "n": None,
                   "fmt": {k: fmt(reference.get(k), MEASURE_INFO[k]["fmt"]) for k in keys},
                   "vals": {k: reference.get(k) for k in keys},
                   "table_urls": {k: census_gov_url(reference, MEASURE_INFO[k]["table"]) for k in keys}}
    return {"topic": topic_name, "measures": [MEASURE_INFO[k] for k in keys], "areas": out_areas, "compare": comps,
            "placed": placed, "total": len(placements), "reference": ref_row, "states": states_in,
            "how": "Rows are placed by their record's ZIP code and city name (county and city), never by street address."}


def places_for_rows(question: str, rows: list, kind: str | None = None, subject: str | None = None) -> dict | None:
    """The census panel for a list of result rows (any kind that carries an EIN, a school id, a record URL, a ZIP
    or a city and state). None when nothing can be placed or the census is not loaded."""
    if not PUBLIC or not rows or not ready():
        return None
    try:
        t = topic(question)
        ps, nums = [], []
        for r in rows[:PLACES_ROWS]:
            if not isinstance(r, dict):
                continue
            p = _placement(r)
            if p:
                ps.append(p)
                nums.append(_numbers(r, kind))
        if not ps:
            return None
        res = _places(t["topic"], tuple(t["measures"]), tuple(ps), tuple(nums), kind)
        # Every area link keeps the question, its subject and the kind (drill_url; owner, 2026-11-13).
        return _with_drill(res, drill_ctx(question, topic=subject, kind=RESULT_KINDS.get(kind or "")))
    except Exception:  # noqa: BLE001 - an extra panel; never fail the page
        log.exception("census: places for rows")
        return None


def places_for_result(question: str, result: dict) -> dict | None:
    """The census panel for an /ask result (app/ask.py run): the rows it lists, or the one organization or school
    it is about."""
    if not isinstance(result, dict):
        return None
    kind = result.get("kind")
    if kind in _NO_PLACES:
        return None
    rows = result.get("rows") if isinstance(result.get("rows"), list) else None
    topic_words = None
    if kind == "person_orgs":
        rows = result.get("orgs")
    elif kind == "funders":
        rows = (result.get("fu") or {}).get("rows") if isinstance(result.get("fu"), dict) else result.get("fu")
    elif kind == "similar":
        rows = (result.get("sim") or {}).get("rows")
    elif kind == "funders_like":
        rows = (result.get("like") or {}).get("rows")
    elif kind == "topic":
        t = result.get("t") or {}
        rows = t.get("rows") or t.get("orgs") if isinstance(t, dict) else None
        topic_words = " ".join(t.get("words") or []) if isinstance(t, dict) else None
    elif kind == "category_answer":
        rows = result.get("orgs")
    elif kind in ("org_people", "org_money", "timeseries") and isinstance(result.get("org"), dict):
        org = dict(result["org"])
        if kind == "org_people" and rows:
            best = max((r for r in rows if isinstance(r, dict)), key=lambda r: float(r.get("latest_pay") or r.get("total") or 0), default=None)
            if best and (best.get("latest_pay") or best.get("total")):
                org.update(pay=float(best.get("latest_pay") or best.get("total")), pay_name=best.get("display_name"))
        rows = [org]
    elif kind == "vendors" and isinstance(result.get("org"), dict):
        rows = [result["org"]] + list(rows or [])
    elif kind == "school" and isinstance(result.get("inst"), dict) and result["inst"].get("college"):
        rows = [result["inst"]["college"]]
    if not rows:
        return None
    return places_for_rows(question, rows, kind, subject=topic_words)


def places_for_search(q: str, ctx: dict) -> dict | None:
    """The census panel for the classic results page (app/main.py search_results): the organizations, people (through
    the organization that pays them most), contractors and schools found."""
    rows: list = []
    for key in ("named_orgs", "pair_orgs", "orgs"):
        rows += [o for o in (ctx.get(key) or []) if isinstance(o, dict)]
    rows += [p for p in ((ctx.get("people") or {}).get("results") or []) if isinstance(p, dict)]
    rows += [c for c in (ctx.get("contractors") or []) if isinstance(c, dict)]
    rows += [s for s in (ctx.get("schools") or []) if isinstance(s, dict)]
    seen, uniq = set(), []
    for r in rows:
        k = r.get("ein") or r.get("unitid") or r.get("id") or id(r)
        if k in seen:
            continue
        seen.add(k)
        uniq.append(r)
    return places_for_rows(q, uniq, "search")


def places_facts(places: dict | None) -> dict | None:
    """The panel as compact data for the short answer (app/answer.py): figures as the page shows them."""
    if not places or not places.get("areas"):
        return None
    labels = {m["key"]: m["label"] for m in places["measures"]}
    areas = [{"area": a["name"], "level": a["level"], "rows_here": a["n"],
              **{labels[k]: a["fmt"][k] for k in labels if a["fmt"].get(k) not in (None, "-")}} for a in places["areas"]]
    out = {"topic": places["topic"], "rows_placed": places["placed"], "rows_total": places["total"], "areas": areas,
           "comparisons": places.get("compare") or [],
           "note": "Census figures (ACS 2020-2024, IPUMS NHGIS) for the counties and cities most of the rows are in; "
                   "rows_here is how many of the rows sit in that area."}
    if places.get("reference"):
        r = places["reference"]
        out["state_for_comparison"] = {"area": r["name"], **{labels[k]: r["fmt"][k] for k in labels if r["fmt"].get(k) not in (None, "-")}}
    return out


def places_out(places: dict | None) -> dict | None:
    """The panel for the JSON API and MCP: `areas` on a search response."""
    if not places or not places.get("areas"):
        return None
    from app.public_api import SITE_URL
    def one(a):
        return {"name": a["name"], "level": a["level"], "url": SITE_URL + (a.get("drill_url") or a["url"]),
                "area_url": SITE_URL + a["url"], "rows_here": a["n"],
                "share_of_placed_rows_pct": a.get("share"),
                "measures": {k: {"value": float(a["vals"][k]) if a["vals"].get(k) is not None else None, "label": MEASURE_INFO[k]["label"],
                                 "unit": MEASURE_INFO[k]["fmt"], "table": MEASURE_INFO[k]["table"], "table_url": a["table_urls"][k]}
                             for k in a["vals"]}}
    return {"topic": places["topic"], "rows_placed": places["placed"], "rows_total": places["total"],
            "areas": [one(a) for a in places["areas"]],
            "state_for_comparison": one(places["reference"]) if places.get("reference") else None,
            "comparisons": places.get("compare") or [], "how": places["how"], "context": places.get("ctx") or {},
            "source": "IPUMS NHGIS (ACS 2020-2024 five-year estimates); credit \"Data: IPUMS NHGIS\" with the citation.",
            "citation": CITATION}


# --- the drill-down context (owner, 2026-11-13: "when there's a deep dive, e.g. a list of counties for a specific
#     purpose like homelessness, clicking a county must keep the second part (homelessness) for a list of charities").
#     Every place link in a result carries the question (q), its subject words (topic), the record kind and the
#     measure; the area pages read them (drill_section) and show the matching records in that area first. -----------

CTX_KEYS = ("q", "topic", "kind", "measure")
DRILL_ROWS = 50
DRILL_KINDS = {**{k: v[0] for k, v in KINDS.items()}, "person": "Highest-paid people on nonprofit returns"}
# Result kinds (app/ask.py, app/main.py) -> the census_links kind their rows are.
RESULT_KINDS = {"org": "org", "orgs": "org", "topic": "org", "similar": "org", "category_answer": "org", "person_orgs": "org",
                "daf_orgs": "org", "funders": "org", "funders_like": "org", "org_money": "org", "timeseries": "org",
                "people": "person", "top_paid": "person", "org_people": "person", "payroll": "person", "coaches": "person",
                "vendors": "contractor", "school": "college", "school_choices": "college", "recalls": "recallfirm",
                "f5500": "f5500", "fed": "fed", "contractor": "contractor", "college": "college"}
_QWORD = re.compile(r"[a-z0-9]+")
_Q_STOP = set("""what whats which who are is was were the a an of in on at with have has had most least highest lowest top
    bottom list show find give me my our its their counties county parishes parish boroughs borough cities city towns town
    places place states state tracts tract by where that and or for per rate rates share shares residents people population
    number count many much how biggest largest smallest best worst ranked rank ranking across nationwide national country
    nation us usa america american compare compared versus vs between from to all every each any other than more less
    fewer higher lower richest poorest wealthiest educated oldest youngest expensive cheapest diverse rural urban
    first ten twenty fifty hundred""".split())
for _phrase in list(MEASURE_WORDS) + list(RANK_WORDS) + list(HOW_WORDS) + list(SUPERLATIVES) + list(STATE_NAMES.values()) \
        + list(NATION_WORDS) + list(_LOW_DIRS):
    _Q_STOP.update(_QWORD.findall(_phrase.lower()))
_Q_STOP -= {"food", "housing", "health", "homeless", "veterans", "children", "seniors", "immigrants", "jobs", "schools",
            "hospitals", "churches", "arts", "animals", "environment", "women", "youth", "black", "hispanic", "asian",
            "native", "latino", "immigrant", "refugees", "refugee", "senior", "elderly", "disabled", "cancer", "mental"}


def topic_from_question(q: str | None) -> str:
    """The subject of a question with its place, measure and question words taken out: "food banks in the poorest
    counties" -> "food banks"; "counties with the most homelessness charities" -> "homelessness"; "which counties have
    the highest poverty rate" -> "" (the measure carries that one)."""
    from app import funders
    q = (q or "").strip()
    if not q:
        return ""
    oq = org_question(q)
    if oq and oq.get("keywords"):
        return " ".join(funders.topic_words(oq["keywords"]))
    return " ".join(w for w in funders.topic_words(q) if w not in _Q_STOP and not w.isdigit())[:120]


def drill_ctx(q: str | None = None, topic: str | None = None, kind: str | None = None, measure: str | None = None) -> dict:
    """The context a result's place links carry: the question, its subject words (from the question when not given),
    the record kind and the measure; empties left out."""
    q = re.sub(r"\s+", " ", (q or "")).strip()[:300]
    topic = re.sub(r"\s+", " ", (topic or "")).strip()[:120] or (topic_from_question(q) if q else "")
    out = {}
    if q:
        out["q"] = q
    if topic:
        out["topic"] = topic
    if kind in DRILL_KINDS:
        out["kind"] = kind
    if measure in MEASURE_INFO:
        out["measure"] = measure
    return out


def drill_url(target, ctx: dict | None = None, **more) -> str | None:
    """An area page link that keeps the question's context: `target` is an area (dict) or a URL; `ctx` and `more`
    give q, topic, kind and measure (empties dropped; `more` wins). Used by every result template, the places panel,
    the API and MCP `areas`, the topic tables and deep queries, so every drill-down keeps the subject."""
    base = url_for(target) if isinstance(target, dict) else (str(target) if target else None)
    if not base:
        return None
    merged = {**(ctx or {})}
    for k, v in more.items():
        if v is not None and not (hasattr(v, "_undefined_name")):      # a Jinja Undefined is "not given"
            merged[k] = v
    params = {}
    for k in CTX_KEYS:
        v = merged.get(k)
        if v is None or hasattr(v, "_undefined_name"):
            continue
        v = re.sub(r"\s+", " ", str(v)).strip()
        if not v or (k == "kind" and v not in DRILL_KINDS) or (k == "measure" and v not in MEASURE_INFO):
            continue
        params[k] = v[:300] if k == "q" else v[:120]
    if not params:
        return base
    return base + ("&" if "?" in base else "?") + urlencode(params)


def _drill_col(level: str, kind: str) -> str | None:
    if kind == "person":
        return {"state": "state_gj", "county": "county_gj", "place": "place_gj"}.get(level)
    return LEVEL_COL.get(level)


@ttl_lru(ttl=300, maxsize=2048)
def drill_rows(gj: str, level: str, topic: str, kind: str = "org", ntee: str | None = None, limit: int = DRILL_ROWS) -> dict:
    """The records of one kind in an area that match the topic words, in one query (cached a few minutes per area and
    topic): organizations by name and mission statement (org_profile.doc, the same matching as /topics), the
    highest-paid people at such organizations (census_area_people), other kinds by name (census_links). Every word
    first; when no record has them all, any word. {"rows", "total", "mode", "words"}."""
    from app import funders
    words = funders.topic_words(topic)
    out = {"rows": [], "total": 0, "mode": "all", "words": words}
    col = _drill_col(level, kind)
    if not words or not col or kind not in DRILL_KINDS or not ready():
        return out
    limit = max(1, min(int(limit), 200))
    try:
        with db.conn(timeout="15s") as conn:
            for mode, joiner in (("all", " & "), ("any", " | ")):
                if mode == "any" and len(words) == 1:
                    break
                if kind == "org":
                    extra = " AND p.ntee_code = %(ntee)s" if ntee else ""
                    rows = conn.execute(f"""
                        SELECT p.ein, p.name, p.state, p.ntee_code, p.revenue, p.expenses, p.top_title, p.top_pay, p.latest_year,
                               l.city, count(*) OVER () AS total_n, ts_rank(p.doc, to_tsquery('english', %(q)s)) AS rank
                        FROM census_links l JOIN org_profile p ON p.ein = l.key
                        WHERE l.kind = 'org' AND l.{col} = %(gj)s AND p.doc @@ to_tsquery('english', %(q)s){extra}
                        ORDER BY rank DESC, p.revenue DESC NULLS LAST, p.ein LIMIT %(lim)s""",
                        {"q": joiner.join(words), "gj": gj, "lim": limit, "ntee": ntee}).fetchall()
                elif kind == "person":
                    rows = conn.execute(f"""
                        SELECT pp.cluster_id, pp.name, pp.title, pp.ein, pp.org_name, pp.tax_year, pp.total,
                               count(*) OVER () AS total_n
                        FROM census_area_people pp JOIN org_profile p ON p.ein = pp.ein
                        WHERE pp.{col} = %(gj)s AND p.doc @@ to_tsquery('english', %(q)s)
                        ORDER BY pp.total DESC NULLS LAST, pp.name LIMIT %(lim)s""",
                        {"q": joiner.join(words), "gj": gj, "lim": limit}).fetchall()
                else:
                    op = "ALL" if mode == "all" else "ANY"
                    rows = conn.execute(f"""
                        SELECT key, name, city, state, value, count(*) OVER () AS total_n
                        FROM census_links WHERE {col} = %(gj)s AND kind = %(kind)s AND name ILIKE {op}(%(pats)s)
                        ORDER BY value DESC NULLS LAST, name LIMIT %(lim)s""",
                        {"gj": gj, "kind": kind, "pats": [f"%{w}%" for w in words], "lim": limit}).fetchall()
                if rows:
                    url = KINDS[kind][1] if kind in KINDS and kind != "org" else None   # orgs and people link by ein and cluster_id
                    out.update(rows=[{**dict(r), **({"url": url(r["key"])} if url else {})} for r in rows],
                               total=int(rows[0]["total_n"]), mode=mode)
                    break
    except Exception:  # noqa: BLE001 - an extra section; never fail the page
        log.exception("census: drill rows %s %s %r %s", gj, level, topic, kind)
    return out


def drill_section(a: dict, params) -> dict | None:
    """What an area page shows first when it was reached from a result (?q=, ?topic=, ?kind=, ?measure=): the
    matching records in the area, the asked-for measure, and the way back to the question. None without parameters,
    so the plain page is unchanged."""
    get = params.get if hasattr(params, "get") else (lambda k, d=None: d)
    q = re.sub(r"\s+", " ", str(get("q") or "")).strip()[:300]
    topic = re.sub(r"\s+", " ", str(get("topic") or "")).strip()[:120]
    kind = str(get("kind") or "org")
    kind = kind if kind in DRILL_KINDS else "org"
    measure = str(get("measure") or "")
    measure = measure if measure in MEASURE_INFO else None
    if not (q or topic or measure):
        return None
    from app import funders
    own = set(_QWORD.findall((display_name(a) or "").lower())) | {(a.get("stusab") or "").lower(), "county", "parish",
                                                                   "borough", "city", "town", "tract", "census"}
    own |= set(_QWORD.findall((STATE_NAMES.get(a.get("stusab") or "") or "").lower()))
    words = [w for w in (funders.topic_words(topic) or funders.topic_words(topic_from_question(q))) if w not in own][:8]
    out = {"q": q, "back_url": ("/ask?" + urlencode({"q": q})) if q else None, "words": words, "topic": " ".join(words),
           "title": (topic if topic and words else " ".join(words)), "kind": kind, "kind_label": DRILL_KINDS[kind],
           "rows": [], "total": 0, "mode": "all", "measure": None, "more_url": None, "state_url": None}
    if measure:
        info = MEASURE_INFO[measure]
        out["measure"] = {**info, "value": a.get(measure), "text": fmt(a.get(measure), info["fmt"]) if a.get(measure) is not None else None,
                          "table_url": census_gov_url(a, info["table"]) if a.get("geoid") is not None else None}
    if words:
        r = drill_rows(a["gisjoin"], a["level"], " ".join(words), kind)
        out.update(rows=r["rows"], total=r["total"], mode=r["mode"])
        if kind == "org":
            out["more_url"] = "/topics?" + urlencode({"q": " ".join(words), "area": a["gisjoin"]})
            if a["level"] != "state" and a.get("stusab"):
                out["state_url"] = "/topics?" + urlencode({"q": " ".join(words), "state": a["stusab"]})
    return out


def _with_drill(res: dict | None, ctx: dict) -> dict | None:
    """The places panel with each area's drill-down link (a copy: _places is cached)."""
    if not res or not res.get("areas"):
        return res
    out = {**res, "ctx": ctx, "areas": [{**a, "drill_url": drill_url(a["url"], ctx)} for a in res["areas"]]}
    if res.get("reference"):
        out["reference"] = {**res["reference"], "drill_url": drill_url(res["reference"]["url"], ctx)}
    return out


def topic_in_area(a: dict, keywords: str, ntee: str | None = None, limit: int = 100) -> dict:
    """/topics?area=<gisjoin>: the topic search restricted to one area, shaped like funders.topic() so the topic
    page renders it (words, rows, codes, total, mode), plus the area."""
    r = drill_rows(a["gisjoin"], a["level"], keywords, "org", ntee, limit)
    counts: dict = {}
    for row in r["rows"]:
        counts[row.get("ntee_code")] = counts.get(row.get("ntee_code"), 0) + 1
    codes = [{"ntee_code": k, "n": n} for k, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0] or ""))[:12]]
    return {"words": r["words"], "rows": r["rows"], "codes": codes, "total": r["total"], "mode": r["mode"], "state": None,
            "ntee": ntee, "area": a, "area_gj": a["gisjoin"], "area_name": display_name(a), "area_url": url_for(a)}


def county_links(t: dict, ctx: dict | None = None) -> dict:
    """Each organization's county on a topic result (the reverse drill-down: a county link that carries the topic),
    in one query; rows whose county is unknown get none. Sets t["county_links"] when any row was placed."""
    rows = t.get("rows") or []
    if not rows or not ready():
        return t
    eins = [r.get("ein") for r in rows if isinstance(r, dict) and r.get("ein")]
    if not eins:
        return t
    try:
        with db.conn(timeout="15s") as conn:
            found = {r["ein"]: r for r in conn.execute(
                "SELECT l.key AS ein, a.short_name, a.stusab, a.slug, a.level FROM census_links l JOIN census_area a ON a.gisjoin = l.county_gj "
                "WHERE l.kind = 'org' AND l.key = ANY(%s)", (eins,)).fetchall()}
    except Exception:  # noqa: BLE001
        log.exception("census: county links")
        return t
    ctx = dict(ctx or {})
    ctx.setdefault("topic", " ".join(t.get("words") or []))
    ctx.setdefault("kind", "org")
    placed = 0
    for r in rows:
        if not isinstance(r, dict):
            continue
        c = found.get(r.get("ein"))
        if c and not r.get("county_url"):
            r["county_name"] = f"{c['short_name']}, {c['stusab']}"
            r["county_url"] = drill_url(c, ctx)
        if c:
            placed += 1
    t["county_links"] = placed > 0
    t["county_placed"] = placed
    return t


# --- the Browse entries ----------------------------------------------------------------------------------------------------

def more_group() -> list[dict]:
    if not PUBLIC:
        return []
    return [{"title": "Places and the census", "links": [
        ("/census", "Census: every state, county, city and tract", "population, income, poverty, housing and more from IPUMS NHGIS, "
                                                                   "with the nonprofits, people, contractors and other FURP records in each place"),
        ("/census/area", "Find an area by ZIP or city", ""),
        ("/boards/census-revenue-per-resident", "Counties with the most nonprofit revenue per resident", ""),
        ("/boards/census-nonprofits-per-10k", "Counties with the most nonprofits per 10,000 residents", ""),
        ("/boards/census-pay-vs-income", "Nonprofit pay against the local median income", ""),
        ("/boards/census-poor-counties-rich-nonprofits", "High-poverty counties with big nonprofits", ""),
        ("/boards/census-places-revenue-per-resident", "Cities with the most nonprofit revenue per resident", ""),
        ("/boards/census-federal-per-resident", "Counties with the most federal money per resident", ""),
        ("/census/tables", "The census tables loaded", "")]}]


# --- pages -----------------------------------------------------------------------------------------------------------------

def _measure(request: Request) -> str:
    m = (request.query_params.get("m") or DEFAULT_MEASURE).strip()
    return m if m in MEASURE_INFO and m != "pop2020" else DEFAULT_MEASURE


def _kind(request: Request) -> str:
    k = (request.query_params.get("k") or "org").strip()
    return k if k in KINDS else "org"


def _map_ctx(request: Request, features: list[dict], areas: list[dict], us: bool, pts: list[dict] | None = None,
             labels: dict | None = None, highlight: set | None = None) -> dict:
    """The choropleth for a page: the measure chosen (?m=), the values and links per area."""
    from app import census_map
    m = _measure(request)
    info = MEASURE_INFO[m]
    by = {a["gisjoin"]: a for a in areas}
    values = {gj: (float(a[m]) if a.get(m) is not None else None) for gj, a in by.items()}
    links = {gj: url_for(a) for gj, a in by.items()}
    loaded = loaded_measures()
    svg = census_map.render(features, values if m in loaded else {}, info["fmt"], links, us=us, points=pts,
                            legend=info["label"] + (f" ({ACS_LABEL})" if m in loaded else " (not loaded yet)"),
                            labels=labels, highlight=highlight, point_label=KINDS[_kind(request)][0].lower())
    choices = [(k, MEASURE_INFO[k]["label"]) for k in MAP_MEASURES if k in loaded]
    return {"map_svg": svg, "measure": m, "measure_info": info, "measure_choices": choices, "map_kind": _kind(request),
            "kind_choices": [(k, v[0]) for k, v in KINDS.items() if k not in ("biz", "fec_committee")]}


def _common(request: Request) -> dict:
    return {"loaded": loaded_measures(), "ready": ready(), "source": SOURCE, "citation": CITATION, "citation_url": CITATION_URL,
            "kinds": KINDS, "measure_catalog": MEASURE_INFO, "fact_groups": FACT_GROUPS}


@router.get("/census", response_class=HTMLResponse)
def census_index(request: Request):
    if not PUBLIC:
        raise HTTPException(404)
    from app import census_map
    sts = states()
    feats = census_map.shapes("state") if sts else []
    ctx = _map_ctx(request, feats, sts, us=True) if feats else {"map_svg": "", "measure": DEFAULT_MEASURE,
                                                                 "measure_info": MEASURE_INFO[DEFAULT_MEASURE], "measure_choices": [],
                                                                 "map_kind": "org", "kind_choices": []}
    summary = {}
    try:
        with db.conn() as conn:
            if conn.execute("SELECT to_regclass('census_area_furp') AS t").fetchone()["t"]:
                summary = {(r["gisjoin"]): r for r in conn.execute(
                    "SELECT f.gisjoin, f.n, f.total FROM census_area_furp f JOIN census_area a USING (gisjoin) "
                    "WHERE a.level = 'state' AND f.kind = 'org'").fetchall()}
    except Exception:  # noqa: BLE001
        summary = {}
    rows = [{**s, "url": url_for(s), "orgs": (summary.get(s["gisjoin"]) or {}).get("n"),
             "org_revenue": (summary.get(s["gisjoin"]) or {}).get("total")} for s in sts]
    return _render(request, "census.html", states=rows, tables=tables_loaded(), **ctx, **_common(request))


@router.get("/census/tables", response_class=HTMLResponse)
def census_tables(request: Request):
    if not PUBLIC:
        raise HTTPException(404)
    return _render(request, "census_tables.html", tables=tables_loaded(), measures=[MEASURE_INFO[m[0]] for m in MEASURES],
                   **_common(request))


@router.get("/census/area", response_class=HTMLResponse)
def census_area_lookup(request: Request, q: str = Query("", max_length=120), zip: str = Query("", max_length=10),
                       city: str = Query("", max_length=80), state: str = Query("", max_length=30)):
    """Find an area: a ZIP, "City, ST", a county, a state. One hit goes straight to its page."""
    if not PUBLIC:
        raise HTTPException(404)
    hits = []
    if zip.strip() or (city.strip() and state.strip()):
        link = link_for_address(zip.strip() or None, city.strip() or None, state.strip() or None)
        if link:
            for lv in ("place", "county", "state") if city.strip() else ("county", "state"):
                a = area(link.get(LEVEL_COL[lv]))
                if a:
                    hits = [a]
                    break
    elif q.strip():
        hits = lookup(q, state or None, 25)
    if hits and (q or zip or city) and (len(hits) == 1 or hits[0].get("exact")):
        return RedirectResponse(url_for(hits[0]), status_code=302)
    return _render(request, "census_area.html", q=q, zip=zip, city=city, state=state, hits=hits, url_for=url_for,
                   display_name=display_name, **_common(request))


@router.get("/census/of/{kind}/{key}", include_in_schema=False)
def census_of(kind: str, key: str, state: str = Query("", max_length=2)):
    """The census page for one FURP record (the "area" links on leaderboard rows; owner, 2026-11-13): its city, else
    its county, else its state (from ?state= when the record has no census_links row)."""
    if not PUBLIC:
        raise HTTPException(404)
    link = link_for(kind, key[:120]) if kind in KINDS else None
    if not link and state_code(state):
        link = link_for_address(None, None, state_code(state))
    for lv in ("place", "county", "state"):
        a = area((link or {}).get(LEVEL_COL[lv]))
        if a:
            return RedirectResponse(url_for(a), status_code=302)
    raise HTTPException(404)


def _state_or_404(st: str) -> dict:
    if not PUBLIC or not _ST.match(st or ""):
        raise HTTPException(404)
    a = find("state", st.upper(), st.lower())
    if not a:
        raise HTTPException(404)
    return a


def _records(a: dict) -> dict:
    """The FURP records sections of an area page."""
    summary = furp_summary(a["gisjoin"])
    tops = {s["kind"]: furp_top(a["gisjoin"], a["level"], s["kind"]) for s in summary if s["kind"] != "biz"}
    return {"summary": summary, "tops": tops, "people": top_people(a["gisjoin"], a["level"]),
            "facts": facts(a), "parents": parents(a)}


@router.get("/census/map", include_in_schema=False)
def census_us_map(request: Request):
    if not PUBLIC:
        raise HTTPException(404)
    from app import census_map
    return _export(request, census_map.shapes("state"), states(), "United States", "/census")


@router.get("/census/{st}", response_class=HTMLResponse)
def census_state(request: Request, st: str):
    a = _state_or_404(st)
    from app import census_map
    counties = children("county", a["state_fips"])
    feats = census_map.shapes("county", a["state_fips"])
    pts = points(a["gisjoin"], "state", _kind(request))
    ctx = _map_ctx(request, feats, counties, us=False, pts=pts)
    places = children("place", a["state_fips"], limit=50, order="population")
    return _render(request, "census_state.html", a=a, drill=drill_section(a, request.query_params), counties=counties, places=places, url_for=url_for,
                   display_name=display_name, fmt=fmt, place_short=place_short, **_records(a), **ctx, **_common(request))


@router.get("/census/{st}/map", include_in_schema=False)
def census_state_map(request: Request, st: str):
    a = _state_or_404(st)
    from app import census_map
    return _export(request, census_map.shapes("county", a["state_fips"]), children("county", a["state_fips"]),
                   f"{a['name']} counties", f"/census/{st.lower()}")


@router.get("/census/tract/{geoid}", response_class=HTMLResponse)
def census_tract(request: Request, geoid: str):
    if not PUBLIC or not _GEOID.match(geoid):
        raise HTTPException(404)
    a = find("tract", geoid=geoid)
    if not a:
        raise HTTPException(404)
    from app import census_map
    county = parents(a)["county"]
    feats = census_map.shapes("tract", a["state_fips"], a["county_fips"])
    tracts = children("tract", a["state_fips"], a["county_fips"])
    ctx = _map_ctx(request, feats, tracts, us=False, highlight={a["gisjoin"]})
    return _render(request, "census_tract.html", a=a, drill=drill_section(a, request.query_params), county=county, url_for=url_for, display_name=display_name, fmt=fmt,
                   tract_note=TRACT_NOTE, **_records(a), **ctx, **_common(request))


@router.get("/census/tract/{geoid}/map", include_in_schema=False)
def census_tract_map(request: Request, geoid: str):
    if not PUBLIC or not _GEOID.match(geoid):
        raise HTTPException(404)
    a = find("tract", geoid=geoid)
    if not a:
        raise HTTPException(404)
    from app import census_map
    return _export(request, [s for s in [census_map.shape(a["gisjoin"])] if s], [a], a["name"], f"/census/tract/{geoid}")


@router.get("/census/{st}/place/{slug}", response_class=HTMLResponse)
def census_place(request: Request, st: str, slug: str):
    state = _state_or_404(st)
    if not _SLUG.match(slug):
        raise HTTPException(404)
    a = find("place", st.upper(), slug)
    if not a:
        raise HTTPException(404)
    from app import census_map
    p = parents(a)
    feats = [s for s in [census_map.shape(a["gisjoin"])] if s]
    pts = points(a["gisjoin"], "place", _kind(request))
    ctx = _map_ctx(request, feats, [a], us=False, pts=pts)
    return _render(request, "census_place.html", a=a, drill=drill_section(a, request.query_params), state=state, county=p["county"], url_for=url_for, display_name=display_name,
                   fmt=fmt, place_short=place_short, **_records(a), **ctx, **_common(request))


@router.get("/census/{st}/place/{slug}/map", include_in_schema=False)
def census_place_map(request: Request, st: str, slug: str):
    _state_or_404(st)
    a = find("place", st.upper(), slug) if _SLUG.match(slug) else None
    if not a:
        raise HTTPException(404)
    from app import census_map
    return _export(request, [s for s in [census_map.shape(a["gisjoin"])] if s], [a], display_name(a),
                   f"/census/{st.lower()}/place/{slug}")


@router.get("/census/{st}/{slug}", response_class=HTMLResponse)
def census_county(request: Request, st: str, slug: str):
    state = _state_or_404(st)
    if not _SLUG.match(slug):
        raise HTTPException(404)
    a = find("county", st.upper(), slug)
    if not a:
        raise HTTPException(404)
    from app import census_map
    tracts = children("tract", a["state_fips"], a["county_fips"])
    feats = census_map.shapes("tract", a["state_fips"], a["county_fips"])
    places = children("place", a["state_fips"], a["county_fips"], order="population")
    labels = {p["gisjoin"]: place_short(p["short_name"]) for p in places[:12]}
    pts = points(a["gisjoin"], "county", _kind(request))
    # Places as labels over the tracts: their internal points are in census_area (lat, lon).
    place_feats = [{"gisjoin": p["gisjoin"], "name": p["name"], "lon": p["lon"], "lat": p["lat"], "geom": []} for p in places[:12]
                   if p.get("lon") is not None]
    ctx = _map_ctx(request, feats + place_feats, tracts, us=False, pts=pts, labels=labels)
    tracts_top = sorted(tracts, key=lambda t: -(t["population"] or 0))[:300]
    return _render(request, "census_county.html", a=a, drill=drill_section(a, request.query_params), state=state, tracts=tracts, tracts_top=tracts_top, places=places, url_for=url_for,
                   display_name=display_name, fmt=fmt, place_short=place_short, **_records(a), **ctx, **_common(request))


@router.get("/census/{st}/{slug}/map", include_in_schema=False)
def census_county_map(request: Request, st: str, slug: str):
    _state_or_404(st)
    a = find("county", st.upper(), slug) if _SLUG.match(slug) else None
    if not a:
        raise HTTPException(404)
    from app import census_map
    return _export(request, census_map.shapes("tract", a["state_fips"], a["county_fips"]),
                   children("tract", a["state_fips"], a["county_fips"]), display_name(a), f"/census/{st.lower()}/{slug}")


def _export(request: Request, features: list[dict], areas: list[dict], name: str, page_path: str) -> Response:
    """The map export: GeoJSON polygons with the measures as properties, or a CSV with each area's center point
    and measures (Datawrapper, Google My Maps and Mapshaper take both), as app/geo.py does for record lists."""
    import datetime as dt
    import json
    from app import census_map, geo
    from app.config import SITE_URL
    fmt_ = (request.query_params.get("format") or "csv").lower()
    loaded = loaded_measures()
    cols = ["pop2020"] + [m[0] for m in MEASURES]
    props = {a["gisjoin"]: {"url": SITE_URL + (url_for(a) or ""), "level": a["level"], "state": a["stusab"],
                            **{c: (float(a[c]) if a.get(c) is not None else None) for c in cols if c in loaded}} for a in areas}
    today = dt.date.today().isoformat()
    source = f"furp.org, {SITE_URL}{page_path}, retrieved {today}; data: IPUMS NHGIS ({CITATION_URL}), outlines: Census TIGER/Line 2026"
    safe = re.sub(r"[^A-Za-z0-9]+", "-", name).strip("-").lower() or "census"
    if fmt_ == "geojson":
        fc = census_map.geojson(features, props)
        fc["metadata"] = {"source": source, "areas": len(features), "measures": [c for c in cols if c in loaded]}
        return Response(json.dumps(fc, default=str), media_type="application/geo+json",
                        headers={"Content-Disposition": f'attachment; filename="furp-census-{safe}-{today}.geojson"'})
    rows = [{"name": a["name"], "level": a["level"], "state": a["stusab"], "geoid": a["geoid"], "gisjoin": a["gisjoin"],
             "url": props[a["gisjoin"]]["url"], **{c: props[a["gisjoin"]].get(c) for c in cols if c in loaded},
             "latitude": a.get("lat"), "longitude": a.get("lon")} for a in areas]
    fields = ["name", "level", "state", "geoid", "gisjoin", "url"] + [c for c in cols if c in loaded] + ["latitude", "longitude", "source"]
    return Response(geo.to_csv(rows, fields, source), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="furp-census-{safe}-map-{today}.csv"'})


def person_area(cluster_id: int) -> dict | None:
    """The API's census_area block on a person's profile: through the organization of their latest filing, with
    their pay as a multiple of that area's median household income."""
    if not PUBLIC or not ready():
        return None
    try:
        with db.conn() as conn:
            r = conn.execute("""SELECT p.ein, p.tax_year,
                                       coalesce(p.comp_org, 0) + coalesce(p.comp_related, 0) + coalesce(p.other_comp, 0) AS total
                                FROM people p JOIN person_cluster_members m ON m.person_id = p.id
                                WHERE m.cluster_id = %s AND NOT p.is_duplicate ORDER BY p.tax_year DESC, total DESC LIMIT 1""",
                             (cluster_id,)).fetchone()
    except Exception:  # noqa: BLE001
        return None
    if not r:
        return None
    out = entity_area("org", r["ein"])
    if out:
        out["via_organization_ein"] = r["ein"]
        inc = (out.get("facts") or {}).get("median_hh_income", {}).get("value")
        if r["total"] and inc:
            out["pay_vs_median_household_income"] = {"pay": float(r["total"]), "year": r["tax_year"],
                                                    "multiple": round(float(r["total"]) / inc, 1)}
    return out
