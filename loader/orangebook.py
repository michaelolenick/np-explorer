"""FDA Orange Book (Approved Drug Products with Therapeutic Equivalence Evaluations): drug products, the patents and the exclusivity
listed for them, from the FDA's official Orange Book data files (owner, 2026-12-17 data queue #5). Public domain.

Source: https://www.fda.gov/drugs/drug-approvals-and-databases/orange-book-data-files , the zip at https://www.fda.gov/media/76860/download
(products.txt, patent.txt, exclusivity.txt, tilde-delimited), kept in /bulk/orangebook.

Schema orangebook:
  products (appl_type, appl_no, product_no), patents, exclusivity, applications (one row per N or A application: products, patents, last patent expiry),
  applicants (one row per normalized applicant name), loads

Usage: .venv/bin/python -m loader.orangebook [update] [--force]      nightly
       .venv/bin/python -m loader.orangebook download | load | summarize
Refresh (owner, 2026-12-27): the FDA publishes one whole zip (monthly, no change feed). `update` compares its Last-Modified with what
the database holds; a newer file is written as differences only (nothing emptied or swapped). Exit 9: nothing new.
"""

from __future__ import annotations

import csv
import datetime as dt
import re
import sys
import zipfile
from email.utils import parsedate_to_datetime
from pathlib import Path

from loader import db, fetch
from loader.source import SourceDown

RAW = Path("/bulk/orangebook")
URL = "https://www.fda.gov/media/76860/download"

DDL = """
CREATE SCHEMA IF NOT EXISTS orangebook;
CREATE TABLE IF NOT EXISTS orangebook.products (
    appl_type text NOT NULL, appl_no text NOT NULL, product_no text NOT NULL, ingredient text, dosage_form text, route text, trade_name text,
    applicant text, applicant_full text, applicant_norm text, strength text, te_code text, approval_date date, pre_1982 boolean, rld boolean, rs boolean,
    ptype text, PRIMARY KEY (appl_type, appl_no, product_no));
CREATE INDEX IF NOT EXISTS ob_prod_app ON orangebook.products (applicant_norm);
CREATE INDEX IF NOT EXISTS ob_prod_ing ON orangebook.products (upper(ingredient) text_pattern_ops);
CREATE INDEX IF NOT EXISTS ob_prod_trade ON orangebook.products (upper(trade_name) text_pattern_ops);
CREATE TABLE IF NOT EXISTS orangebook.patents (
    appl_type text NOT NULL, appl_no text NOT NULL, product_no text NOT NULL, patent_no text NOT NULL, expires date, substance boolean, product boolean,
    use_code text, delisted boolean, submitted date);
CREATE INDEX IF NOT EXISTS ob_pat_no ON orangebook.patents (patent_no);
CREATE INDEX IF NOT EXISTS ob_pat_app ON orangebook.patents (appl_type, appl_no);
CREATE INDEX IF NOT EXISTS ob_pat_exp ON orangebook.patents (expires);
CREATE TABLE IF NOT EXISTS orangebook.exclusivity (
    appl_type text NOT NULL, appl_no text NOT NULL, product_no text NOT NULL, code text NOT NULL, expires date);
CREATE INDEX IF NOT EXISTS ob_exc_app ON orangebook.exclusivity (appl_type, appl_no);
CREATE INDEX IF NOT EXISTS ob_exc_exp ON orangebook.exclusivity (expires);
CREATE TABLE IF NOT EXISTS orangebook.applications (
    key text PRIMARY KEY, appl_type text, appl_no text, trade_name text, ingredient text, applicant_norm text, applicant_full text, products integer,
    active_products integer, patents integer, last_patent_expiry date, first_approval date, last_exclusivity date, rld boolean);
CREATE INDEX IF NOT EXISTS ob_apps_pat ON orangebook.applications (patents DESC);
CREATE TABLE IF NOT EXISTS orangebook.applicants (
    key text PRIMARY KEY, name text, applications integer, products integer, active_products integer, patents integer, last_patent_expiry date);
CREATE INDEX IF NOT EXISTS ob_appl_k ON orangebook.applicants (key text_pattern_ops);
CREATE TABLE IF NOT EXISTS orangebook.loads (name text PRIMARY KEY, rows integer, source_date text, loaded timestamptz);
"""

