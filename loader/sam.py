"""SAM.gov entity registrations: every organization registered to do business with the U.S. government (legal name, UEI, CAGE code, address, registration
status and dates, business types, NAICS codes), from the public monthly entity extract (SAM_PUBLIC_UTF-8_MONTHLY_V2_*.ZIP) that SAM.gov publishes without a key at
https://sam.gov/data-services/Entity%20Registration/Public%20V2 (FOIA-public registration data of the U.S. General Services Administration; owner request 2026-12-17).

Loaded: UEI, CAGE, registration status (active or expired), purpose, initial registration, activation, last update and expiration dates, legal name, DBA name,
physical address (city, state, ZIP, country; the street only for entities that are not sole proprietorships), start date, website, entity structure, state and
country of incorporation, business type codes, primary NAICS and all NAICS codes. NOT stored: points of contact (names, telephone numbers, e-mail addresses),
mailing addresses, bank and financial information (not in the public extract anyway).

Raw zip in /bulk/sam. Schema sam: entities (one row per UEI), fed_totals (federal prime awards per UEI from USAspending, built by summarize), loads.

Usage: python -m loader.sam [download] [load] [summarize] [--if-changed]
Refresh: nightly check of the public file listing; a new monthly file (first Sunday of the month) is downloaded and loaded (about 10 minutes).
"""
from __future__ import annotations

import datetime as dt
import json
import re
import sys
import urllib.parse
import zipfile
from pathlib import Path

from loader import db, fetch

RAW = Path("/bulk/sam")
LIST = "https://sam.gov/api/prod/fileextractservices/v1/api/listfiles?domain=Entity%20Registration%2FPublic%20V2&privacy=Public"
DL = "https://sam.gov/api/prod/fileextractservices/v1/api/download/Entity%20Registration/Public%20V2/{name}?privacy=Public"
SOURCE_URL = "https://sam.gov/data-services/Entity%20Registration/Public%20V2"
RECORD_URL = "https://sam.gov/entity/{uei}/coreData"
STATUS = {"A": "Active", "E": "Expired"}
PURPOSE = {"Z1": "Federal assistance awards only", "Z2": "All awards", "Z3": "Registered to bid? (see SAM.gov)", "Z4": "Intragovernmental transactions only", "Z5": "Federal assistance and intragovernmental"}
STRUCTURE = {"2L": "Corporate entity (not tax exempt)", "8H": "Corporate entity (tax exempt)", "2K": "Partnership or limited liability partnership", "2J": "Sole proprietorship",
             "2A": "U.S. government entity", "ZZ": "Other", "X6": "International organization"}
BUSINESS = {"2X": "For profit organization", "A8": "Non-profit organization", "2U": "Other not for profit organization", "F": "Business or organization", "MF": "Manufacturer of goods",
            "A2": "Woman owned business", "8W": "Woman owned small business", "8E": "Economically disadvantaged woman owned small business",
            "8C": "Joint venture woman owned small business", "8D": "Joint venture economically disadvantaged woman owned small business",
            "23": "Minority owned business", "27": "Self certified small disadvantaged business", "1D": "SBA certified small disadvantaged business",
            "A5": "Veteran owned business", "QF": "Service disabled veteran owned business", "OY": "Black American owned", "PI": "Hispanic American owned",
            "NB": "Native American owned", "FR": "Asian-Pacific American owned", "QZ": "Subcontinent Asian American owned",
            "A9": "SBA certification A9 (see SAM.gov)", "A0": "SBA certification A0 (see SAM.gov)",
            "A6": "SBA certified 8(a) program participant", "JT": "SBA certified 8(a) joint venture", "XX": "SBA certified HUBZone firm",
            "XS": "Subchapter S corporation", "LJ": "Limited liability company", "HK": "Community development corporation owned firm",
            "HQ": "DOT certified disadvantaged business enterprise", "M8": "Educational institution", "2F": "U.S. state government", "12": "U.S. local government",
            "3I": "Tribal government", "2R": "U.S. federal government entity"}

