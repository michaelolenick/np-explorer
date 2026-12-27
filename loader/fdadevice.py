"""FDA medical devices: 510(k) clearances, device recalls, recall enforcement reports and product codes, from the FDA's official
openFDA bulk downloads (owner, 2026-12-17 data queue #4). Public domain (https://open.fda.gov/license/).

Sources (files in /bulk/fda_device, https://download.open.fda.gov/device/<set>/device-<set>-0001-of-0001.json.zip, index https://api.fda.gov/download.json):
  510k            every 510(k) premarket notification decision since 1976: applicant, device, product code, dates, decision
  recall          the Medical Device Recall database (CDRH): every recalled product with the recalling firm, reason, root cause, action,
                  quantity, distribution and the 510(k) and PMA numbers of the product
  enforcement     the FDA Enforcement Report for devices (classification Class I, II or III, voluntary or mandated, termination date)
  classification  device product codes: device class, regulation number, medical specialty, definition

Schema fdadevice:
  clearances (k_number), recalls (res_number), enforcement (recall_number), product_codes (code), recall_k (res_number, k_number),
  firms (key: normalized name; every applicant and recalling firm with its clearances and recalls)

Usage: .venv/bin/python -m loader.fdadevice [update]                               nightly: only new and changed records
       .venv/bin/python -m loader.fdadevice download load summarize --full         first build (or a deliberate full re-read)
Refresh (owner, 2026-12-27): openFDA updates weekly. `update` reads its API, not the exports: records dated in the last few months,
records still open or ongoing (their text and status change in place), and any day whose record count differs from ours (the API counts
records per date). Product codes carry no date: those 7,000 are read again only when openFDA updates them. Only differences are written.
The one thing the API cannot show: an edit to an old record that is already closed, with no date moved. Exit 9: nothing new.
"""

from __future__ import annotations

import datetime as dt
import gzip
import json
import re
import sys
import zipfile
from pathlib import Path

from loader import db, fetch

RAW = Path("/bulk/fda_device")
INDEX = "https://api.fda.gov/download.json"
SETS = ("510k", "recall", "enforcement", "classification")
API = "https://api.fda.gov/device/{}.json"

DDL = """
CREATE SCHEMA IF NOT EXISTS fdadevice;
CREATE TABLE IF NOT EXISTS fdadevice.clearances (
    k_number text PRIMARY KEY, applicant text, applicant_norm text, contact text, address text, city text, state text, zip text, country text,
    date_received date, decision_date date, decision_code text, decision text, clearance_type text, third_party boolean, expedited boolean,
    summary_type text, product_code text, device_name text, committee text, device_class text, regulation_number text, review_days integer);
CREATE INDEX IF NOT EXISTS fdadevice_cl_firm ON fdadevice.clearances (applicant_norm, decision_date DESC);
CREATE INDEX IF NOT EXISTS fdadevice_cl_code ON fdadevice.clearances (product_code, decision_date DESC);
CREATE INDEX IF NOT EXISTS fdadevice_cl_name ON fdadevice.clearances (upper(device_name) text_pattern_ops);
CREATE TABLE IF NOT EXISTS fdadevice.recalls (
    res_number text PRIMARY KEY, cfres_id text, event_number text, product_code text, firm text, firm_norm text, fei text, address text, city text,
    state text, zip text, country text, status text, initiated date, posted date, terminated date, product_description text, code_info text,
    reason text, root_cause text, action text, quantity text, distribution text, k_numbers text[], pma_numbers text[], device_name text,
    classification text, voluntary text, device_class text);
CREATE INDEX IF NOT EXISTS fdadevice_rc_firm ON fdadevice.recalls (firm_norm, initiated DESC);
CREATE INDEX IF NOT EXISTS fdadevice_rc_code ON fdadevice.recalls (product_code, initiated DESC);
CREATE INDEX IF NOT EXISTS fdadevice_rc_event ON fdadevice.recalls (event_number);
CREATE TABLE IF NOT EXISTS fdadevice.enforcement (
    recall_number text PRIMARY KEY, event_id text, status text, classification text, recalling_firm text, city text, state text, country text,
    voluntary text, initial_notification text, product_description text, quantity text, reason text, initiated date, classified date,
    report_date date, terminated date, distribution text, code_info text);
CREATE TABLE IF NOT EXISTS fdadevice.product_codes (
    code text PRIMARY KEY, device_name text, device_class text, regulation_number text, specialty text, definition text, gmp_exempt boolean,
    implant boolean, life_sustaining boolean, clearances integer DEFAULT 0, recalls integer DEFAULT 0);
CREATE TABLE IF NOT EXISTS fdadevice.recall_k (res_number text NOT NULL, k_number text NOT NULL);
CREATE INDEX IF NOT EXISTS fdadevice_rk_k ON fdadevice.recall_k (k_number);
CREATE INDEX IF NOT EXISTS fdadevice_rk_r ON fdadevice.recall_k (res_number);
CREATE TABLE IF NOT EXISTS fdadevice.firms (
    key text PRIMARY KEY, name text, state text, clearances integer, recall_products integer, recall_events integer, class1_events integer,
    first_clearance date, last_clearance date, last_recall date);
CREATE INDEX IF NOT EXISTS fdadevice_firms_c ON fdadevice.firms (clearances DESC);
CREATE INDEX IF NOT EXISTS fdadevice_firms_k ON fdadevice.firms (key text_pattern_ops);
CREATE TABLE IF NOT EXISTS fdadevice.loads (name text PRIMARY KEY, rows integer, source_date text, loaded timestamptz);
"""


