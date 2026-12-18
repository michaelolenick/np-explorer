"""FDIC BankFind: insured institutions, branches, quarterly financials, failures and branch deposits (Summary of
Deposits), from the FDIC's official public API (https://api.fdic.gov/banks/, no key; documentation at
https://api.fdic.gov/banks/docs/; owner, 2026-12-16 data queue #2).

Schema fdic (amounts in thousands of dollars, as the FDIC reports them):
  institutions  one row per FDIC certificate: name, address, regulator, holding company, LEI, latest assets, deposits,
                equity, income, ratios, offices; active or closed
  locations     branches and offices (UNINUM)
  financials    quarterly Call Report highlights per certificate (1984 on): assets, deposits, equity, net income, ROA, ROE,
                employees, loans, noncurrent loan ratio, capital ratio, margin, efficiency
  failures      every FDIC-insured failure and assistance transaction since 1934, with the cost to the insurance fund
  sod           Summary of Deposits: deposits by branch, the latest years
  state of the load in fdic.loads

Refresh: the FDIC updates institutions and locations after each quarter's Call Reports (index dates in the API metadata) and
failures when a bank fails; this loader reloads institutions, locations and failures weekly and financials and the
Summary of Deposits when the API's index changes (checked weekly).

Usage: .venv/bin/python -m loader.fdic [load] [summarize]
"""

from __future__ import annotations

import datetime as dt
import json
import re
import sys
import tempfile
import time

from loader import db, fetch, rawarchive

API = "https://api.fdic.gov/banks/"
SOURCE = "fdic"
PAGE = 10000
GAP = 1.0                      # seconds between requests: polite, the API is public and free

DDL = """
CREATE SCHEMA IF NOT EXISTS fdic;
CREATE TABLE IF NOT EXISTS fdic.institutions (
    cert integer PRIMARY KEY, name text, name_core text, address text, city text, state text, zip text, county text,
    stcnty text, active boolean, inactive_since date, estab date, insured date, charter text, reg_agent text, bank_class text,
    holding_company text, hc_rssd text, fed_rssd text, lei text, web text, lat double precision, lon double precision,
    asset bigint, deposits bigint, equity bigint, net_income bigint, roa numeric, roe numeric, offices integer,
    repdte date, updated date);
CREATE INDEX IF NOT EXISTS fdic_inst_core ON fdic.institutions (name_core text_pattern_ops);
CREATE INDEX IF NOT EXISTS fdic_inst_state ON fdic.institutions (state, asset DESC);
CREATE INDEX IF NOT EXISTS fdic_inst_lei ON fdic.institutions (lei) WHERE lei IS NOT NULL;
CREATE INDEX IF NOT EXISTS fdic_inst_hc ON fdic.institutions (hc_rssd) WHERE hc_rssd IS NOT NULL;
CREATE TABLE IF NOT EXISTS fdic.locations (
    uninum integer PRIMARY KEY, cert integer, name text, office_name text, address text, city text, state text, zip text,
    county text, stcnty text, lat double precision, lon double precision, main_office boolean, service_type text,
    estab date, acquired date, cbsa text);
CREATE INDEX IF NOT EXISTS fdic_loc_cert ON fdic.locations (cert);
CREATE INDEX IF NOT EXISTS fdic_loc_stcnty ON fdic.locations (stcnty);
CREATE TABLE IF NOT EXISTS fdic.financials (
    cert integer NOT NULL, repdte date NOT NULL, asset bigint, deposits bigint, equity bigint, net_income bigint, roa numeric,
    roe numeric, employees integer, loans bigint, noncurrent_ratio numeric, capital_ratio numeric, margin numeric,
    efficiency numeric, PRIMARY KEY (cert, repdte));
CREATE TABLE IF NOT EXISTS fdic.failures (
    id integer PRIMARY KEY, cert integer, name text, name_core text, city text, state text, faildate date, deposits bigint,
    assets bigint, cost bigint, resolution text, insurer text, fund text, acquirer text, acquirer_city text, acquirer_state text,
    charter_class text, comments text);
CREATE INDEX IF NOT EXISTS fdic_fail_cert ON fdic.failures (cert);
CREATE TABLE IF NOT EXISTS fdic.sod (
    year smallint NOT NULL, uninum integer NOT NULL, cert integer, name text, office_name text, address text, city text,
    state text, zip text, county text, stcnty text, deposits bigint, main_office boolean, lat double precision,
    lon double precision, PRIMARY KEY (year, uninum));
CREATE INDEX IF NOT EXISTS fdic_sod_cert ON fdic.sod (cert, year);
CREATE TABLE IF NOT EXISTS fdic.enforcement (
    id serial PRIMARY KEY, title text, issued date, terminated date, respondents text[], cmp_total bigint, restitution_total bigint,
    bank_name text, bank_city text, bank_state text, cert integer, category text, action_type text, docket text, file_name text, file_url text);
CREATE INDEX IF NOT EXISTS fdic_enf_cert ON fdic.enforcement (cert);
CREATE INDEX IF NOT EXISTS fdic_enf_issued ON fdic.enforcement (issued DESC);
CREATE TABLE IF NOT EXISTS fdic.loads (name text PRIMARY KEY, rows integer, api_index text, loaded timestamptz);
"""


