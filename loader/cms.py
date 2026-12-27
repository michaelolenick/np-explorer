"""CMS Care Compare: nursing homes and hospitals, from the Centers for Medicare & Medicaid Services' official open data
(owner, 2026-12-16 data queue #3). Public domain.

Sources (files in /bulk/cms, from the Provider Data Catalog https://data.cms.gov/provider-data/ and the Medicare enrollment
data https://data.cms.gov/provider-characteristics/hospitals-and-other-facilities):
  nursing homes  Provider Information (4pq5-n9py: ratings, staffing, ownership type, chain, fines), Ownership (y2hd-n93e: every owner and
                 manager with percentages), Penalties (g6vv-u9sr: fines and payment denials), Health Deficiencies (r5ix-sfxw: every
                 inspection citation with scope and severity)
  hospitals      Hospital General Information (xubh-q36u: ratings, ownership type), Hospital Value-Based Purchasing total performance score
                 (ypbt-wvdk), Readmissions Reduction Program (9n3s-kdb3), Hospital-Acquired Condition Reduction Program (yq43-i98g),
                 Hospital Enrollments and Hospital All Owners (Medicare enrollment: legal entity, officers, directors and owners)

Schema cms:
  nh_providers, nh_penalties, nh_deficiencies, hospitals, hosp_readmissions, hosp_enrollments
  owners  one table of everyone and every company that owns or manages a facility: nursing home owners (CCN) and hospital owners,
          officers and directors (CCN via the enrollment); owner_kind 'person' or 'org', normalized names for the cross-references
  companies  one row per owning organization (normalized name): facilities, beds, fines (the /care/company pages)

Usage: .venv/bin/python -m loader.cms [update]        nightly
       .venv/bin/python -m loader.cms download | load | summarize
Refresh (owner, 2026-12-27): CMS publishes whole files only. `update` reads the two catalogs' dates, and when one is newer than what the
database holds (cms.loads 'src:<file>') downloads the files behind the changed tables and writes only the rows that differ
(db.write_differences). Nothing is emptied or swapped. Exit 9: nothing new.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import json
import re
import sys
from pathlib import Path

from app.names import normalize_name
from loader import db, fetch

RAW = Path("/bulk/cms")
CATALOG = "https://data.cms.gov/provider-data/api/1/metastore/schemas/dataset/items/{id}"
DATASETS = {"nh_providers": "4pq5-n9py", "nh_owners": "y2hd-n93e", "nh_penalties": "g6vv-u9sr", "nh_deficiencies": "r5ix-sfxw",
            "hospitals": "xubh-q36u", "hvbp": "ypbt-wvdk", "hrrp": "9n3s-kdb3", "hac": "yq43-i98g"}
ENROLL_CATALOG = "https://data.cms.gov/data.json"

DDL = """
CREATE SCHEMA IF NOT EXISTS cms;
CREATE TABLE IF NOT EXISTS cms.nh_providers (
    ccn text PRIMARY KEY, name text, address text, city text, state text, zip text, phone text, county text, ownership_type text,
    beds integer, avg_residents numeric, provider_type text, legal_name text, first_approved date, chain_name text, chain_id text,
    chain_facilities integer, ccrc boolean, special_focus text, abuse_icon boolean, overall_rating smallint, health_rating smallint,
    qm_rating smallint, staffing_rating smallint, rn_hours numeric, total_nurse_hours numeric, nurse_turnover numeric, rn_turnover numeric,
    admin_departures integer, fines integer, fines_total bigint, payment_denials integer, penalties integer, infection_citations integer,
    changed_ownership boolean, lat double precision, lon double precision, processed date);
CREATE INDEX IF NOT EXISTS cms_nh_state ON cms.nh_providers (state, fines_total DESC);
CREATE INDEX IF NOT EXISTS cms_nh_chain ON cms.nh_providers (chain_id) WHERE chain_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS cms.nh_penalties (
    ccn text NOT NULL, penalty_date date, penalty_type text, fine_id text, amount bigint, denial_start date, denial_days integer);
CREATE INDEX IF NOT EXISTS cms_nhp_ccn ON cms.nh_penalties (ccn);
CREATE TABLE IF NOT EXISTS cms.nh_deficiencies (
    ccn text NOT NULL, survey_date date, survey_type text, category text, tag text, description text, scope_severity text,
    corrected text, correction_date date, cycle smallint, standard boolean, complaint boolean, infection_control boolean);
