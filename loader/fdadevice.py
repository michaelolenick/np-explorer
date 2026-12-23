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

Usage: .venv/bin/python -m loader.fdadevice [download] [load] [summarize]
Refresh: openFDA republishes weekly; the nightly job checks every Sunday and reloads when the export date changed.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import sys
import zipfile
from pathlib import Path

from loader import db, fetch

RAW = Path("/bulk/fda_device")
INDEX = "https://api.fda.gov/download.json"
SETS = ("510k", "recall", "enforcement", "classification")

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
        r = fetch.download(idx[s]["partitions"][0]["file"], z, source="fdadevice", status=status)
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


def load(status=print) -> None:
    """Loads into fdadevice.<table>_new tables and swaps them in (db.swap_table), so pages keep working during the load."""
    with db.connect() as conn:
        conn.execute(DDL)
        conn.execute("SET statement_timeout = 0")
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
        for t in ("clearances", "recalls", "enforcement", "product_codes", "recall_k"):
            db.swap_table(conn, f"fdadevice.{t}")
        conn.commit()


def summarize(status=print) -> None:
    """product_codes counts and fdadevice.firms: one row per normalized firm name, clearances and recalls."""
    with db.connect() as conn:
        conn.execute(DDL)
        conn.execute("SET statement_timeout = 0")
        conn.execute("DROP TABLE IF EXISTS fdadevice.firms_new")
        conn.execute("""
            CREATE TABLE fdadevice.firms_new AS
            WITH a AS (SELECT applicant_norm AS key, applicant AS name, state, 1 AS cl, 0 AS rc, 0 AS c1, NULL::text AS ev, decision_date AS cd, NULL::date AS rd
                       FROM fdadevice.clearances WHERE applicant_norm IS NOT NULL),
                 b AS (SELECT firm_norm, firm, state, 0, 1, (classification = 'Class I')::int, event_number, NULL::date, initiated
                       FROM fdadevice.recalls WHERE firm_norm IS NOT NULL),
                 u AS (SELECT * FROM a UNION ALL SELECT * FROM b)
            SELECT key, (array_agg(name ORDER BY length(name)) FILTER (WHERE name IS NOT NULL))[1] AS name,
                   mode() WITHIN GROUP (ORDER BY state) AS state,
                   sum(cl)::int AS clearances, sum(rc)::int AS recall_products, count(DISTINCT ev)::int AS recall_events,
                   count(DISTINCT ev) FILTER (WHERE c1 = 1)::int AS class1_events,
                   min(cd) AS first_clearance, max(cd) AS last_clearance, max(rd) AS last_recall
            FROM u GROUP BY key""")
        conn.commit()
        db.swap_table(conn, "fdadevice.firms")
        conn.commit()
        conn.execute("""UPDATE fdadevice.product_codes p SET
                        clearances = (SELECT count(*) FROM fdadevice.clearances c WHERE c.product_code = p.code),
                        recalls = (SELECT count(DISTINCT r.event_number) FROM fdadevice.recalls r WHERE r.product_code = p.code)""")
        conn.commit()
        n = conn.execute("SELECT count(*) FROM fdadevice.firms").fetchone()[0]
    status(f"fdadevice: {n:,} firms")


def main(argv=None) -> None:
    args = list(argv if argv is not None else sys.argv[1:]) or ["download", "load", "summarize"]
    if "download" in args:
        got = download()
        if "--if-changed" in args and not got:
            print("fdadevice: no new openFDA export")
            sys.exit(3)          # nothing new: not a failure (scripts/nightly.sh)
    if "load" in args:
        load()
    if "summarize" in args:
        summarize()


if __name__ == "__main__":
    main()
