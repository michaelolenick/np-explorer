"""SBIR.gov: every SBIR and STTR award (Small Business Innovation Research and Technology Transfer, all participating agencies, 1983 to now), from the
official bulk file at https://data.www.sbir.gov/mod_awarddatapublic_no_abstract/award_data_no_abstract.csv (SBIR.gov award data, U.S. Small Business
Administration; U.S. government data, no restriction). Owner request 2026-12-17.

Loaded: company, agency and branch (Army, Navy, Air Force, ...), phase, program, award year, amount, contract number, topic, solicitation, company
address (city, state, ZIP; the street is kept only to match records, never shown for sole proprietors), UEI, DUNS, ownership flags, employees, website.
NOT stored: contact and principal investigator names, telephone numbers and e-mail addresses.

Raw file in /bulk/sbir. Schema sbir: awards (one row per award), firms (rolled up per UEI, or per normalized name and state where there is no UEI),
agency_year (award counts and totals per agency, branch and year), loads.

Usage: python -m loader.sbir [download] [load] [summarize] [--if-changed]
Refresh: nightly check of the file's Last-Modified (SBIR.gov updates it about weekly); a changed file is re-read (a minute or two).
"""
from __future__ import annotations

import csv
import datetime as dt
import hashlib
import re
import subprocess
import sys
from pathlib import Path

from loader import db

RAW = Path("/bulk/sbir")
URL = "https://data.www.sbir.gov/mod_awarddatapublic_no_abstract/award_data_no_abstract.csv"
FILE = RAW / "award_data_no_abstract.csv"
UA = "Mozilla/5.0 (X11; Linux x86_64) furp.org research"
SOURCE_URL = "https://www.sbir.gov/data-resources"
csv.field_size_limit(10_000_000)

STATES = {"alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR", "california": "CA", "colorado": "CO", "connecticut": "CT", "delaware": "DE",
          "district of columbia": "DC", "florida": "FL", "georgia": "GA", "hawaii": "HI", "idaho": "ID", "illinois": "IL", "indiana": "IN", "iowa": "IA",
          "kansas": "KS", "kentucky": "KY", "louisiana": "LA", "maine": "ME", "maryland": "MD", "massachusetts": "MA", "michigan": "MI", "minnesota": "MN",
          "mississippi": "MS", "missouri": "MO", "montana": "MT", "nebraska": "NE", "nevada": "NV", "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM",
          "new york": "NY", "north carolina": "NC", "north dakota": "ND", "ohio": "OH", "oklahoma": "OK", "oregon": "OR", "pennsylvania": "PA",
          "rhode island": "RI", "south carolina": "SC", "south dakota": "SD", "tennessee": "TN", "texas": "TX", "utah": "UT", "vermont": "VT", "virginia": "VA",
          "washington": "WA", "west virginia": "WV", "wisconsin": "WI", "wyoming": "WY", "puerto rico": "PR", "guam": "GU", "virgin islands": "VI",
          "american samoa": "AS", "northern mariana islands": "MP"}