CREATE INDEX IF NOT EXISTS cms_nhd_ccn ON cms.nh_deficiencies (ccn, survey_date DESC);
CREATE TABLE IF NOT EXISTS cms.hospitals (
    ccn text PRIMARY KEY, name text, address text, city text, state text, zip text, county text, phone text, hospital_type text,
    ownership text, emergency boolean, birthing_friendly boolean, overall_rating smallint, mort_better smallint, mort_worse smallint,
    safety_better smallint, safety_worse smallint, readm_better smallint, readm_worse smallint, hvbp_year smallint, hvbp_score numeric,
    hac_year smallint, hac_score numeric, hac_penalty boolean, readm_penalized smallint, enrollment_id text, legal_name text, npi text,
    structure text, nonprofit boolean, incorporated_state text);
CREATE INDEX IF NOT EXISTS cms_hosp_state ON cms.hospitals (state);
CREATE TABLE IF NOT EXISTS cms.hosp_readmissions (
    ccn text NOT NULL, measure text, discharges integer, excess_ratio numeric, predicted numeric, expected numeric, readmissions integer,
    start_date date, end_date date);
CREATE INDEX IF NOT EXISTS cms_hr_ccn ON cms.hosp_readmissions (ccn);
CREATE TABLE IF NOT EXISTS cms.owners (
    id bigserial PRIMARY KEY, facility_kind text NOT NULL, ccn text NOT NULL, facility_name text, state text, city text,
    owner_kind text NOT NULL, name text NOT NULL, name_norm text, role text, pct numeric, pct_text text, since date, owner_type text,
    flags text, owner_state text, owner_city text);