def _get(endpoint: str, **params) -> dict:
    """One page of the FDIC API through loader.fetch (declared User-Agent, host pacing, retries). Each page is the source file:
    it is kept in the raw archive as served (fdic_<endpoint>_<filter>_<offset>.json); with --from-archive it is read back."""
    name = "fdic_" + re.sub(r"[^A-Za-z0-9]+", "-", f"{endpoint}_{params.get('filters') or 'all'}_{params.get('offset', 0)}").strip("-") + ".json"
    if fetch.FROM_ARCHIVE:
        with tempfile.TemporaryDirectory() as td:
            try:
                return json.loads(rawarchive.restore(SOURCE, td + "/" + name, name=name, date=fetch.FROM_ARCHIVE).read_bytes())
            except rawarchive.NotArchived:
                return {"data": [], "meta": {}, "totals": {}}
    url = API + endpoint
    last = None
    for attempt in range(3):
        try:
            r = fetch.get(url, params=params, timeout=120, crawl=False)      # documented public API: robots does not apply
            r.raise_for_status()
            d = r.json()
            fetch.archive_bytes(SOURCE, name, r.content, url=r.url)
            return d
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"fdic {endpoint}: {last}")


def pages(endpoint: str, fields: str, filters: str = "", sort: str = "CERT"):
    """Every record of an endpoint, in order, 10,000 at a time."""
    offset = 0
    while True:
        d = _get(endpoint, fields=fields, filters=filters, sort_by=sort, sort_order="ASC", limit=PAGE, offset=offset, format="json")
        rows = [x["data"] for x in d.get("data", [])]
        yield d.get("meta", {}).get("index", {}).get("name"), d.get("totals", {}).get("count"), rows
        if len(rows) < PAGE:
            return
        offset += PAGE
        time.sleep(GAP)


def _n(v):
    try:
        return None if v is None or v == "" else int(float(v))
    except (TypeError, ValueError):
        return None


def _f(v):
    try:
        return None if v is None or v == "" else float(v)
    except (TypeError, ValueError):
        return None


def _s(v, n=200):
    v = ("" if v is None else str(v)).strip()
    return v[:n] or None


def _date(v):
    """FDIC dates: MM/DD/YYYY, YYYYMMDD or YYYY-MM-DD; 0 or blank is none."""
    v = ("" if v is None else str(v)).strip()
    for pat, order in ((r"(\d{1,2})/(\d{1,2})/(\d{4})", (3, 1, 2)), (r"(\d{4})(\d\d)(\d\d)", (1, 2, 3)), (r"(\d{4})-(\d\d)-(\d\d)", (1, 2, 3))):
        m = re.fullmatch(pat, v)
        if m:
            try:
                return dt.date(int(m[order[0]]), int(m[order[1]]), int(m[order[2]]))
            except ValueError:
                return None
    return None