EXCLUSIVITY = {"NCE": "New chemical entity (5 years)", "NP": "New product (3 years)", "NPP": "New patient population", "ODE": "Orphan drug exclusivity (7 years)",
               "PED": "Pediatric exclusivity (adds 6 months)", "GAIN": "Generating Antibiotic Incentives Now (adds 5 years)", "PC": "Patent challenge (180 days)",
               "CGT": "Competitive generic therapy (180 days)", "I": "New indication", "D": "New dosage form", "M": "Miscellaneous", "NDF": "New dosage form",
               "NS": "New strength", "NR": "New ratio", "NC": "New combination"}


def exclusivity_label(code: str | None) -> str | None:
    base = re.split(r"[-*]", code or "")[0]
    return EXCLUSIVITY.get(base)


def _s(v, n=300):
    v = (v or "").strip()
    return v[:n] or None


def _d(v):
    v = (v or "").strip()
    for fmt in ("%b %d, %Y", "%B %d, %Y"):
        try:
            return dt.datetime.strptime(v, fmt).date()
        except ValueError:
            pass
    return None


def _yn(v):
    v = (v or "").strip().upper()
    return True if v in ("Y", "YES") else False if v in ("N", "NO") else None


def org_norm(name):
    from loader.recalls import core
    c = core(name or "")
    return c[:200] if c and len(c) >= 3 else None


def _rows(path: Path):
    with open(path, encoding="latin-1", newline="") as f:
        yield from csv.DictReader(f, delimiter="~", quoting=csv.QUOTE_NONE)


def _when(stamp: str) -> dt.datetime:
    return parsedate_to_datetime(stamp)


def published() -> str:
    lm = fetch.head(URL).get("last-modified")
    if not lm:
        raise SourceDown("orangebook: the FDA gives no Last-Modified for the data file")
    return lm


def held_date(conn) -> str | None:
    r = conn.execute("SELECT source_date FROM orangebook.loads WHERE name = 'products'").fetchone()
    return r[0] if r else None


def download(status=print, force=False) -> dict:
    RAW.mkdir(parents=True, exist_ok=True)
    meta = RAW / "orangebook.date"
    z = RAW / "EOBZIP.zip"
    stamp = published()
    if not force and meta.exists() and meta.read_text() == stamp and (RAW / "products.txt").exists():
        return {}
    # always fetched: the servers share fetch history, so "unchanged" could mean the other one has it
    r = fetch.download(URL, z, source="orangebook", force=not fetch.FROM_ARCHIVE, status=status)
    if r.deferred:
        status("orangebook: download deferred to a quieter hour; nothing new this run")
        return {}
    if r.path is None or not r.path.exists():
        raise RuntimeError("orangebook: the file is not available")
    stamp = r.last_modified or stamp
    with zipfile.ZipFile(r.path) as zf:
        zf.extractall(RAW)
    meta.write_text(stamp)
    status(f"orangebook: downloaded {stamp}")
    return {"orangebook": stamp}


def product_row(r):
    t, n, p = _s(r.get("Appl_Type"), 2), _s(r.get("Appl_No"), 8), _s(r.get("Product_No"), 4)
    if not (t and n and p):
        return None
    ad = (r.get("Approval_Date") or "").strip()
    df = (r.get("DF;Route") or "")
    form, _, route = df.partition(";")
    full = _s(r.get("Applicant_Full_Name"), 200)
    return (t, n, p, _s(r.get("Ingredient"), 300), _s(form, 100), _s(route, 100), _s(r.get("Trade_Name"), 200), _s(r.get("Applicant"), 40), full,
            org_norm(full or r.get("Applicant")), _s(r.get("Strength"), 200), _s(r.get("TE_Code"), 12), _d(ad), ad.lower().startswith("approved prior"),
            _yn(r.get("RLD")), _yn(r.get("RS")), _s(r.get("Type"), 8))