DDL = """
CREATE SCHEMA IF NOT EXISTS sbir;
CREATE TABLE IF NOT EXISTS sbir.awards (
    aid text PRIMARY KEY, fkey text, company text, name_norm text, title text, agency text, branch text, phase text, program text, tracking text,
    contract text, award_date date, end_date date, solicitation text, sol_year smallint, topic text, year smallint, amount numeric(14,2), uei text, duns text,
    hubzone boolean, disadvantaged boolean, woman boolean, employees integer, website text, street text, city text, state text, zip text);
CREATE INDEX IF NOT EXISTS sbir_aw_fkey ON sbir.awards (fkey);
CREATE INDEX IF NOT EXISTS sbir_aw_uei ON sbir.awards (uei) WHERE uei IS NOT NULL;
CREATE INDEX IF NOT EXISTS sbir_aw_agency ON sbir.awards (agency, year);
CREATE INDEX IF NOT EXISTS sbir_aw_year ON sbir.awards (year);
CREATE INDEX IF NOT EXISTS sbir_aw_state ON sbir.awards (state);
CREATE TABLE IF NOT EXISTS sbir.firms (
    fkey text PRIMARY KEY, name text, name_norm text, uei text, duns text, state text, city text, zip text, street text, awards integer, phase1 integer, phase2 integer,
    total numeric(16,2), total_p1 numeric(16,2), total_p2 numeric(16,2), total_3y numeric(16,2), first_year smallint, last_year smallint, agencies text, top_agency text,
    employees integer, website text, hubzone boolean, disadvantaged boolean, woman boolean, sole boolean DEFAULT false);
CREATE INDEX IF NOT EXISTS sbir_f_name ON sbir.firms (name_norm);
CREATE INDEX IF NOT EXISTS sbir_f_uei ON sbir.firms (uei) WHERE uei IS NOT NULL;
CREATE INDEX IF NOT EXISTS sbir_f_state ON sbir.firms (state);
CREATE TABLE IF NOT EXISTS sbir.agency_year (agency text, branch text, year smallint, awards integer, total numeric(16,2));
CREATE TABLE IF NOT EXISTS sbir.loads (name text PRIMARY KEY, rows integer, source_date text, loaded timestamptz);
"""


def org_norm(name):
    from loader.recalls import core
    c = core(name or "")
    return c[:200] if c and len(c) >= 3 else None


def _s(v, n=300):
    v = re.sub(r"\s+", " ", (v or "").strip())
    if v.upper() == "NA":
        v = ""
    return v[:n] or None


def _d(v):
    for f in ("%Y-%m-%d", "%m/%d/%Y"):
        try:
            return dt.datetime.strptime((v or "").strip(), f).date()
        except ValueError:
            pass
    return None


def _yn(v):
    v = (v or "").strip().upper()
    return True if v == "Y" else False if v == "N" else None


def _amount(v):
    v = re.sub(r"[^0-9.\-]", "", v or "")
    try:
        return float(v)
    except ValueError:
        return None


def _state(v):
    v = (v or "").strip()
    if re.fullmatch(r"[A-Za-z]{2}", v):
        return v.upper()
    return STATES.get(v.lower())


def _uei(v):
    v = (v or "").strip().upper()
    return v if re.fullmatch(r"[A-Z0-9]{12}", v) else None


def _head():
    out = subprocess.run(["curl", "-sIL", "-A", UA, URL], capture_output=True, text=True, timeout=180).stdout
    m = re.findall(r"(?im)^last-modified:\s*(.+?)\s*$", out)
    return m[-1] if m else ""


def download(status=print, force=False) -> bool:
    RAW.mkdir(parents=True, exist_ok=True)
    stamp = RAW / "award_data_no_abstract.stamp"
    lm = _head()
    if not force and FILE.exists() and stamp.exists() and lm and stamp.read_text() == lm:
        return False
    tmp = FILE.with_suffix(".part")
    subprocess.run(["curl", "-sSL", "--fail", "-A", UA, "-o", str(tmp), URL], check=True, timeout=3600)
    tmp.rename(FILE)
    stamp.write_text(lm)
    status(f"sbir: downloaded ({lm}) {FILE.stat().st_size / 1e6:.0f} MB")
    return True