def _s(v, n=300):
    if isinstance(v, list):
        v = "; ".join(str(x) for x in v)
    v = (v or "").strip() if isinstance(v, str) or v is None else str(v).strip()
    return v[:n] or None


def _d(v):
    v = (v or "").strip() if isinstance(v, str) else ""
    m = re.fullmatch(r"(\d{4})-?(\d\d)-?(\d\d)", v)
    if not m:
        return None
    try:
        return dt.date(int(m[1]), int(m[2]), int(m[3]))
    except ValueError:
        return None


def _yn(v):
    v = (v or "").strip().upper() if isinstance(v, str) else ""
    return True if v in ("Y", "YES") else False if v in ("N", "NO") else None


def _state(v):
    v = (v or "").strip().upper() if isinstance(v, str) else ""
    return v if re.fullmatch(r"[A-Z]{2}", v) else None


def _k(v):
    v = (v or "").strip().upper()
    return v if re.fullmatch(r"[KDNP]\d{5,7}|DEN\d{6,7}|BK\d{6}", v) else None


def org_norm(name):
    from loader.recalls import core
    c = core(name or "")
    return c[:200] if c and len(c) >= 3 else None


def stream(path):
    """Records of a pretty-printed openFDA download one at a time (the files are 0.4 to 1.6 GB: never json.load them)."""
    buf = None
    with open(path, encoding="utf-8") as f:
        for line in f:
            if buf is None:
                if line.rstrip("\n") == "    {":
                    buf = ["{"]
            elif line.rstrip("\n") in ("    }", "    },"):
                buf.append("}")
                yield json.loads("".join(buf))
                buf = None
            else:
                buf.append(line)


def download(status=print) -> dict:
    RAW.mkdir(parents=True, exist_ok=True)
    # the openFDA download index is a plain file too: kept in the archive, so a --from-archive run needs no network
    ri = fetch.download(INDEX, RAW / "download.json", source="fdadevice", timeout=300, status=status)
    if ri.path is None or not ri.path.exists():
        status("fdadevice: download index not available; nothing new this run")
        return {}
    idx = json.loads(ri.path.read_text())["results"]["device"]
    got = {}
    for s in SETS:
        d = idx[s]["export_date"]
        meta, js = RAW / f"{s}.date", RAW / f"device-{s}-0001-of-0001.json"
        if not fetch.FROM_ARCHIVE and meta.exists() and meta.read_text() == d and js.exists():
            continue
        z = RAW / f"device-{s}.zip"
        # a new export date: always fetch (the servers share fetch history, so "unchanged" may mean the other one has it)
        r = fetch.download(idx[s]["partitions"][0]["file"], z, source="fdadevice", force=not fetch.FROM_ARCHIVE, status=status)
        if r.deferred:
            status(f"fdadevice: {s} download deferred to a quieter hour; nothing new this run")
            continue
        if r.path is None or not r.path.exists():
            continue
        with zipfile.ZipFile(r.path) as zf:
            zf.extractall(RAW)
        z.unlink()
        meta.write_text(d)
        got[s] = d
        status(f"fdadevice: {s} {d} {js.stat().st_size:,} bytes")
    return got