def patent_row(r):
    t, n, p, pn = _s(r.get("Appl_Type"), 2), _s(r.get("Appl_No"), 8), _s(r.get("Product_No"), 4), _s(r.get("Patent_No"), 20)
    if not (t and n and p and pn):
        return None
    return (t, n, p, pn, _d(r.get("Patent_Expire_Date_Text")), _yn(r.get("Drug_Substance_Flag")), _yn(r.get("Drug_Product_Flag")),
            _s(r.get("Patent_Use_Code"), 12), _yn(r.get("Delist_Flag")), _d(r.get("Submission_Date")))


def exclusivity_row(r):
    t, n, p, c = _s(r.get("Appl_Type"), 2), _s(r.get("Appl_No"), 8), _s(r.get("Product_No"), 4), _s(r.get("Exclusivity_Code"), 12)
    if not (t and n and p and c):
        return None
    return (t, n, p, c, _d(r.get("Exclusivity_Date")))


def _copy(conn, table, cols, rows) -> int:
    n = 0
    with conn.cursor() as cur, cur.copy(f"COPY {table} ({cols}) FROM STDIN") as cp:
        for row in rows:
            if row:
                cp.write_row(row)
                n += 1
    return n


def _mark(conn, name, rows):
    f = RAW / "orangebook.date"
    conn.execute("""INSERT INTO orangebook.loads (name, rows, source_date, loaded) VALUES (%s, %s, %s, now())
                    ON CONFLICT (name) DO UPDATE SET rows = excluded.rows, source_date = excluded.source_date, loaded = now()""",
                 (name, rows, f.read_text().split("|")[0] if f.exists() else None))


def refuse_old(held: str | None) -> None:
    """Never load a local file older than what the database holds (each server keeps its own files)."""
    meta = RAW / "orangebook.date"
    have = meta.read_text() if meta.exists() else ""
    if not have or (not fetch.FROM_ARCHIVE and held and _when(have) < _when(held)):
        raise RuntimeError(f"orangebook: the file here is from {have or 'an unknown date'}, the database holds {held}: run download first")


def load(status=print) -> int:
    """Writes the files' differences into products, patents and exclusivity. Returns rows written or removed."""
    with db.connect() as conn:
        conn.execute("SET lock_timeout = '10s'")
        conn.execute(DDL)
        conn.execute("SET statement_timeout = '15min'")
        refuse_old(held_date(conn))
        conn.execute("DROP TABLE IF EXISTS orangebook.products_new")
        conn.execute("CREATE TABLE orangebook.products_new (LIKE orangebook.products INCLUDING DEFAULTS)")
        seen = set()

        def prods():
            for r in _rows(RAW / "products.txt"):
                x = product_row(r)
                if x and x[:3] not in seen:
                    seen.add(x[:3])
                    yield x
        n = _copy(conn, "orangebook.products_new", "appl_type,appl_no,product_no,ingredient,dosage_form,route,trade_name,applicant,applicant_full,applicant_norm,strength,te_code,approval_date,pre_1982,rld,rs,ptype", prods())
        held = conn.execute("SELECT count(*) FROM orangebook.products").fetchone()[0]
        if not n or n < 0.8 * held:
            raise RuntimeError(f"orangebook: the new file has {n:,} products, {held:,} are loaded; nothing changed")
        gone, put = db.merge_table(conn, "orangebook.products", "appl_type, appl_no, product_no")
        total = gone + put
        _mark(conn, "products", n)
        status(f"orangebook: products: {n:,}, {put:,} written, {gone:,} removed")
        for name, table, cols, path, make in (
                ("patents", "orangebook.patents", "appl_type,appl_no,product_no,patent_no,expires,substance,product,use_code,delisted,submitted", "patent.txt", patent_row),
                ("exclusivity", "orangebook.exclusivity", "appl_type,appl_no,product_no,code,expires", "exclusivity.txt", exclusivity_row)):
            rows = [x for x in (make(r) for r in _rows(RAW / path)) if x]
            new, gone = db.write_differences(conn, table, cols.split(","), rows)
            total += new + gone
            _mark(conn, name, len(rows))
            status(f"orangebook: {name}: {len(rows):,}, {new:,} written, {gone:,} removed")
        conn.commit()
    return total