DDL = """
CREATE SCHEMA IF NOT EXISTS sam;
CREATE TABLE IF NOT EXISTS sam.entities (
    uei text PRIMARY KEY, cage text, status text, purpose text, initial_reg date, expires date, updated date, activated date, name text, name_norm text, dba text,
    street text, city text, state text, zip text, country text, started date, url text, structure text, inc_state text, inc_country text, biz_types text,
    naics text, naics_all text, sole boolean);
CREATE INDEX IF NOT EXISTS sam_e_name ON sam.entities (name_norm);
CREATE INDEX IF NOT EXISTS sam_e_cage ON sam.entities (cage) WHERE cage IS NOT NULL;
CREATE INDEX IF NOT EXISTS sam_e_state ON sam.entities (state, status);
CREATE INDEX IF NOT EXISTS sam_e_naics ON sam.entities (naics);
CREATE TABLE IF NOT EXISTS sam.fed_totals (uei text PRIMARY KEY, total numeric(18,2), n_awards integer, first_fy smallint, last_fy smallint, total_3y numeric(18,2));
CREATE INDEX IF NOT EXISTS sam_ft_total ON sam.fed_totals (total DESC);
CREATE TABLE IF NOT EXISTS sam.loads (name text PRIMARY KEY, rows integer, source_date text, loaded timestamptz);
"""


def org_norm(name):
    from loader.recalls import core
    c = core(name or "")
    return c[:200] if c and len(c) >= 3 else None


def _d(v):
    v = (v or "").strip()
    try:
        return dt.datetime.strptime(v, "%Y%m%d").date() if re.fullmatch(r"\d{8}", v) else None
    except ValueError:
        return None


def _s(v, n=300):
    v = re.sub(r"\s+", " ", (v or "").strip())
    return v[:n] or None


def latest(status=print) -> str | None:
    """Newest monthly UTF-8 extract on SAM.gov's public file listing (no key). The listing is kept in the raw archive too."""
    r = fetch.download(LIST, RAW / "listfiles.json", source="sam", status=status)
    if r.path is None or not r.path.exists():
        return None
    items = json.loads(r.path.read_text())["_embedded"]["customS3ObjectSummaryList"]
    names = sorted(i["displayKey"] for i in items if re.fullmatch(r"SAM_PUBLIC_UTF-8_MONTHLY_V2_\d{8}\.ZIP", i["displayKey"]))
    return names[-1] if names else None


def download(status=print, force=False) -> bool:
    RAW.mkdir(parents=True, exist_ok=True)
    RAW.mkdir(parents=True, exist_ok=True)
    name = latest(status)
    if not name:
        raise RuntimeError("sam: no extract in the SAM.gov listing")
    dat = RAW / name.replace(".ZIP", ".dat")
    if dat.exists() and not force:
        return False
    z = RAW / name
    r = fetch.download(DL.format(name=urllib.parse.quote(name)), z, source="sam", heavy=True, name=name, status=status)
    if r.deferred:
        status("sam: download deferred to a quieter hour; nothing new this run")
        return False
    if r.path is None or not r.path.exists():
        status("sam: no file available; nothing new this run")
        return False
    with zipfile.ZipFile(z) as outer:
        inner = outer.namelist()[0]
        outer.extract(inner, RAW / "tmp")
    inner_path = RAW / "tmp" / inner
    # the public extract is a zip inside the zip
    if zipfile.is_zipfile(inner_path):
        with zipfile.ZipFile(inner_path) as zi:
            n0 = zi.namelist()[0]
            with zi.open(n0) as src, open(dat, "wb") as out:
                while chunk := src.read(1 << 22):
                    out.write(chunk)
    else:
        inner_path.rename(dat)
    for p in (RAW / "tmp").glob("*"):
        p.unlink()
    z.unlink()
    for old in RAW.glob("SAM_PUBLIC_UTF-8_MONTHLY_V2_*.dat"):
        if old != dat:
            old.unlink()
    status(f"sam: downloaded {name}")
    return True


def newest_dat():
    f = sorted(RAW.glob("SAM_PUBLIC_UTF-8_MONTHLY_V2_*.dat"))
    return f[-1] if f else None