def clearance_row(r):
    k = _k(r.get("k_number"))
    if not k:
        return None
    of = r.get("openfda") or {}
    rec, dec = _d(r.get("date_received")), _d(r.get("decision_date"))
    days = (dec - rec).days if rec and dec and dec >= rec else None
    return (k, _s(r.get("applicant")), org_norm(r.get("applicant")), _s(r.get("contact"), 120), _s(" ".join(x for x in (r.get("address_1") or "", r.get("address_2") or "") if x), 200),
            _s(r.get("city"), 80), _state(r.get("state")), _s(r.get("zip_code") or r.get("postal_code"), 12), _s(r.get("country_code"), 4), rec, dec,
            _s(r.get("decision_code"), 6), _s(r.get("decision_description"), 120), _s(r.get("clearance_type"), 60), _yn(r.get("third_party_flag")),
            _yn(r.get("expedited_review_flag")), _s(r.get("statement_or_summary"), 20), _s(r.get("product_code"), 4), _s(r.get("device_name") or of.get("device_name"), 300),
            _s(r.get("advisory_committee_description"), 80), _s(of.get("device_class"), 4), _s(of.get("regulation_number"), 12), days)


CL_COLS = ("k_number,applicant,applicant_norm,contact,address,city,state,zip,country,date_received,decision_date,decision_code,decision,clearance_type,"
           "third_party,expedited,summary_type,product_code,device_name,committee,device_class,regulation_number,review_days")


def recall_row(r):
    res = _s(r.get("product_res_number"), 30)
    if not res:
        return None
    of = r.get("openfda") or {}
    ks = sorted({k for k in (_k(x) for x in (r.get("k_numbers") or [])) if k})
    pm = sorted({x.strip().upper() for x in (r.get("pma_numbers") or []) if isinstance(x, str) and re.fullmatch(r"[A-Za-z]{1,3}\d{4,8}", x.strip())})
    return (res, _s(r.get("cfres_id"), 20), _s(r.get("res_event_number"), 20), _s(r.get("product_code"), 4), _s(r.get("recalling_firm")), org_norm(r.get("recalling_firm")),
            _s(r.get("firm_fei_number"), 20), _s(r.get("address_1"), 200), _s(r.get("city"), 80), _state(r.get("state")), _s(r.get("postal_code"), 12),
            _s(r.get("country"), 60), _s(r.get("recall_status"), 40), _d(r.get("event_date_initiated")), _d(r.get("event_date_posted")),
            _d(r.get("event_date_terminated")), _s(r.get("product_description"), 1500), _s(r.get("code_info"), 1500), _s(r.get("reason_for_recall"), 2500),
            _s(r.get("root_cause_description"), 120), _s(r.get("action"), 2500), _s(r.get("product_quantity"), 200), _s(r.get("distribution_pattern"), 800),
            ks or None, pm or None, _s(of.get("device_name"), 300), None, None, _s(of.get("device_class"), 4)), ks


RC_COLS = ("res_number,cfres_id,event_number,product_code,firm,firm_norm,fei,address,city,state,zip,country,status,initiated,posted,terminated,"
           "product_description,code_info,reason,root_cause,action,quantity,distribution,k_numbers,pma_numbers,device_name,classification,voluntary,device_class")


def enforcement_row(r):
    n = _s(r.get("recall_number"), 30)
    if not n:
        return None
    return (n, _s(r.get("event_id"), 20), _s(r.get("status"), 30), _s(r.get("classification"), 12), _s(r.get("recalling_firm")), _s(r.get("city"), 80),
            _state(r.get("state")), _s(r.get("country"), 60), _s(r.get("voluntary_mandated"), 80), _s(r.get("initial_firm_notification"), 80),
            _s(r.get("product_description"), 1500), _s(r.get("product_quantity"), 200), _s(r.get("reason_for_recall"), 2500), _d(r.get("recall_initiation_date")),
            _d(r.get("center_classification_date")), _d(r.get("report_date")), _d(r.get("termination_date")), _s(r.get("distribution_pattern"), 800),
            _s(r.get("code_info"), 1500))


EN_COLS = ("recall_number,event_id,status,classification,recalling_firm,city,state,country,voluntary,initial_notification,product_description,quantity,"
           "reason,initiated,classified,report_date,terminated,distribution,code_info")