def _core(name):
    from loader.recalls import core
    return core(name)[:200] if name else None


def _state(v):
    v = (v or "").strip().upper()
    return v if re.fullmatch(r"[A-Z]{2}", v) else None


def _bool(v):
    return None if v is None or v == "" else str(v) in ("1", "Y", "true", "True")


INST_FIELDS = ("CERT,NAME,ADDRESS,CITY,STALP,ZIP,COUNTY,STCNTY,ACTIVE,ENDEFYMD,ESTYMD,INSDATE,CHARTER,REGAGNT,BKCLASS,NAMEHCR,"
               "RSSDHCR,FED_RSSD,LEI,WEBADDR,LATITUDE,LONGITUDE,ASSET,DEP,EQ,NETINC,ROA,ROE,OFFICES,REPDTE,DATEUPDT")
LOC_FIELDS = ("UNINUM,CERT,NAME,OFFNAME,ADDRESS,CITY,STALP,ZIP,COUNTY,STCNTY,LATITUDE,LONGITUDE,MAINOFF,SERVTYPE_DESC,ESTYMD,"
              "ACQDATE,CBSA")
FIN_FIELDS = "CERT,REPDTE,ASSET,DEP,EQ,NETINC,ROA,ROE,NUMEMP,LNLSNET,NCLNLSR,RBC1AAJ,NIMY,EEFFR"
FAIL_FIELDS = ("ID,CERT,NAME,CITY,PSTALP,FAILDATE,QBFDEP,QBFASSET,COST,RESTYPE1,SAVR,FUND,BIDNAME,BIDCITY,BIDSTATE,CHCLASS1,COMMENTS")
SOD_FIELDS = "YEAR,UNINUMBR,CERT,NAMEFULL,NAMEBR,ADDRESBR,CITYBR,STALPBR,ZIPBR,CNTYNAMB,STCNTYBR,DEPSUMBR,BKMO,SIMS_LATITUDE,SIMS_LONGITUDE"


def inst_row(r):
    inactive = _date(r.get("ENDEFYMD")) if str(r.get("ACTIVE")) == "0" else None
    return (_n(r.get("CERT")), _s(r.get("NAME")), _core(r.get("NAME")), _s(r.get("ADDRESS")), _s(r.get("CITY"), 100),
            _state(r.get("STALP")), _s(r.get("ZIP"), 10), _s(r.get("COUNTY"), 60), _s(r.get("STCNTY"), 5), _bool(r.get("ACTIVE")),
            inactive, _date(r.get("ESTYMD")), _date(r.get("INSDATE")), _s(r.get("CHARTER"), 10), _s(r.get("REGAGNT"), 10),
            _s(r.get("BKCLASS"), 4), _s(r.get("NAMEHCR")), _s(r.get("RSSDHCR"), 12), _s(r.get("FED_RSSD"), 12),
            _s(r.get("LEI"), 20), _s(r.get("WEBADDR"), 200), _f(r.get("LATITUDE")), _f(r.get("LONGITUDE")), _n(r.get("ASSET")),
            _n(r.get("DEP")), _n(r.get("EQ")), _n(r.get("NETINC")), _f(r.get("ROA")), _f(r.get("ROE")), _n(r.get("OFFICES")),
            _date(r.get("REPDTE")), _date(r.get("DATEUPDT")))


def loc_row(r):
    return (_n(r.get("UNINUM")), _n(r.get("CERT")), _s(r.get("NAME")), _s(r.get("OFFNAME")), _s(r.get("ADDRESS")),
            _s(r.get("CITY"), 100), _state(r.get("STALP")), _s(r.get("ZIP"), 10), _s(r.get("COUNTY"), 60), _s(r.get("STCNTY"), 5),
            _f(r.get("LATITUDE")), _f(r.get("LONGITUDE")), _bool(r.get("MAINOFF")), _s(r.get("SERVTYPE_DESC"), 60),
            _date(r.get("ESTYMD")), _date(r.get("ACQDATE")), _s(r.get("CBSA"), 80))


