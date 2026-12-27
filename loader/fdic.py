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

Refresh (owner, 2026-12-27): `update` runs nightly and asks each endpoint for its index name; only a new index is read.
  institutions  records with a new DATEUPDT, plus the active banks (their quarterly figures move without a DATEUPDT)
  financials    the last quarters (REPDTE); any year whose record count differs from the API's
  sod           years newer than we hold, and the newest year again (amendments)
  locations, failures   the API has no change date for these (locations: none; failures: costs of old failures are revised), so a
                new index is read through and only the differences written
Everything is written as differences (inserted, changed, removed), never emptied and refilled. Exit 9: nothing new.

Usage: .venv/bin/python -m loader.fdic [update] | load [parts] | summarize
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


def apply(conn, table: str, keys: tuple, cols: str, rows, scope: str | None = None, params=()) -> tuple[int, int]:
    """Write `rows` into `table` where they differ (the first of each key counts). scope: a condition naming the rows that
    `rows` is the complete list of; held rows inside it and not in the list are removed. Returns (written, removed)."""
    names = cols.split(",")
    at = [names.index(k) for k in keys]
    seen, out = set(), []
    for r in rows:
        k = tuple(r[i] for i in at)
        if None not in k and k not in seen:
            seen.add(k)
            out.append(r)
    with conn.transaction():
        conn.execute(f"CREATE TEMP TABLE tmp_apply (LIKE {table}) ON COMMIT DROP")
        with conn.cursor() as cur, cur.copy(f"COPY tmp_apply ({cols}) FROM STDIN") as cp:
            for r in out:
                cp.write_row(r)
        conn.execute("ANALYZE tmp_apply")
        removed = 0
        if scope:
            held = conn.execute(f"SELECT count(*) FROM {table} t WHERE {scope}", params).fetchone()[0]
            if len(out) < 0.8 * held:
                raise RuntimeError(f"{table}: the API sent {len(out):,} records, {held:,} are held; nothing changed")
            match = " AND ".join(f"n.{k} = t.{k}" for k in keys)
            removed = conn.execute(f"DELETE FROM {table} t WHERE ({scope}) AND NOT EXISTS (SELECT 1 FROM tmp_apply n WHERE {match})", params).rowcount
        rest = [c for c in names if c not in keys]
        written = conn.execute(f"""INSERT INTO {table} AS t ({cols}) SELECT {cols} FROM tmp_apply
            ON CONFLICT ({", ".join(keys)}) DO UPDATE SET {", ".join(f"{c} = excluded.{c}" for c in rest)}
            WHERE ({", ".join("t." + c for c in rest)}) IS DISTINCT FROM ({", ".join("excluded." + c for c in rest)})""").rowcount
        conn.execute("DROP TABLE tmp_apply")
    return written, removed


def _mark(conn, name: str, index: str | None) -> None:
    conn.execute(f"""INSERT INTO fdic.loads (name, rows, api_index, loaded) VALUES (%s, (SELECT count(*) FROM fdic.{name}), %s, now())
                     ON CONFLICT (name) DO UPDATE SET rows = excluded.rows, api_index = excluded.api_index, loaded = now()""", (name, index))


def fetch_rows(endpoint: str, fields: str, fn, sort: str, filters: str = "") -> tuple[str | None, list]:
    index, out = None, []
    for index, _total, rows in pages(endpoint, fields, filters, sort):
        out.extend(fn(r) for r in rows)
    return index, out


def load_table(conn, key: str, status=print) -> int:
    """The whole of one endpoint, written as differences. Returns the rows written or removed."""
    endpoint, fields, fn, sort, flt, cols = TABLES[key]
    index, rows = fetch_rows(endpoint, fields, fn, sort, flt)
    written, removed = apply(conn, f"fdic.{key}", (cols.split(",")[0],), cols, rows, scope="true")
    _mark(conn, key, index)
    conn.commit()
    status(f"fdic: {key}: {len(rows):,} read, {written:,} added or changed, {removed:,} removed")
    return written + removed


FIN_COLS = "cert,repdte,asset,deposits,equity,net_income,roa,roe,employees,loans,noncurrent_ratio,capital_ratio,margin,efficiency"
SOD_COLS = "year,uninum,cert,name,office_name,address,city,state,zip,county,stcnty,deposits,main_office,lat,lon"


def total_of(endpoint: str, filters: str = "") -> int:
    return _get(endpoint, fields="CERT", filters=filters, limit=1, offset=0, format="json").get("totals", {}).get("count") or 0