def class_row(r):
    c = _s(r.get("product_code"), 4)
    if not c:
        return None
    return (c, _s(r.get("device_name"), 300), _s(r.get("device_class"), 4), _s(r.get("regulation_number"), 12), _s(r.get("medical_specialty_description"), 80),
            _s(r.get("definition"), 1000), _yn(r.get("gmp_exempt_flag")), _yn(r.get("implant_flag")), _yn(r.get("life_sustain_support_flag")))


def _copy(conn, table, cols, rows) -> int:
    n = 0
    with conn.cursor() as cur, cur.copy(f"COPY {table} ({cols}) FROM STDIN") as cp:
        for row in rows:
            cp.write_row(row)
            n += 1
    return n


def _uniq(rows, key=0):
    seen = set()
    for row in rows:
        if row and row[key] not in seen:
            seen.add(row[key])
            yield row


def _mark(conn, name, rows):
    f = RAW / f"{name}.date"
    conn.execute("""INSERT INTO fdadevice.loads (name, rows, source_date, loaded) VALUES (%s, %s, %s, now())
                    ON CONFLICT (name) DO UPDATE SET rows = excluded.rows, source_date = excluded.source_date, loaded = now()""",
                 (name, rows, f.read_text() if f.exists() else None))


def refuse_old_files(conn) -> None:
    """Never load an export older than what the database already holds (the two servers keep their own files)."""
    held = dict(conn.execute("SELECT name, source_date FROM fdadevice.loads").fetchall())
    for s in SETS:
        f = RAW / f"{s}.date"
        have = f.read_text() if f.exists() else ""
        if not fetch.FROM_ARCHIVE and held.get(s) and have < held[s]:
            raise RuntimeError(f"fdadevice: the {s} file here is from {have or 'an unknown date'}, the database holds {held[s]}: run download first")


def load(status=print) -> None:
    """Loads into fdadevice.<table>_new tables and swaps them in (db.swap_table), so pages keep working during the load."""
    with db.connect() as conn:
        conn.execute("SET lock_timeout = '10s'")
        conn.execute(DDL)
        conn.execute("SET statement_timeout = 0")
        refuse_old_files(conn)
        conn.commit()
        for t in ("clearances", "recalls", "enforcement", "product_codes", "recall_k"):
            conn.execute(f"DROP TABLE IF EXISTS fdadevice.{t}_new")
            conn.execute(f"CREATE TABLE fdadevice.{t}_new (LIKE fdadevice.{t} INCLUDING DEFAULTS)")
        conn.commit()
        n = _copy(conn, "fdadevice.clearances_new", CL_COLS, _uniq(clearance_row(r) for r in stream(RAW / "device-510k-0001-of-0001.json")))
        _mark(conn, "510k", n)
        status(f"fdadevice: 510(k) clearances: {n:,}")
        n = _copy(conn, "fdadevice.enforcement_new", EN_COLS, _uniq(enforcement_row(r) for r in stream(RAW / "device-enforcement-0001-of-0001.json")))
        _mark(conn, "enforcement", n)
        status(f"fdadevice: enforcement reports: {n:,}")
        n = _copy(conn, "fdadevice.product_codes_new", "code,device_name,device_class,regulation_number,specialty,definition,gmp_exempt,implant,life_sustaining",
                  _uniq(class_row(r) for r in stream(RAW / "device-classification-0001-of-0001.json")))
        _mark(conn, "classification", n)
        status(f"fdadevice: product codes: {n:,}")
        conn.commit()
        ks, seen = [], set()

        def rows():
            for r in stream(RAW / "device-recall-0001-of-0001.json"):
                x = recall_row(r)
                if x and x[0][0] not in seen:
                    seen.add(x[0][0])
                    ks.extend((x[0][0], k) for k in x[1])
                    yield x[0]
        n = _copy(conn, "fdadevice.recalls_new", RC_COLS, rows())
        _mark(conn, "recall", n)
        _copy(conn, "fdadevice.recall_k_new", "res_number,k_number", ks)
        status(f"fdadevice: device recalls: {n:,}, with {len(ks):,} 510(k) links")
        conn.commit()
        conn.execute("""UPDATE fdadevice.recalls_new r SET classification = e.classification, voluntary = e.voluntary
                        FROM fdadevice.enforcement_new e WHERE e.recall_number = r.res_number""")
        conn.commit()
        for t, key in (("clearances", "k_number"), ("recalls", "res_number"), ("enforcement", "recall_number"), ("product_codes", "code")):
            db.merge_table(conn, f"fdadevice.{t}", key)
        conn.execute("DELETE FROM fdadevice.recall_k")          # no key: replaced in one transaction, readers are never blocked
        conn.execute("INSERT INTO fdadevice.recall_k SELECT * FROM fdadevice.recall_k_new")
        conn.execute("DROP TABLE fdadevice.recall_k_new")
        conn.commit()