def fin_row(r):
    return (_n(r.get("CERT")), _date(r.get("REPDTE")), _n(r.get("ASSET")), _n(r.get("DEP")), _n(r.get("EQ")), _n(r.get("NETINC")),
            _f(r.get("ROA")), _f(r.get("ROE")), _n(r.get("NUMEMP")), _n(r.get("LNLSNET")), _f(r.get("NCLNLSR")),
            _f(r.get("RBC1AAJ")), _f(r.get("NIMY")), _f(r.get("EEFFR")))


def fail_row(r):
    return (_n(r.get("ID")), _n(r.get("CERT")), _s(r.get("NAME")), _core(r.get("NAME")), _s(r.get("CITY"), 100), _state(r.get("PSTALP")),
            _date(r.get("FAILDATE")), _n(r.get("QBFDEP")), _n(r.get("QBFASSET")), _n(r.get("COST")), _s(r.get("RESTYPE1"), 10),
            _s(r.get("SAVR"), 10), _s(r.get("FUND"), 10), _s(r.get("BIDNAME") if r.get("BIDNAME") not in ("0", 0) else None),
            _s(r.get("BIDCITY") if r.get("BIDCITY") not in ("0", 0) else None, 100),
            _state(r.get("BIDSTATE") if r.get("BIDSTATE") not in ("0", 0) else None), _s(r.get("CHCLASS1"), 6), _s(r.get("COMMENTS"), 2000))


def sod_row(r):
    return (_n(r.get("YEAR")), _n(r.get("UNINUMBR")), _n(r.get("CERT")), _s(r.get("NAMEFULL")), _s(r.get("NAMEBR")),
            _s(r.get("ADDRESBR")), _s(r.get("CITYBR"), 100), _state(r.get("STALPBR")), _s(r.get("ZIPBR"), 10), _s(r.get("CNTYNAMB"), 60),
            _s(r.get("STCNTYBR"), 5), _n(r.get("DEPSUMBR")), _bool(r.get("BKMO")), _f(r.get("SIMS_LATITUDE")), _f(r.get("SIMS_LONGITUDE")))


TABLES = {
    "institutions": ("institutions", INST_FIELDS, inst_row, "CERT", "",
                     "cert,name,name_core,address,city,state,zip,county,stcnty,active,inactive_since,estab,insured,charter,reg_agent,bank_class,"
                     "holding_company,hc_rssd,fed_rssd,lei,web,lat,lon,asset,deposits,equity,net_income,roa,roe,offices,repdte,updated"),
    "locations": ("locations", LOC_FIELDS, loc_row, "UNINUM", "",
                  "uninum,cert,name,office_name,address,city,state,zip,county,stcnty,lat,lon,main_office,service_type,estab,acquired,cbsa"),
    "failures": ("failures", FAIL_FIELDS, fail_row, "FAILDATE", "",
                 "id,cert,name,name_core,city,state,faildate,deposits,assets,cost,resolution,insurer,fund,acquirer,acquirer_city,acquirer_state,"
                 "charter_class,comments"),
}


def load_table(conn, key: str, status=print) -> int:
    endpoint, fields, fn, sort, flt, cols = TABLES[key]
    conn.execute(f"CREATE TEMP TABLE IF NOT EXISTS tmp_{key} (LIKE fdic.{key})")
    conn.execute(f"TRUNCATE tmp_{key}")
    n, index = 0, None
    seen = set()
    for index, total, rows in pages(endpoint, fields, flt, sort):
        with conn.cursor() as cur, cur.copy(f"COPY tmp_{key} ({cols}) FROM STDIN") as cp:
            for r in rows:
                row = fn(r)
                if row[0] is None or row[0] in seen:
                    continue
                seen.add(row[0])
                cp.write_row(row)
                n += 1
    pk = cols.split(",")[0]
    conn.execute(f"DELETE FROM fdic.{key}")
    conn.execute(f"INSERT INTO fdic.{key} ({cols}) SELECT {cols} FROM tmp_{key}")
    conn.execute("""INSERT INTO fdic.loads (name, rows, api_index, loaded) VALUES (%s, %s, %s, now())
                    ON CONFLICT (name) DO UPDATE SET rows = excluded.rows, api_index = excluded.api_index, loaded = now()""", (key, n, index))
    conn.commit()
    status(f"fdic: {key}: {n:,} rows")
    return n