def rows(path):
    with open(path, encoding="utf-8", errors="replace") as f:
        for i, line in enumerate(f):
            p = line.rstrip("\n").split("|")
            if len(p) < 40 or not re.fullmatch(r"[A-Z0-9]{12}", p[0].strip()):
                continue
            g = lambda i: p[i - 1].strip() if i <= len(p) else ""   # noqa: E731  (1-based column numbers as in the SAM extract layout)
            structure = _s(g(28), 4)
            sole = structure == "2J"
            name = _s(g(12), 300)
            if not name:
                continue
            state = g(19).upper()
            # column 118 carries the SBA certifications (A6 8(a) with its exit date, XX HUBZone, JT 8(a) joint venture): their two-letter codes join the business types
            sba = [x.strip()[:2] for x in g(118).split("~") if len(x.strip()) >= 2]
            btypes = "~".join([x for x in g(32).split("~") if x] + [x for x in sba if x not in g(32).split("~")])
            yield (g(1), _s(g(4), 8), _s(g(6), 3), _s(g(7), 10), _d(g(8)), _d(g(9)), _d(g(10)), _d(g(11)), name, org_norm(name), _s(g(13), 300),
                   None if sole else _s(", ".join(x for x in (g(16), g(17)) if x), 200), _s(g(18), 80), state if re.fullmatch(r"[A-Z]{2}", state) else None,
                   None if sole else (re.sub(r"[^0-9]", "", g(20))[:5] or None), _s(g(22), 3), _d(g(25)), _s(g(27), 200), structure,
                   _s(g(29), 3), _s(g(30), 3), _s(btypes, 400), _s(g(33), 8), _s(g(35), 2000), sole)


COLS = ("uei,cage,status,purpose,initial_reg,expires,updated,activated,name,name_norm,dba,street,city,state,zip,country,started,url,structure,inc_state,inc_country,"
        "biz_types,naics,naics_all,sole")


def load(status=print) -> None:
    path = newest_dat()
    if not path:
        raise RuntimeError("sam: no extract downloaded")
    with db.connect() as conn:
        conn.execute(DDL)
        conn.execute("SET statement_timeout = 0")
        conn.commit()
        conn.execute("DROP TABLE IF EXISTS sam.entities_new")
        conn.execute("CREATE TABLE sam.entities_new (LIKE sam.entities INCLUDING DEFAULTS)")
        conn.commit()
        n = 0
        seen = set()
        with conn.cursor() as cur, cur.copy(f"COPY sam.entities_new ({COLS}) FROM STDIN") as cp:
            for row in rows(path):
                if row[0] in seen:
                    continue
                seen.add(row[0])
                cp.write_row(row)
                n += 1
        conn.execute("""INSERT INTO sam.loads (name, rows, source_date, loaded) VALUES ('entities', %s, %s, now())
                        ON CONFLICT (name) DO UPDATE SET rows = excluded.rows, source_date = excluded.source_date, loaded = now()""", (n, path.stem[-8:]))
        conn.commit()
        db.swap_table(conn, "sam.entities")
        conn.commit()
    status(f"sam: {n:,} entities from {path.name}")


def summarize(status=print) -> None:
    """Federal prime awards per UEI (USAspending, usa_awards): one pass, only for UEIs registered in SAM."""
    with db.connect() as conn:
        conn.execute("SET statement_timeout = 0")
        conn.execute("SET work_mem = '512MB'")
        conn.execute("DROP TABLE IF EXISTS sam.fed_totals_new")
        conn.execute("CREATE TABLE sam.fed_totals_new (LIKE sam.fed_totals INCLUDING DEFAULTS)")
        conn.execute("""INSERT INTO sam.fed_totals_new
                        SELECT recipient_uei, sum(obligation), count(*)::int, min(fiscal_year), max(fiscal_year),
                               coalesce(sum(obligation) FILTER (WHERE fiscal_year >= extract(year FROM current_date + interval '3 months')::int - 2), 0)
                        FROM usa_awards WHERE recipient_uei IS NOT NULL GROUP BY recipient_uei""")
        conn.commit()
        db.swap_table(conn, "sam.fed_totals")
        conn.commit()
        n = conn.execute("SELECT count(*) FROM sam.fed_totals").fetchone()[0]
    status(f"sam: federal totals for {n:,} UEIs")


def main(argv=None) -> None:
    args = list(argv if argv is not None else sys.argv[1:]) or ["download", "load", "summarize"]
    if "download" in args:
        got = download(force="--force" in args)
        if "--if-changed" in args and not got:
            print("sam: file unchanged")
            sys.exit(9)          # nothing new: not a failure (scripts/nightly.sh)
    if "load" in args:
        load()
    if "summarize" in args:
        summarize()


if __name__ == "__main__":
    main()