FIRMS_SQL = """
    WITH a AS (SELECT applicant_norm AS key, applicant AS name, state, 1 AS cl, 0 AS rc, 0 AS c1, NULL::text AS ev, decision_date AS cd, NULL::date AS rd
               FROM fdadevice.clearances WHERE applicant_norm IS NOT NULL {a}),
         b AS (SELECT firm_norm, firm, state, 0, 1, (classification = 'Class I')::int, event_number, NULL::date, initiated
               FROM fdadevice.recalls WHERE firm_norm IS NOT NULL {b}),
         u AS (SELECT * FROM a UNION ALL SELECT * FROM b)
    SELECT key, (array_agg(name ORDER BY length(name), name) FILTER (WHERE name IS NOT NULL))[1] AS name,
           mode() WITHIN GROUP (ORDER BY state) AS state,
           sum(cl)::int AS clearances, sum(rc)::int AS recall_products, count(DISTINCT ev)::int AS recall_events,
           count(DISTINCT ev) FILTER (WHERE c1 = 1)::int AS class1_events,
           min(cd) AS first_clearance, max(cd) AS last_clearance, max(rd) AS last_recall
    FROM u GROUP BY key"""
CODE_COUNTS = """UPDATE fdadevice.product_codes p SET clearances = n.c, recalls = n.r
    FROM (SELECT q.code, (SELECT count(*) FROM fdadevice.clearances c WHERE c.product_code = q.code)::int AS c,
                 (SELECT count(DISTINCT r.event_number) FROM fdadevice.recalls r WHERE r.product_code = q.code)::int AS r
          FROM fdadevice.product_codes q {only}) n
    WHERE p.code = n.code AND (p.clearances, p.recalls) IS DISTINCT FROM (n.c, n.r)"""


def summarize(status=print) -> None:
    """product_codes counts and fdadevice.firms: one row per normalized firm name, clearances and recalls. Written as differences."""
    with db.connect() as conn:
        conn.execute("SET lock_timeout = '10s'")
        conn.execute(DDL)
        conn.execute("SET statement_timeout = 0")
        conn.execute("DROP TABLE IF EXISTS fdadevice.firms_new")
        conn.execute("CREATE TABLE fdadevice.firms_new AS " + FIRMS_SQL.format(a="", b=""))
        conn.commit()
        db.merge_table(conn, "fdadevice.firms", "key")
        conn.commit()
        conn.execute(CODE_COUNTS.format(only=""))
        conn.commit()
        n = conn.execute("SELECT count(*) FROM fdadevice.firms").fetchone()[0]
    status(f"fdadevice: {n:,} firms")


# ---------------------------------------------------------------- nightly: only what changed
# set -> (table, key column, key field in the API record, columns compared and written)
TABLES = {
    "510k": ("clearances", "k_number", CL_COLS.split(",")),
    "enforcement": ("enforcement", "recall_number", EN_COLS.split(",")),
    "recall": ("recalls", "res_number", [c for c in RC_COLS.split(",") if c not in ("classification", "voluntary")]),   # joined from enforcement
    "classification": ("product_codes", "code", ["code", "device_name", "device_class", "regulation_number", "specialty", "definition", "gmp_exempt",
                                                 "implant", "life_sustaining"]),
}
API_KEY = {"510k": "k_number", "enforcement": "recall_number", "recall": "product_res_number", "classification": "product_code"}
DATES = {"510k": [("decision_date", "decision_date")], "recall": [("event_date_posted", "posted"), ("event_date_terminated", "terminated")],
         "enforcement": [("report_date", "report_date"), ("termination_date", "terminated")]}     # (API field, our column); the first is "new"
OPEN = {"recall": ['recall_status:"Open, Classified"', 'recall_status:"Completed"'], "enforcement": ['status:"Ongoing"', 'status:"Completed"']}
RECENT_DAYS = {"510k": 90, "recall": 90, "enforcement": 120}
MAX_DAYS = 400          # more differing days than this means something is wrong: stop, a person looks