def financial_range(conn, first: dt.date, last: dt.date) -> int:
    """One stretch of quarters from the API, written as differences."""
    index, rows = fetch_rows("financials", FIN_FIELDS, fin_row, "CERT", f"REPDTE:[{first:%Y%m%d} TO {last:%Y%m%d}]")
    if not rows:
        return 0
    written, removed = apply(conn, "fdic.financials", ("cert", "repdte"), FIN_COLS, rows, scope="repdte BETWEEN %s AND %s", params=(first, last))
    conn.commit()
    return written + removed


def load_financials(conn, status=print) -> int:
    """Every year of quarterly financials, a year at a time (1.7M rows): the first build."""
    n = sum(financial_range(conn, dt.date(y, 1, 1), dt.date(y, 12, 31)) for y in range(1984, dt.date.today().year + 1))
    _mark(conn, "financials", index_of("financials"))
    conn.commit()
    status(f"fdic: financials: {n:,} rows added, changed or removed")
    return n


def update_financials(conn, status=print) -> int:
    held = conn.execute("SELECT max(repdte) FROM fdic.financials").fetchone()[0]
    if held is None:
        return load_financials(conn, status)
    n = financial_range(conn, held - dt.timedelta(days=370), dt.date.today())     # the last five quarters: new and amended
    if total_of("financials") != conn.execute("SELECT count(*) FROM fdic.financials").fetchone()[0]:
        ours = dict(conn.execute("SELECT extract(year FROM repdte)::int, count(*) FROM fdic.financials GROUP BY 1").fetchall())
        for y in range(1984, dt.date.today().year + 1):
            if total_of("financials", f"REPDTE:[{y}0101 TO {y}1231]") != ours.get(y, 0):
                status(f"fdic: financials {y}: record count differs, reading that year")
                n += financial_range(conn, dt.date(y, 1, 1), dt.date(y, 12, 31))
    status(f"fdic: financials: {n:,} rows added, changed or removed")
    return n


def sod_year(conn, year: int, status=print) -> int:
    index, rows = fetch_rows("sod", SOD_FIELDS, sod_row, "UNINUMBR", f"YEAR:{year}")
    if not rows:
        return 0
    written, removed = apply(conn, "fdic.sod", ("year", "uninum"), SOD_COLS, rows, scope="year = %s", params=(year,))
    conn.commit()
    status(f"fdic: sod {year}: {len(rows):,} read, {written:,} added or changed, {removed:,} removed")
    return written + removed


def load_sod(conn, years=3, status=print) -> int:
    """The newest `years` years held and any newer one the FDIC has published (June 30 figures, out each September)."""
    held = conn.execute("SELECT max(year) FROM fdic.sod").fetchone()[0]
    this = dt.date.today().year
    first = held if held else this - years
    n = sum(sod_year(conn, y, status) for y in range(first, this + 1))
    return n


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
    db.write_differences(conn, "fdic.enforcement", ["title", "issued", "terminated", "respondents", "cmp_total", "restitution_total", "bank_name", "bank_city",
                                                    "bank_state", "cert", "category", "action_type", "docket", "file_name", "file_url"], rows)
    conn.execute("""INSERT INTO fdic.loads (name, rows, loaded) VALUES ('enforcement', %s, now())
                    ON CONFLICT (name) DO UPDATE SET rows = excluded.rows, loaded = now()""", (len(rows),))
    conn.commit()
    status(f"fdic: enforcement orders: {len(rows):,}")
    return len(rows)


def load(parts=None, status=print) -> None:
    with db.connect() as conn:
        conn.execute("SET lock_timeout = '10s'")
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
            _mark(conn, "sod", index_of("sod"))
            conn.commit()
        if not parts or "enforcement" in parts:
            load_enforcement(conn, status)