def summarize(status=print) -> None:
    with db.connect() as conn:
        conn.execute("SET lock_timeout = '10s'")
        conn.execute(DDL)
        conn.execute("SET statement_timeout = '15min'")
        conn.execute("DROP TABLE IF EXISTS orangebook.applications_new")
        conn.execute("""
            CREATE TABLE orangebook.applications_new AS
            SELECT p.appl_type || '-' || p.appl_no AS key, p.appl_type, p.appl_no,
                   (array_agg(p.trade_name ORDER BY p.product_no))[1] AS trade_name, (array_agg(p.ingredient ORDER BY p.product_no))[1] AS ingredient,
                   (array_agg(p.applicant_norm ORDER BY p.product_no))[1] AS applicant_norm, (array_agg(p.applicant_full ORDER BY p.product_no))[1] AS applicant_full,
                   count(*)::int AS products, count(*) FILTER (WHERE p.ptype <> 'DISCN')::int AS active_products,
                   coalesce((SELECT count(DISTINCT t.patent_no) FROM orangebook.patents t WHERE t.appl_type = p.appl_type AND t.appl_no = p.appl_no), 0)::int AS patents,
                   (SELECT max(t.expires) FROM orangebook.patents t WHERE t.appl_type = p.appl_type AND t.appl_no = p.appl_no) AS last_patent_expiry,
                   min(p.approval_date) AS first_approval,
                   (SELECT max(e.expires) FROM orangebook.exclusivity e WHERE e.appl_type = p.appl_type AND e.appl_no = p.appl_no) AS last_exclusivity,
                   bool_or(p.rld) AS rld
            FROM orangebook.products p GROUP BY p.appl_type, p.appl_no""")
        conn.commit()
        db.merge_table(conn, "orangebook.applications", "key")
        conn.execute("DROP TABLE IF EXISTS orangebook.applicants_new")
        conn.execute("""
            CREATE TABLE orangebook.applicants_new AS
            SELECT a.applicant_norm AS key, (array_agg(a.applicant_full ORDER BY length(a.applicant_full), a.applicant_full))[1] AS name, count(*)::int AS applications,
                   sum(a.products)::int AS products, sum(a.active_products)::int AS active_products, sum(a.patents)::int AS patents,
                   max(a.last_patent_expiry) AS last_patent_expiry
            FROM orangebook.applications a WHERE a.applicant_norm IS NOT NULL GROUP BY a.applicant_norm""")
        conn.commit()
        db.merge_table(conn, "orangebook.applicants", "key")
        conn.commit()
        n = conn.execute("SELECT count(*) FROM orangebook.applicants").fetchone()[0]
    status(f"orangebook: {n:,} applicants")


def update(status=print, force=False) -> int:
    """The nightly command. 0: rows written, 9: nothing new."""
    lock = db.only_one("orangebook")
    if lock is None:
        status("orangebook: another loader is running")
        return 3
    try:
        live = published()
        with db.connect() as conn:
            conn.execute("SET lock_timeout = '10s'")
            conn.execute(DDL)
            held = held_date(conn)
        n = 0
        if force or not held or _when(live) > _when(held):
            download(status, force=force)
            meta = RAW / "orangebook.date"
            if not meta.exists() or _when(meta.read_text()) < _when(live):
                return 9                        # deferred: tried again next run
            n = load(status)
            if n:
                summarize(status)
        with db.connect() as conn:       # a successful look, new data or not
            _mark_check(conn, n, live)
        status(f"orangebook: {n:,} rows written or removed (FDA file of {live})")
        return 0 if n else 9
    finally:
        lock.close()


def _mark_check(conn, rows, source_date):
    conn.execute("""INSERT INTO orangebook.loads (name, rows, source_date, loaded) VALUES ('check', %s, %s, now())
                    ON CONFLICT (name) DO UPDATE SET rows = excluded.rows, source_date = excluded.source_date, loaded = now()""", (rows, source_date))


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