def _rows(name, records) -> tuple[dict, dict]:
    """API records -> {key: table row}, {key: the record}."""
    make = {"510k": clearance_row, "enforcement": enforcement_row, "classification": class_row}.get(name)
    rows, raw = {}, {}
    for r in records:
        x = make(r) if make else (recall_row(r) or (None,))[0]
        if x:
            rows[x[0]], raw[x[0]] = x, r
    return rows, raw


def api(endpoint: str, params: dict) -> dict:
    """One openFDA API answer; {} when nothing matches (openFDA says 404)."""
    r = fetch.get(API.format(endpoint), params=params, crawl=False, timeout=180)
    if r.status_code == 404:
        return {}
    r.raise_for_status()
    return {**r.json(), "_next": r.links.get("next", {}).get("url")}


def search(endpoint: str, query: str | None) -> list:
    """Every record matching one search (1,000 a request, following openFDA's next link). Raises if the list comes back short."""
    d = api(endpoint, {"limit": 1000, **({"search": query} if query else {})})
    if not d:
        return []
    out, total = list(d["results"]), d["meta"]["results"]["total"]
    while d.get("_next") and len(out) < total:
        r = fetch.get(d["_next"], crawl=False, timeout=180)
        r.raise_for_status()
        d = {**r.json(), "_next": r.links.get("next", {}).get("url")}
        out += d["results"]
    if len(out) < total:
        raise RuntimeError(f"fdadevice: {endpoint} {query}: got {len(out):,} of {total:,}")
    return out


def date_counts(endpoint: str, field: str) -> dict:
    """{date: records} for one date field, from the API's own count."""
    return {_d(x["time"]): x["count"] for x in api(endpoint, {"count": field})["results"]}


def gather(conn, name: str, today: dt.date, status=print) -> tuple[list, set]:
    """The records of one set that may be new or changed, and the keys we hold that the API may have dropped."""
    if name == "classification":
        recs = search(name, None)
        have = {r[0] for r in conn.execute("SELECT code FROM fdadevice.product_codes").fetchall()}
        return recs, have - {(r.get("product_code") or "") for r in recs}
    table, key, _ = TABLES[name]
    since = today - dt.timedelta(days=RECENT_DAYS[name])
    recs = search(name, f"{DATES[name][0][0]}:[{since.isoformat()} TO {today.isoformat()}]")
    for q in OPEN.get(name, []):
        recs += search(name, q)
    suspects = set()
    for field, col in DATES[name]:
        theirs = date_counts(name, field)
        ours = dict(conn.execute(f"SELECT {col}, count(*) FROM fdadevice.{table} WHERE {col} IS NOT NULL GROUP BY 1").fetchall())
        rows, _raw = _rows(name, recs)
        i = TABLES[name][2].index(col)
        fetched: dict = {}
        for r in rows.values():
            fetched[r[i]] = fetched.get(r[i], 0) + 1
        # a day is read again only when neither what we hold nor what was just fetched accounts for the API's count
        days = sorted(d for d in set(theirs) | set(ours) if d and theirs.get(d, 0) != ours.get(d, 0))
        if len(days) > MAX_DAYS:
            raise RuntimeError(f"fdadevice: {name} {field}: {len(days):,} days differ from the API; run download load summarize --full")
        status(f"fdadevice: {name} {field}: {len(days)} day(s) differ from ours")
        for d in days:
            if theirs.get(d, 0) > fetched.get(d, 0) or ours.get(d, 0) > theirs.get(d, 0):
                recs += search(name, f"{field}:{d:%Y%m%d}")
            if ours.get(d, 0) > theirs.get(d, 0):
                suspects |= {r[0] for r in conn.execute(f"SELECT {key} FROM fdadevice.{table} WHERE {col} = %s", (d,)).fetchall()}
    return recs, suspects - set(_rows(name, recs)[0])


def confirm_gone(name: str, keys: set) -> tuple[list, list]:
    """Ask the API for each suspect by number before anything is removed: (keys it no longer has, records it still has)."""
    if len(keys) > 100:
        raise RuntimeError(f"fdadevice: {name}: {len(keys):,} records look removed, stopping")
    gone, found = [], []
    for k in sorted(keys):
        got = search(name, f'{API_KEY[name]}:"{k}"')
        got = [r for r in got if (_rows(name, [r])[0].get(k))]
        found += got
        if not got:
            gone.append(k)
    return gone, found