def summarize(status=print) -> None:
    """fdic.holding_companies: one row per holding company (RSSD id) with its banks, assets and deposits (active banks)."""
    with db.connect() as conn:
        conn.execute("SET statement_timeout = 0")
        conn.execute("DROP TABLE IF EXISTS fdic.holding_companies_new")
        conn.execute("""
            CREATE TABLE fdic.holding_companies_new AS
            SELECT hc_rssd, (array_agg(holding_company ORDER BY asset DESC NULLS LAST, cert))[1] AS name, count(*)::int AS banks,
                   sum(asset)::bigint AS asset, sum(deposits)::bigint AS deposits, sum(offices)::int AS offices,
                   (array_agg(state ORDER BY asset DESC NULLS LAST, cert))[1] AS state
            FROM fdic.institutions WHERE active AND hc_rssd IS NOT NULL AND hc_rssd <> '0' AND holding_company IS NOT NULL
            GROUP BY hc_rssd""")
        conn.execute("ALTER TABLE fdic.holding_companies_new ADD PRIMARY KEY (hc_rssd)")
        db.merge_table(conn, "fdic.holding_companies", "hc_rssd")
        conn.commit()
        n = conn.execute("SELECT count(*) FROM fdic.holding_companies").fetchone()[0]
    status(f"fdic: {n:,} holding companies")


# ---------------------------------------------------------------- nightly
ENDPOINTS = ("institutions", "locations", "failures", "financials", "sod")


def index_of(endpoint: str) -> str | None:
    """The name of the endpoint's current search index: it changes when the FDIC publishes."""
    name = _get(endpoint, limit=1, offset=0, format="json").get("meta", {}).get("index", {}).get("name")
    if not name:
        raise RuntimeError(f"fdic: {endpoint}: no index name in the API's answer")
    return name


def update_institutions(conn, status=print) -> int:
    endpoint, fields, fn, sort, _flt, cols = TABLES["institutions"]
    last = conn.execute("SELECT loaded FROM fdic.loads WHERE name = 'institutions'").fetchone()
    if not last:
        return load_table(conn, "institutions", status)
    since = (last[0] - dt.timedelta(days=7)).date()
    _i, changed = fetch_rows(endpoint, fields, fn, sort, f'DATEUPDT:["{since.isoformat()}" TO *]')
    _i, active = fetch_rows(endpoint, fields, fn, sort, "ACTIVE:1")
    written, removed = apply(conn, "fdic.institutions", ("cert",), cols, changed + active)
    conn.commit()
    total = total_of("institutions")
    if total != conn.execute("SELECT count(*) FROM fdic.institutions").fetchone()[0]:
        status("fdic: institutions: record count differs, reading them all")
        return written + load_table(conn, "institutions", status)
    status(f"fdic: institutions: {len(changed):,} updated since {since}, {len(active):,} active; {written:,} added or changed")
    return written + removed


def update(status=print, force=False) -> int:
    """The nightly command. 0: rows written, 9: nothing new."""
    lock = db.only_one("fdic")
    if lock is None:
        status("fdic: another loader is running")
        return 3
    try:
        wrote = {}
        with db.connect() as conn:
            conn.execute("SET lock_timeout = '10s'")
            conn.execute(DDL)
            conn.execute("SET statement_timeout = '15min'")
            conn.commit()
            conn.autocommit = True          # nothing stays open while the API is read
            held = dict(conn.execute("SELECT name, api_index FROM fdic.loads").fetchall())
            for name in ENDPOINTS:
                index = index_of(name)
                if not force and held.get(name) == index:
                    continue
                if name == "institutions":
                    wrote[name] = update_institutions(conn, status)
                elif name == "financials":
                    wrote[name] = update_financials(conn, status)
                elif name == "sod":
                    wrote[name] = load_sod(conn, status=status)
                else:
                    wrote[name] = load_table(conn, name, status)
                _mark(conn, name, index)
                conn.commit()
        if wrote.get("institutions"):
            summarize(status)
        with db.connect() as conn:       # a successful look, new data or not
            conn.execute("INSERT INTO fdic.loads (name, rows, loaded) VALUES ('check', 0, now()) ON CONFLICT (name) DO UPDATE SET loaded = now()")
        status(f"fdic: {sum(wrote.values()):,} rows added, changed or removed ({', '.join(wrote) or 'no endpoint has a new index'})")
        return 0 if sum(wrote.values()) else 9
    finally:
        lock.close()


def main(argv=None) -> None:
    args = list(argv if argv is not None else sys.argv[1:])
    if not args or "update" in args:
        rc = update(force="--force" in args)
        if rc:
            sys.exit(rc)
        return
    cmds = [a for a in args if a in ("load", "summarize")] or ["load", "summarize"]
    parts = [a for a in args if a in ("institutions", "locations", "failures", "financials", "sod", "enforcement")]
    if "load" in cmds:
        load(parts or None)
    if "summarize" in cmds:
        summarize()


if __name__ == "__main__":
    main()