CREATE INDEX IF NOT EXISTS cms_owners_ccn ON cms.owners (facility_kind, ccn);
CREATE INDEX IF NOT EXISTS cms_owners_person ON cms.owners (state, name_norm) WHERE owner_kind = 'person';
CREATE INDEX IF NOT EXISTS cms_owners_org ON cms.owners (name_norm) WHERE owner_kind = 'org';
CREATE TABLE IF NOT EXISTS cms.loads (name text PRIMARY KEY, rows integer, source_date text, loaded timestamptz);
"""


def _s(v, n=300):
    v = (v or "").strip()
    return v[:n] or None


def _n(v):
    v = (v or "").strip().replace(",", "").replace("$", "").replace("%", "")
    try:
        return float(v) if v else None
    except ValueError:
        return None


def _i(v):
    f = _n(v)
    return int(f) if f is not None else None


def _date(v):
    v = (v or "").strip()
    for pat, order in ((r"(\d{4})-(\d\d)-(\d\d)", (1, 2, 3)), (r"(\d{1,2})/(\d{1,2})/(\d{4})", (3, 1, 2))):
        m = re.fullmatch(pat, v)
        if m:
            try:
                return dt.date(int(m[order[0]]), int(m[order[1]]), int(m[order[2]]))
            except ValueError:
                return None
    m = re.search(r"since (\d\d)/(\d\d)/(\d{4})", v)
    if m:
        try:
            return dt.date(int(m[3]), int(m[1]), int(m[2]))
        except ValueError:
            return None
    return None


def _yn(v):
    v = (v or "").strip().upper()
    return True if v in ("Y", "YES", "TRUE", "1") else False if v in ("N", "NO", "FALSE", "0") else None


def _state(v):
    v = (v or "").strip().upper()
    return v if re.fullmatch(r"[A-Z]{2}", v) else None


def _ccn(v):
    v = (v or "").strip()
    return v.zfill(6) if re.fullmatch(r"[0-9A-Za-z]{5,6}", v) else None


def person_norm(name: str) -> str | None:
    """'DEARMAN, CAMERON J' -> normalized 'cameron j dearman' (the order the people index uses)."""
    name = (name or "").strip()
    if "," in name:
        last, _, first = name.partition(",")
        name = f"{first.strip()} {last.strip()}"
    return normalize_name(name) or None


def org_norm(name: str) -> str | None:
    from loader.recalls import core
    c = core(name or "")
    return c[:200] if c and len(c) >= 3 else None


def _rows(path: Path):
    with open(path, encoding="utf-8-sig", errors="replace", newline="") as f:
        yield from csv.DictReader(f)


def _file(url: str, dest: Path, timeout=120, heavy=False, status=print):
    """One named file through the polite fetcher (kept in the raw archive). Returns the Result, or None when deferred/unavailable."""
    r = fetch.download(url, dest, source="cms", timeout=timeout, heavy=heavy, status=status)
    if r.deferred:
        status(f"cms: {dest.name} download deferred to a quieter hour; nothing new this run")
        return None
    if r.path is None or not r.path.exists():
        raise RuntimeError(f"cms: {url} not available")
    return r


def _json(url: str, timeout=300) -> dict:
    r = fetch.get(url, timeout=timeout, crawl=False)
    r.raise_for_status()
    return r.json()


def catalog_url(ds_id: str) -> tuple[str, str]:
    d = _json(CATALOG.format(id=ds_id))
    return d["distribution"][0]["downloadURL"], d.get("modified", "")


def enrollment_urls() -> dict[str, tuple[str, str]]:
    """The newest Hospital Enrollments and Hospital All Owners CSVs from the data.cms.gov catalog."""
    d = _json(ENROLL_CATALOG)
    best: dict[str, tuple[str, str]] = {}
    for x in d["dataset"]:
        t = x.get("title", "")
        key = "hosp_owners" if t.startswith("Hospital All Owners") else "hosp_enrollments" if t.startswith("Hospital Enrollments") else None
        if not key:
            continue
        for dist in x.get("distribution", []):
            u = dist.get("downloadURL") or ""
            m = re.search(r"(\d{4}\.\d\d\.\d\d)", u)
            if dist.get("mediaType") == "text/csv" and m and (key not in best or m[1] > best[key][1]):
                best[key] = (u, m[1])
    return best


# table group -> the files it is built from
GROUPS = {"nh_providers": ("nh_providers",), "nh_penalties": ("nh_penalties",), "nh_deficiencies": ("nh_deficiencies",),
          "hospitals": ("hospitals", "hvbp", "hac", "hrrp", "hosp_enrollments"),
          "owners": ("nh_owners", "hosp_owners", "hosp_enrollments", "hospitals", "nh_providers")}


def sources() -> dict[str, tuple[str, str]]:
    """file -> (url, the date the publisher gives it)."""
    out = {k: catalog_url(ds) for k, ds in DATASETS.items()}
    out.update(enrollment_urls())
    missing = [k for files in GROUPS.values() for k in files if not out.get(k, ("", ""))[1]]
    if missing:
        raise RuntimeError(f"cms: the catalog gives no file or date for {', '.join(sorted(set(missing)))}")
    return out


def held_dates(conn) -> dict[str, str]:
    """file -> the date of the file the database was built from."""
    return {r[0][4:]: r[1] for r in conn.execute("SELECT name, source_date FROM cms.loads WHERE name LIKE 'src:%'").fetchall() if r[1]}


def changed_files(live: dict, held: dict) -> set:
    """Files newer than what is loaded. A catalog showing an older date than we hold is refused."""
    older = sorted(k for k, (_u, d) in live.items() if k in held and d < held[k])
    if older:
        raise RuntimeError(f"cms: the publisher's {', '.join(older)} is older than what is loaded; nothing changed")
    return {k for k, (_u, d) in live.items() if held.get(k) != d}


def groups_for(files: set) -> list[str]:
    return [g for g, need in GROUPS.items() if files & set(need)]


def download(status=print, force=False) -> dict:
    """Fetch the files behind every table that has a newer file. Returns {file: date} of what changed (empty: nothing new)."""
    RAW.mkdir(parents=True, exist_ok=True)
    live = sources()
    with db.connect() as conn:
        conn.execute("SET lock_timeout = '10s'")
        conn.execute(DDL)
        held = held_dates(conn)
    new = set(live) if force else changed_files(live, held)
    for key in sorted({f for g in groups_for(new) for f in GROUPS[g]}):
        url, d = live[key]
        path, meta = RAW / f"{key}.csv", RAW / f"{key}.date"
        if path.exists() and meta.exists() and meta.read_text() == d:
            continue
        r = fetch.download(url, path, source="cms", timeout=900, heavy=key in ("nh_deficiencies", "nh_owners", "hosp_owners"),
                           force=not fetch.FROM_ARCHIVE, status=status)
        if r.deferred:
            status(f"cms: {key} download deferred to a quieter hour; nothing loaded this run")
            return {}
        if r.path is None or not r.path.exists():
            raise RuntimeError(f"cms: {url} not available")
        meta.write_text(d)
        status(f"cms: {key} {d} {path.stat().st_size:,} bytes")
    return {k: live[k][1] for k in new}


# ---------------------------------------------------------------- parsers

def nh_provider_row(r):
    return (_ccn(r.get("CMS Certification Number (CCN)")), _s(r.get("Provider Name")), _s(r.get("Provider Address")), _s(r.get("City/Town"), 100),
            _state(r.get("State")), _s(r.get("ZIP Code"), 10), _s(r.get("Telephone Number"), 20), _s(r.get("County/Parish"), 60),
            _s(r.get("Ownership Type"), 60), _i(r.get("Number of Certified Beds")), _n(r.get("Average Number of Residents per Day")),
            _s(r.get("Provider Type"), 60), _s(r.get("Legal Business Name")), _date(r.get("Date First Approved to Provide Medicare and Medicaid Services")),
            _s(r.get("Chain Name")), _s(r.get("Chain ID"), 20), _i(r.get("Number of Facilities in Chain")),
            _yn(r.get("Continuing Care Retirement Community")), _s(r.get("Special Focus Status"), 40), _yn(r.get("Abuse Icon")),
            _i(r.get("Overall Rating")), _i(r.get("Health Inspection Rating")), _i(r.get("QM Rating")), _i(r.get("Staffing Rating")),
            _n(r.get("Reported RN Staffing Hours per Resident per Day")), _n(r.get("Reported Total Nurse Staffing Hours per Resident per Day")),
            _n(r.get("Total nursing staff turnover")), _n(r.get("Registered Nurse turnover")),
            _i(r.get("Number of administrators who have left the nursing home")), _i(r.get("Number of Fines")),
            _i(r.get("Total Amount of Fines in Dollars")), _i(r.get("Number of Payment Denials")), _i(r.get("Total Number of Penalties")),
            _i(r.get("Number of Citations from Infection Control Inspections")), _yn(r.get("Provider Changed Ownership in Last 12 Months")),
            _n(r.get("Latitude")), _n(r.get("Longitude")), _date(r.get("Processing Date")))


NH_COLS = ("ccn,name,address,city,state,zip,phone,county,ownership_type,beds,avg_residents,provider_type,legal_name,first_approved,chain_name,"
           "chain_id,chain_facilities,ccrc,special_focus,abuse_icon,overall_rating,health_rating,qm_rating,staffing_rating,rn_hours,"
           "total_nurse_hours,nurse_turnover,rn_turnover,admin_departures,fines,fines_total,payment_denials,penalties,infection_citations,"
           "changed_ownership,lat,lon,processed")


def penalty_row(r):
    return (_ccn(r.get("CMS Certification Number (CCN)")), _date(r.get("Penalty Date")), _s(r.get("Penalty Type"), 40), _s(r.get("Fine ID"), 20),
            _i(r.get("Fine Amount")), _date(r.get("Payment Denial Start Date")), _i(r.get("Payment Denial Length in Days")))


def deficiency_row(r):
    return (_ccn(r.get("CMS Certification Number (CCN)")), _date(r.get("Survey Date")), _s(r.get("Survey Type"), 40),
            _s(r.get("Deficiency Category"), 100), _s(r.get("Deficiency Tag Number"), 10), _s(r.get("Deficiency Description"), 400),
            _s(r.get("Scope Severity Code"), 2), _s(r.get("Deficiency Corrected"), 60), _date(r.get("Correction Date")),
            _i(r.get("Inspection Cycle")), _yn(r.get("Standard Deficiency")), _yn(r.get("Complaint Deficiency")),
            _yn(r.get("Infection Control Inspection Deficiency")))


def hospital_row(r):
    return (_ccn(r.get("Facility ID")), _s(r.get("Facility Name")), _s(r.get("Address")), _s(r.get("City/Town"), 100), _state(r.get("State")),
            _s(r.get("ZIP Code"), 10), _s(r.get("County/Parish"), 60), _s(r.get("Telephone Number"), 20), _s(r.get("Hospital Type"), 80),
            _s(r.get("Hospital Ownership"), 80), _yn(r.get("Emergency Services")), _yn(r.get("Meets criteria for birthing friendly designation")),
            _i(r.get("Hospital overall rating")), _i(r.get("Count of MORT Measures Better")), _i(r.get("Count of MORT Measures Worse")),
            _i(r.get("Count of Safety Measures Better")), _i(r.get("Count of Safety Measures Worse")),
            _i(r.get("Count of READM Measures Better")), _i(r.get("Count of READM Measures Worse")))


def owner_nh_row(r):
    ccn = _ccn(r.get("CMS Certification Number (CCN)"))
    name = _s(r.get("Owner Name"))
    if not ccn or not name:
        return None
    person = (r.get("Owner Type") or "").strip().lower() == "individual"
    pct_text = _s(r.get("Ownership Percentage"), 40)
    pct = _n(pct_text) if pct_text and re.fullmatch(r"[\d.]+%?", pct_text) else None
    return (ccn, "person" if person else "org", name, person_norm(name) if person else org_norm(name), _s(r.get("Role played by Owner or Manager in Facility"), 100),
            pct, pct_text, _date(r.get("Association Date")), _s(r.get("Owner Type"), 40))


# ---------------------------------------------------------------- load

NH_PEN_COLS = "ccn,penalty_date,penalty_type,fine_id,amount,denial_start,denial_days"
NH_DEF_COLS = "ccn,survey_date,survey_type,category,tag,description,scope_severity,corrected,correction_date,cycle,standard,complaint,infection_control"
HOSP_COLS = ("ccn,name,address,city,state,zip,county,phone,hospital_type,ownership,emergency,birthing_friendly,overall_rating,mort_better,mort_worse,"
             "safety_better,safety_worse,readm_better,readm_worse,hvbp_year,hvbp_score,hac_year,hac_score,hac_penalty,readm_penalized,"
             "enrollment_id,legal_name,npi,structure,nonprofit,incorporated_state")
HR_COLS = "ccn,measure,discharges,excess_ratio,predicted,expected,readmissions,start_date,end_date"
OWN_COLS = "facility_kind,ccn,facility_name,state,city,owner_kind,name,name_norm,role,pct,pct_text,since,owner_type,flags"


def hospital_rows() -> tuple[list, list]:
    """(cms.hospitals rows, cms.hosp_readmissions rows): the general file with its scores, penalties and legal entity."""
    base = {}
    for r in _rows(RAW / "hospitals.csv"):
        row = hospital_row(r)
        if row[0]:
            base[row[0]] = row
    hvbp, hac, readm, penalized, enroll = {}, {}, [], {}, {}
    for r in _rows(RAW / "hvbp.csv"):
        hvbp[_ccn(r.get("Facility ID"))] = (_i(r.get("Fiscal Year")), _n(r.get("Total Performance Score")))
    for r in _rows(RAW / "hac.csv"):
        hac[_ccn(r.get("Facility ID"))] = (_i(r.get("Fiscal Year")), _n(r.get("Total HAC Score")), _yn(r.get("Payment Reduction")))
    for r in _rows(RAW / "hrrp.csv"):
        ccn, ratio = _ccn(r.get("Facility ID")), _n(r.get("Excess Readmission Ratio"))
        if not ccn:
            continue
        readm.append((ccn, _s(r.get("Measure Name"), 80), _i(r.get("Number of Discharges")), ratio, _n(r.get("Predicted Readmission Rate")),
                      _n(r.get("Expected Readmission Rate")), _i(r.get("Number of Readmissions")), _date(r.get("Start Date")), _date(r.get("End Date"))))
        penalized[ccn] = penalized.get(ccn, 0) + (ratio is not None and ratio > 1)
    for r in _rows(RAW / "hosp_enrollments.csv"):
        ccn = _ccn(r.get("CCN"))
        if ccn and ccn not in enroll and (r.get("PROVIDER TYPE TEXT") or "").upper().startswith("PART A PROVIDER - HOSPITAL"):
            np_flag = r.get("PROPRIETARY NONPROFIT")
            enroll[ccn] = (r.get("ENROLLMENT ID"), _s(r.get("ORGANIZATION NAME")), _s(r.get("NPI"), 12), _s(r.get("ORGANIZATION TYPE STRUCTURE"), 40),
                           None if not np_flag else np_flag == "N", _state(r.get("INCORPORATION STATE")))
    rows = [row + hvbp.get(c, (None, None)) + hac.get(c, (None, None, None)) + (penalized.get(c),) + enroll.get(c, (None,) * 6) for c, row in base.items()]
    return rows, readm


def owner_rows(hospitals: list) -> list:
    """cms.owners rows: nursing home owners, then hospital owners joined to their CCN through the enrollment."""
    cols = HOSP_COLS.split(",")
    at = {c: cols.index(c) for c in ("ccn", "name", "state", "city", "enrollment_id")}
    homes = {}
    for r in _rows(RAW / "nh_providers.csv"):
        p = nh_provider_row(r)
        if p[0]:
            homes[p[0]] = (p[1], p[4], p[3])          # name, state, city
    hosp, by_enroll = {}, {}
    for h in hospitals:
        hosp[h[at["ccn"]]] = (h[at["name"]], h[at["state"]], h[at["city"]])
        if h[at["enrollment_id"]]:
            by_enroll.setdefault(h[at["enrollment_id"]], []).append(h[at["ccn"]])
    rows = []
    for row in (owner_nh_row(r) for r in _rows(RAW / "nh_owners.csv")):
        if row:
            ccn, kind, name, norm, role, pct, pct_text, since, otype = row
            rows.append(("nh", ccn) + homes.get(ccn, (None, None, None)) + (kind, name, norm, role, pct, pct_text, since, otype, None))
    for r in _rows(RAW / "hosp_owners.csv"):
        ccns = by_enroll.get(r.get("ENROLLMENT ID"))
        if not ccns:
            continue
        person = (r.get("TYPE - OWNER") or "").strip().upper() == "I"
        nm = " ".join(x for x in ((r.get("FIRST NAME - OWNER") or "").strip(), (r.get("MIDDLE NAME - OWNER") or "").strip(),
                                  (r.get("LAST NAME - OWNER") or "").strip()) if x) if person else (r.get("ORGANIZATION NAME - OWNER") or "").strip()
        if not nm:
            continue
        pct_text = _s(r.get("PERCENTAGE OWNERSHIP"), 40)
        for ccn in ccns:
            rows.append(("hospital", ccn) + hosp[ccn] + ("person" if person else "org", nm[:300], person_norm(nm) if person else org_norm(nm),
                         _s(r.get("ROLE TEXT - OWNER"), 100), _n(pct_text), pct_text, _date(r.get("ASSOCIATION DATE - OWNER")),
                         _s((r.get("TITLE - OWNER") or r.get("TYPE - OWNER")), 60), None))   # flags: never filled, the page shows owner_type
    return rows


def refuse_old_files(held: dict, groups: list) -> dict:
    """The dates of the local files about to be loaded; raises when one is missing its date or is older than what is loaded."""
    out = {}
    for key in sorted({f for g in groups for f in GROUPS[g]}):
        meta = RAW / f"{key}.date"
        have = meta.read_text() if meta.exists() else ""
        if not have or (not fetch.FROM_ARCHIVE and have < held.get(key, "")):
            raise RuntimeError(f"cms: the {key} file here is from {have or 'an unknown date'}, the database holds {held.get(key)}: run download first")
        out[key] = have
    return out


def load(status=print, groups=None) -> dict:
    """Make the tables of `groups` (default: all) hold what the local files say, writing only the differences.
    Returns {table: (added, removed)}."""
    groups = list(groups if groups is not None else GROUPS)
    out = {}

    def write(conn, table, cols, rows, name=None):
        rows = [r for r in rows if r and r[0] is not None]
        out[table] = db.write_differences(conn, f"cms.{table}", cols.split(","), rows)
        status(f"cms: {table}: {len(rows):,} rows, {out[table][0]:,} added or changed, {out[table][1]:,} removed or replaced")
        if name:
            conn.execute("""INSERT INTO cms.loads (name, rows, source_date, loaded) VALUES (%s, %s, %s, now())
                            ON CONFLICT (name) DO UPDATE SET rows = excluded.rows, source_date = excluded.source_date, loaded = now()""",
                         (name, len(rows), dates[GROUPS[name][0]]))     # the main file's own date (app/freshness compares it)
        conn.commit()

    with db.connect() as conn:
        conn.execute("SET lock_timeout = '10s'")
        conn.execute(DDL)
        conn.execute("SET statement_timeout = 0")
        dates = refuse_old_files(held_dates(conn), groups)
        if "nh_providers" in groups:
            write(conn, "nh_providers", NH_COLS, (nh_provider_row(r) for r in _rows(RAW / "nh_providers.csv")), "nh_providers")
        if "nh_penalties" in groups:
            write(conn, "nh_penalties", NH_PEN_COLS, (penalty_row(r) for r in _rows(RAW / "nh_penalties.csv")), "nh_penalties")
        if "nh_deficiencies" in groups:
            write(conn, "nh_deficiencies", NH_DEF_COLS, (deficiency_row(r) for r in _rows(RAW / "nh_deficiencies.csv")), "nh_deficiencies")
        hospitals = None
        if "hospitals" in groups or "owners" in groups:
            hospitals, readm = hospital_rows()
        if "hospitals" in groups:
            write(conn, "hospitals", HOSP_COLS, hospitals, "hospitals")
            write(conn, "hosp_readmissions", HR_COLS, readm)
        if "owners" in groups:
            write(conn, "owners", OWN_COLS, owner_rows(hospitals), "owners")
        for key, d in dates.items():
            conn.execute("""INSERT INTO cms.loads (name, source_date, loaded) VALUES (%s, %s, now())
                            ON CONFLICT (name) DO UPDATE SET source_date = excluded.source_date, loaded = now()""", (f"src:{key}", d))
        conn.commit()
    return out


def summarize(status=print) -> None:
    """cms.companies: one row per owning organization (normalized name) with its facilities, beds and fines."""
    with db.connect() as conn:
        conn.execute("SET statement_timeout = 0")
        conn.execute("DROP TABLE IF EXISTS cms.companies_new")
        conn.execute("""
            CREATE TABLE cms.companies_new AS
            WITH f AS (SELECT DISTINCT o.name_norm, o.name, o.facility_kind, o.ccn, o.state FROM cms.owners o
                       WHERE o.owner_kind = 'org' AND o.name_norm IS NOT NULL)
            SELECT f.name_norm AS key, (array_agg(f.name ORDER BY length(f.name), f.name))[1] AS name,
                   count(*) FILTER (WHERE f.facility_kind = 'nh')::int AS nursing_homes,
                   count(*) FILTER (WHERE f.facility_kind = 'hospital')::int AS hospitals,
                   coalesce(sum(p.beds), 0)::int AS beds, coalesce(sum(p.fines_total), 0)::bigint AS fines_total,
                   count(DISTINCT f.state)::int AS states
            FROM f LEFT JOIN cms.nh_providers p ON f.facility_kind = 'nh' AND p.ccn = f.ccn GROUP BY f.name_norm""")
        conn.execute("ALTER TABLE cms.companies_new ADD PRIMARY KEY (key)")
        conn.execute("CREATE INDEX ON cms.companies_new (key text_pattern_ops)")
        db.merge_table(conn, "cms.companies", "key")       # never DROP it: a leaderboard reads it, so the drop fails (2026-12-24)
        conn.commit()
        n = conn.execute("SELECT count(*) FROM cms.companies").fetchone()[0]
    status(f"cms: {n:,} owning companies")


def _checked() -> None:
    """A successful look at the catalogs, new data or not."""
    with db.connect() as conn:
        conn.execute("""INSERT INTO cms.loads (name, rows, loaded) VALUES ('check', 0, now())
                        ON CONFLICT (name) DO UPDATE SET loaded = now()""")


def update(status=print, force=False) -> int:
    """The nightly command. 0: rows written, 9: nothing new."""
    lock = db.only_one("cms")
    if lock is None:
        status("cms: another loader is running")
        return 3
    try:
        new = download(status, force=force)
        if not new:
            _checked()
            status("cms: nothing new in the catalogs")
            return 9
        wrote = load(status, groups_for(set(new)))
        if set(wrote) & {"owners", "nh_providers"}:
            summarize(status)
        _checked()
        return 0 if any(a or r for a, r in wrote.values()) else 9
    finally:
        lock.close()


def main(argv=None) -> None:
    args = list(argv if argv is not None else sys.argv[1:])
    # "download load summarize" (the old nightly line) is the same as update
    if not args or "update" in args or {"download", "load"} <= set(args):
        rc = update(force="--force" in args)
        if rc:
            sys.exit(rc)
        return
    if "download" in args:
        download(force="--force" in args)
    if "load" in args:
        load()
    if "summarize" in args:
        summarize()


if __name__ == "__main__":
    main()