def load_financials(conn, status=print) -> int:
    """Quarterly financials, a year at a time (the endpoint is large: 1.7M rows), replacing what it loads."""
    this = dt.date.today().year
    total = 0
    index = None
    for year in range(1984, this + 1):
        flt = f"REPDTE:[{year}0101 TO {year}1231]"
        rows_all = []
        for index, _t, rows in pages("financials", FIN_FIELDS, flt, "CERT"):
            rows_all.extend(rows)
        conn.execute("CREATE TEMP TABLE IF NOT EXISTS tmp_fin (LIKE fdic.financials)")
        conn.execute("TRUNCATE tmp_fin")
        seen, n = set(), 0
        with conn.cursor() as cur, cur.copy("COPY tmp_fin FROM STDIN") as cp:
            for r in rows_all:
                row = fin_row(r)
                if row[0] is None or row[1] is None or (row[0], row[1]) in seen:
                    continue
                seen.add((row[0], row[1]))
                cp.write_row(row)
                n += 1
        conn.execute("DELETE FROM fdic.financials WHERE repdte >= %s AND repdte <= %s", (dt.date(year, 1, 1), dt.date(year, 12, 31)))
        conn.execute("INSERT INTO fdic.financials SELECT * FROM tmp_fin")
        conn.commit()
        total += n
        time.sleep(GAP)
    conn.execute("""INSERT INTO fdic.loads (name, rows, api_index, loaded) VALUES ('financials', %s, %s, now())
                    ON CONFLICT (name) DO UPDATE SET rows = excluded.rows, api_index = excluded.api_index, loaded = now()""", (total, index))
    conn.commit()
    status(f"fdic: financials: {total:,} rows")
    return total


def load_sod(conn, years=3, status=print) -> int:
    latest = dt.date.today().year - 1                      # the Summary of Deposits is as of June 30, published each summer
    total = 0
    for year in range(latest - years + 1, latest + 1):
        rows_all = []
        for _i, _t, rows in pages("sod", SOD_FIELDS, f"YEAR:{year}", "UNINUMBR"):
            rows_all.extend(rows)
        if not rows_all:
            continue
        conn.execute("DELETE FROM fdic.sod WHERE year = %s", (year,))
        seen, n = set(), 0
        with conn.cursor() as cur, cur.copy("COPY fdic.sod FROM STDIN") as cp:
            for r in rows_all:
                row = sod_row(r)
                if row[1] is None or row[1] in seen:
                    continue
                seen.add(row[1])
                cp.write_row(row)
                n += 1
        conn.commit()
        total += n
        status(f"fdic: sod {year}: {n:,} branches")
        time.sleep(GAP)
    conn.execute("""INSERT INTO fdic.loads (name, rows, api_index, loaded) VALUES ('sod', %s, NULL, now())
                    ON CONFLICT (name) DO UPDATE SET rows = excluded.rows, loaded = now()""", (total,))
    conn.commit()
    return total


ENFORCEMENT_FILE = "/bulk/fdic/EDOOrders.csv"


def _list(v):
    return [x.strip() for x in (v or "").split(";") if x.strip()]


def _sum(v) -> int | None:
    tot, seen = 0, False
    for x in _list(v):
        try:
            tot += int(float(x.replace(",", "").replace("$", ""))); seen = True
        except ValueError:
            pass
    return tot if seen else None