def rows(path=None):
    """Award rows from the CSV. Contact, principal investigator and research institution columns are never read."""
    with open(path or FILE, newline="", encoding="utf-8-sig", errors="replace") as f:
        r = csv.reader(f)
        h = {k.strip(): i for i, k in enumerate(next(r))}

        def g(row, k):
            i = h.get(k)
            return row[i] if i is not None and i < len(row) else ""
        for row in r:
            company = _s(g(row, "Company"), 300)
            if not company:
                continue
            phase = _s(g(row, "Phase"), 20)
            year = g(row, "Award Year").strip()
            amt = _amount(g(row, "Award Amount"))
            title = _s(g(row, "Award Title"), 500)
            tracking = _s(g(row, "Agency Tracking Number"), 80)
            contract = _s(g(row, "Contract"), 80)
            agency = _s(g(row, "Agency"), 120)
            aid = hashlib.md5("|".join(str(x) for x in (company, agency, tracking, contract, phase, year, amt, title)).encode()).hexdigest()[:16]
            emp = g(row, "Number Employees").strip()
            yield (aid, company, org_norm(company), title, agency, _s(g(row, "Branch"), 150), phase, _s(g(row, "Program"), 10), tracking, contract,
                   _d(g(row, "Proposal Award Date")), _d(g(row, "Contract End Date")), _s(g(row, "Solicitation Number"), 80),
                   int(g(row, "Solicitation Year")) if g(row, "Solicitation Year").strip().isdigit() else None, _s(g(row, "Topic Code"), 40),
                   int(year) if year.isdigit() else None, amt, _uei(g(row, "UEI")), _s(g(row, "Duns"), 12), _yn(g(row, "HUBZone Owned")),
                   _yn(g(row, "Socially and Economically Disadvantaged")), _yn(g(row, "Woman Owned")), int(emp) if emp.isdigit() else None,
                   _s(g(row, "Company Website"), 200), _s(g(row, "Address1"), 200), _s(g(row, "City"), 80), _state(g(row, "State")),
                   re.sub(r"[^0-9]", "", g(row, "Zip"))[:5] or None)


COLS = ("aid,company,name_norm,title,agency,branch,phase,program,tracking,contract,award_date,end_date,solicitation,sol_year,topic,year,amount,uei,duns,"
        "hubzone,disadvantaged,woman,employees,website,street,city,state,zip")


def load(status=print) -> None:
    with db.connect() as conn:
        conn.execute(DDL)
        conn.execute("SET statement_timeout = 0")
        conn.commit()
        conn.execute("DROP TABLE IF EXISTS sbir.stage")
        conn.execute("CREATE UNLOGGED TABLE sbir.stage (LIKE sbir.awards INCLUDING DEFAULTS)")
        conn.execute("ALTER TABLE sbir.stage DROP COLUMN fkey")
        conn.commit()
        n = 0
        with conn.cursor() as cur, cur.copy(f"COPY sbir.stage ({COLS}) FROM STDIN") as cp:
            for row in rows():
                cp.write_row(row)
                n += 1
        conn.commit()
        conn.execute("DROP TABLE IF EXISTS sbir.awards_new")
        conn.execute("CREATE TABLE sbir.awards_new (LIKE sbir.awards INCLUDING DEFAULTS)")
        conn.execute(f"INSERT INTO sbir.awards_new ({COLS}) SELECT DISTINCT ON (aid) {COLS} FROM sbir.stage ORDER BY aid")
        # one key per company: its UEI; a row without a UEI takes the UEI of the one company with the same normalized name and state
        conn.execute("""CREATE TEMP TABLE nm AS SELECT name_norm, state, min(uei) AS uei FROM sbir.awards_new WHERE uei IS NOT NULL AND name_norm IS NOT NULL
                        GROUP BY 1, 2 HAVING count(DISTINCT uei) = 1""")
        conn.execute("CREATE INDEX ON nm (name_norm, state)")
        conn.execute("""UPDATE sbir.awards_new a SET fkey = coalesce(a.uei, n.uei) FROM nm n WHERE a.name_norm = n.name_norm AND a.state IS NOT DISTINCT FROM n.state""")
        conn.execute("UPDATE sbir.awards_new SET fkey = coalesce(fkey, uei, 'n:' || coalesce(name_norm, lower(company)) || '|' || coalesce(state, ''))")
        conn.execute("DROP TABLE sbir.stage")
        n_final = conn.execute("SELECT count(*) FROM sbir.awards_new").fetchone()[0]
        stamp = (RAW / "award_data_no_abstract.stamp").read_text() if (RAW / "award_data_no_abstract.stamp").exists() else ""
        conn.execute("""INSERT INTO sbir.loads (name, rows, source_date, loaded) VALUES ('awards', %s, %s, now())
                        ON CONFLICT (name) DO UPDATE SET rows = excluded.rows, source_date = excluded.source_date, loaded = now()""", (n_final, stamp))
        conn.commit()
        db.swap_table(conn, "sbir.awards")
        conn.commit()
    status(f"sbir: {n:,} rows read, {n_final:,} awards")