def apply(conn, batches: dict) -> dict:
    """batches: {set: (rows by key, keys to remove)}. Writes only differences into the tables, then the summaries of the firms and
    product codes touched, in the caller's transaction. Returns {set: (added, changed, removed)} and the changed keys."""
    out, keys_done = {}, {}
    firms, codes = set(), set()

    def touched(table, key, ids, firm_col):
        for f, c in conn.execute(f"SELECT {firm_col}, product_code FROM fdadevice.{table} WHERE {key} = ANY(%s)", (ids,)).fetchall():
            firms.add(f)
            codes.add(c)

    firm_of = {"510k": "applicant_norm", "recall": "firm_norm"}
    for name, (rows, gone) in batches.items():
        table, key, cols = TABLES[name]
        all_cols = {"510k": CL_COLS, "recall": RC_COLS, "enforcement": EN_COLS}.get(name, ",".join(cols)).split(",")
        conn.execute(f"DROP TABLE IF EXISTS t_{table}")
        conn.execute(f"CREATE TEMP TABLE t_{table} (LIKE fdadevice.{table} INCLUDING DEFAULTS) ON COMMIT DROP")
        _copy(conn, f"t_{table}", ",".join(all_cols), rows.values())
        conn.execute(f"ANALYZE t_{table}")
        found = conn.execute(f"""SELECT n.{key}, t.{key} IS NULL FROM t_{table} n LEFT JOIN fdadevice.{table} t ON t.{key} = n.{key}
                                 WHERE t.{key} IS NULL OR ({", ".join("t." + c for c in cols)}) IS DISTINCT FROM ({", ".join("n." + c for c in cols)})""").fetchall()
        ids = [r[0] for r in found]
        gone = list(gone)
        if name in firm_of:
            touched(table, key, ids + gone, firm_of[name])
        if ids:
            conn.execute(f"""INSERT INTO fdadevice.{table} ({", ".join(cols)}) SELECT {", ".join(cols)} FROM t_{table} WHERE {key} = ANY(%s)
                             ON CONFLICT ({key}) DO UPDATE SET {", ".join(f"{c} = excluded.{c}" for c in cols if c != key)}""", (ids,))
        if gone:
            conn.execute(f"DELETE FROM fdadevice.{table} WHERE {key} = ANY(%s)", (gone,))
        if name in firm_of:
            touched(table, key, ids, firm_of[name])
        if name == "recall" and ids + gone:
            conn.execute("DELETE FROM fdadevice.recall_k WHERE res_number = ANY(%s)", (ids + gone,))
            conn.execute("INSERT INTO fdadevice.recall_k SELECT res_number, unnest(k_numbers) FROM fdadevice.recalls WHERE res_number = ANY(%s)", (ids,))
        if name == "classification":
            codes.update(ids)
        added = sum(1 for r in found if r[1])
        out[name] = (added, len(found) - added, len(gone))
        keys_done[name] = ids + gone
    # a recall's class comes from its enforcement report
    both = keys_done.get("recall", []) + keys_done.get("enforcement", [])
    if both:
        for f, c in conn.execute("""UPDATE fdadevice.recalls r SET classification = e.classification, voluntary = e.voluntary
                                    FROM fdadevice.enforcement e WHERE e.recall_number = r.res_number AND r.res_number = ANY(%s)
                                    AND (r.classification, r.voluntary) IS DISTINCT FROM (e.classification, e.voluntary)
                                    RETURNING r.firm_norm, r.product_code""", (both,)).fetchall():
            firms.add(f)
            codes.add(c)
    firms.discard(None)
    codes.discard(None)
    if firms:
        k = list(firms)
        conn.execute("DROP TABLE IF EXISTS t_firms")
        conn.execute("CREATE TEMP TABLE t_firms ON COMMIT DROP AS " + FIRMS_SQL.format(a="AND applicant_norm = ANY(%(k)s)", b="AND firm_norm = ANY(%(k)s)"), {"k": k})
        cols = [d.name for d in conn.execute("SELECT * FROM t_firms LIMIT 0").description]
        conn.execute("DELETE FROM fdadevice.firms f WHERE key = ANY(%s) AND NOT EXISTS (SELECT 1 FROM t_firms n WHERE n.key = f.key)", (k,))
        conn.execute(f"""INSERT INTO fdadevice.firms AS f ({", ".join(cols)}) SELECT {", ".join(cols)} FROM t_firms
                         ON CONFLICT (key) DO UPDATE SET {", ".join(f"{c} = excluded.{c}" for c in cols[1:])}
                         WHERE ({", ".join("f." + c for c in cols[1:])}) IS DISTINCT FROM ({", ".join("excluded." + c for c in cols[1:])})""")
    if codes:
        conn.execute(CODE_COUNTS.format(only="WHERE q.code = ANY(%s)"), (list(codes),))
    return out