def load_enforcement(conn, status=print) -> int:
    """Enforcement decisions and orders (FDIC Enforcement Decisions and Orders search, orders.fdic.gov), from the CSV export the owner
    uploaded to /bulk/fdic/EDOOrders.csv (the site does not allow automated access, so this file is refreshed by hand).
    Lists in a row (respondents, amounts) are separated by semicolons."""
    import csv
    import os
    if not os.path.exists(ENFORCEMENT_FILE):
        status("fdic: no enforcement file")
        return 0
    rows = []
    with open(ENFORCEMENT_FILE, encoding="utf-8-sig", newline="") as f:
        rd = csv.reader(f)
        next(rd)
        for r in rd:
            if len(r) < 17 or not r[3].strip():
                continue
            certs = [c for c in _list(r[11]) if c.isdigit()]
            names, cities, states = _list(r[8]), _list(r[9]), _list(r[10])
            rows.append((_s(r[0], 300), _date(r[1]), _date(r[2]), _list(r[3]), _sum(r[4]), _sum(r[6]), _s(names[0], 200) if names else None,
                         _s(cities[0], 100) if cities else None, _state(states[0]) if states else None, int(certs[0]) if certs else None,
                         _s(r[12], 120), _s(r[13], 120), _s(r[14], 200), _s(r[15], 100), _s(r[16], 400)))
    conn.execute("TRUNCATE fdic.enforcement RESTART IDENTITY")
    with conn.cursor() as cur:
        cur.executemany("""INSERT INTO fdic.enforcement (title, issued, terminated, respondents, cmp_total, restitution_total, bank_name, bank_city,
                           bank_state, cert, category, action_type, docket, file_name, file_url) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""", rows)
    conn.execute("""INSERT INTO fdic.loads (name, rows, loaded) VALUES ('enforcement', %s, now())
                    ON CONFLICT (name) DO UPDATE SET rows = excluded.rows, loaded = now()""", (len(rows),))
    conn.commit()
    status(f"fdic: enforcement orders: {len(rows):,}")
    return len(rows)


def load(parts=None, status=print) -> None:
    with db.connect() as conn:
        conn.execute(DDL)
        conn.execute("SET statement_timeout = 0")
        conn.commit()
        for key in TABLES:
            if not parts or key in parts:
                load_table(conn, key, status)
        if not parts or "financials" in parts:
            load_financials(conn, status)
        if not parts or "sod" in parts:
            load_sod(conn, status=status)
        if not parts or "enforcement" in parts:
            load_enforcement(conn, status)


def summarize(status=print) -> None:
    """fdic.holding_companies: one row per holding company (RSSD id) with its banks, assets and deposits (active banks)."""
    with db.connect() as conn:
        conn.execute("SET statement_timeout = 0")
        conn.execute("DROP TABLE IF EXISTS fdic.holding_companies_new")
        conn.execute("""
            CREATE TABLE fdic.holding_companies_new AS
            SELECT hc_rssd, (array_agg(holding_company ORDER BY asset DESC NULLS LAST))[1] AS name, count(*)::int AS banks,
                   sum(asset)::bigint AS asset, sum(deposits)::bigint AS deposits, sum(offices)::int AS offices,
                   (array_agg(state ORDER BY asset DESC NULLS LAST))[1] AS state
            FROM fdic.institutions WHERE active AND hc_rssd IS NOT NULL AND hc_rssd <> '0' AND holding_company IS NOT NULL
            GROUP BY hc_rssd""")
        conn.execute("ALTER TABLE fdic.holding_companies_new ADD PRIMARY KEY (hc_rssd)")
        conn.execute("DROP TABLE IF EXISTS fdic.holding_companies")
        conn.execute("ALTER TABLE fdic.holding_companies_new RENAME TO holding_companies")
        conn.commit()
        n = conn.execute("SELECT count(*) FROM fdic.holding_companies").fetchone()[0]
    status(f"fdic: {n:,} holding companies")


def main(argv=None) -> None:
    args = list(argv if argv is not None else sys.argv[1:])
    cmds = [a for a in args if a in ("load", "summarize")] or ["load", "summarize"]
    parts = [a for a in args if a in ("institutions", "locations", "failures", "financials", "sod", "enforcement")]
    if "load" in cmds:
        load(parts or None)
    if "summarize" in cmds:
        summarize()


if __name__ == "__main__":
    main()