def summarize(status=print) -> None:
    with db.connect() as conn:
        conn.execute("SET statement_timeout = 0")
        conn.execute("DROP TABLE IF EXISTS sbir.firms_new")
        conn.execute("CREATE TABLE sbir.firms_new (LIKE sbir.firms INCLUDING DEFAULTS)")
        conn.execute("""
            INSERT INTO sbir.firms_new (fkey, name, name_norm, uei, duns, state, city, zip, street, awards, phase1, phase2, total, total_p1, total_p2, total_3y,
                                        first_year, last_year, agencies, top_agency, employees, website, hubzone, disadvantaged, woman)
            SELECT fkey, (array_agg(company ORDER BY year DESC NULLS LAST, aid))[1], max(name_norm), max(uei), max(duns),
                   (array_agg(state ORDER BY year DESC NULLS LAST, aid))[1], (array_agg(city ORDER BY year DESC NULLS LAST, aid))[1],
                   (array_agg(zip ORDER BY year DESC NULLS LAST, aid))[1], (array_agg(street ORDER BY year DESC NULLS LAST, aid))[1],
                   count(*), 0, 0,
                   coalesce(sum(amount), 0), coalesce(sum(amount) FILTER (WHERE phase = 'Phase I'), 0), coalesce(sum(amount) FILTER (WHERE phase = 'Phase II'), 0),
                   coalesce(sum(amount) FILTER (WHERE year >= extract(year FROM current_date) - 2), 0), min(year), max(year),
                   string_agg(DISTINCT agency, '; '), mode() WITHIN GROUP (ORDER BY agency),
                   (array_agg(employees ORDER BY year DESC NULLS LAST, aid) FILTER (WHERE employees IS NOT NULL))[1],
                   (array_agg(website ORDER BY year DESC NULLS LAST, aid) FILTER (WHERE website IS NOT NULL))[1],
                   bool_or(hubzone), bool_or(disadvantaged), bool_or(woman)
            FROM sbir.awards GROUP BY fkey""")
        # phase counts: Phase I rows are exactly 'Phase I'
        conn.execute("""UPDATE sbir.firms_new f SET phase1 = c.p1, phase2 = c.p2
                        FROM (SELECT fkey, count(*) FILTER (WHERE phase = 'Phase I') p1, count(*) FILTER (WHERE phase = 'Phase II') p2 FROM sbir.awards GROUP BY fkey) c
                        WHERE c.fkey = f.fkey""")
        conn.commit()
        db.swap_table(conn, "sbir.firms")
        conn.commit()
        conn.execute("DROP TABLE IF EXISTS sbir.agency_year_new")
        conn.execute("CREATE TABLE sbir.agency_year_new (LIKE sbir.agency_year INCLUDING DEFAULTS)")
        conn.execute("""INSERT INTO sbir.agency_year_new SELECT agency, coalesce(branch, ''), year, count(*), coalesce(sum(amount), 0) FROM sbir.awards
                        WHERE year IS NOT NULL GROUP BY 1, 2, 3""")
        conn.commit()
        db.swap_table(conn, "sbir.agency_year")
        conn.commit()
        n = conn.execute("SELECT count(*) FROM sbir.firms").fetchone()[0]
    status(f"sbir: {n:,} firms")


def main(argv=None) -> None:
    args = list(argv if argv is not None else sys.argv[1:]) or ["download", "load", "summarize"]
    if "download" in args:
        got = download(force="--force" in args)
        if "--if-changed" in args and not got:
            print("sbir: file unchanged")
            sys.exit(1)
    if "load" in args:
        load()
    if "summarize" in args:
        summarize()


if __name__ == "__main__":
    main()