def _set_mark(conn, name, rows, source_date):
    conn.execute("""INSERT INTO fdadevice.loads (name, rows, source_date, loaded) VALUES (%s, %s, %s, now())
                    ON CONFLICT (name) DO UPDATE SET rows = excluded.rows, source_date = excluded.source_date, loaded = now()""",
                 (name, rows, source_date))


def update(status=print, force=False) -> int:
    """The nightly command. 0: rows written, 9: nothing new."""
    lock = db.only_one("fdadevice")
    if lock is None:
        status("fdadevice: another loader is running")
        return 3
    try:
        r = fetch.get(INDEX, crawl=False, timeout=120)
        r.raise_for_status()
        export = {k: v["export_date"] for k, v in r.json()["results"]["device"].items()}
        stamps = {s: api(s, {"limit": 1})["meta"]["last_updated"] for s in SETS}
        today = dt.date.today()
        wrote, archive = {}, {}
        with db.connect() as conn:
            conn.execute("SET lock_timeout = '10s'")
            conn.execute(DDL)
            conn.commit()
            conn.execute("SET statement_timeout = '15min'")
            conn.commit()
            conn.autocommit = True          # nothing stays open while openFDA is read; the writes are one transaction below
            marks = {m[0]: m[1] for m in conn.execute("SELECT name, source_date FROM fdadevice.loads").fetchall()}
            changed = [s for s in SETS if force or marks.get(f"api:{s}") != stamps[s] or marks.get(s) != export[s]]
            batches = {}
            for s in changed:
                recs, suspects = gather(conn, s, today, status)
                gone = []
                if suspects:
                    gone, still = confirm_gone(s, suspects) if s != "classification" else (sorted(suspects), [])
                    recs += still
                    if s == "classification" and len(gone) > 350:
                        raise RuntimeError(f"fdadevice: {len(gone):,} product codes look removed, stopping")
                rows, raw = _rows(s, recs)
                status(f"fdadevice: {s}: {len(rows):,} records checked")
                batches[s] = (rows, gone)
                archive[s] = raw
            with conn.transaction():
                wrote = apply(conn, batches)
                for s in SETS:
                    n = conn.execute(f"SELECT count(*) FROM fdadevice.{TABLES[s][0]}").fetchone()[0]
                    _set_mark(conn, s, n, export[s])
                    _set_mark(conn, f"api:{s}", n, stamps[s])
        total = sum(sum(v) for v in wrote.values())
        for s, (a, c, d) in wrote.items():
            status(f"fdadevice: {s}: added {a:,}, changed {c:,}, removed {d:,}")
            if a + c:
                fetch.archive_bytes("fdadevice", f"delta-{s}-{today.isoformat()}.json.gz",
                                    gzip.compress(json.dumps(list(archive[s].values())).encode(), mtime=0), url=API.format(s), status=status)
        if not total:
            status(f"fdadevice: nothing new (openFDA: {', '.join(f'{s} {v}' for s, v in stamps.items())})")
        return 0 if total else 9
    finally:
        lock.close()


def _built() -> bool:
    with db.connect() as conn:
        return bool(conn.execute("SELECT to_regclass('fdadevice.clearances') IS NOT NULL").fetchone()[0]
                    and conn.execute("SELECT EXISTS (SELECT 1 FROM fdadevice.clearances)").fetchone()[0])


def main(argv=None) -> None:
    args = list(argv if argv is not None else sys.argv[1:])
    full = "--full" in args or bool(fetch.FROM_ARCHIVE)
    # once built, only the changes are read (the old "download load summarize --if-changed" line does the same)
    if not full and (not args or "update" in args or "download" in args or "load" in args) and _built():
        rc = update(force="--force" in args)
        if rc:
            sys.exit(rc)
        return
    args = [a for a in args if a != "update"]
    if not {"download", "load", "summarize"} & set(args):
        args += ["download", "load", "summarize"]
    if "download" in args:
        got = download()
        if "--if-changed" in args and not got:
            print("fdadevice: no new openFDA export")
            sys.exit(9)          # nothing new: not a failure (scripts/nightly.sh)
    if "load" in args:
        load()
    if "summarize" in args:
        summarize()


if __name__ == "__main__":
    main()
