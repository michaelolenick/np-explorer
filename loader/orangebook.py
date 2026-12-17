"""FDA Orange Book (Approved Drug Products with Therapeutic Equivalence Evaluations): drug products, the patents and the exclusivity
listed for them, from the FDA's official Orange Book data files (owner, 2026-12-17 data queue #5). Public domain.

Source: https://www.fda.gov/drugs/drug-approvals-and-databases/orange-book-data-files , the zip at https://www.fda.gov/media/76860/download
(products.txt, patent.txt, exclusivity.txt, tilde-delimited), kept in /bulk/orangebook.

Schema orangebook:
  products (appl_type, appl_no, product_no), patents, exclusivity, applications (one row per N or A application: products, patents, last patent expiry),
  applicants (one row per normalized applicant name), loads

Usage: .venv/bin/python -m loader.orangebook [download] [load] [summarize] [--if-changed]
Refresh: the FDA updates the files monthly; the nightly job checks on Sundays (Last-Modified) and reloads when the file changed.
"""

from __future__ import annotations

import csv
import datetime as dt
import re
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

from loader import db

RAW = Path("/bulk/orangebook")
URL = "https://www.fda.gov/media/76860/download"
UA = "furp.org research michael@furp.org"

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


def _remote_date() -> str:
    req = urllib.request.Request(URL, method="HEAD", headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.headers.get("Last-Modified", "") + "|" + r.headers.get("Content-Disposition", "")


def download(status=print) -> dict:
    RAW.mkdir(parents=True, exist_ok=True)
    meta = RAW / "orangebook.date"
    stamp = _remote_date()
    if meta.exists() and meta.read_text() == stamp and (RAW / "products.txt").exists():
        return {}
    z = RAW / "EOBZIP.zip"
    subprocess.run(["curl", "-sfL", "-A", UA, "-o", str(z), URL], check=True)
    with zipfile.ZipFile(z) as zf:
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


def load(status=print) -> None:
    with db.connect() as conn:
        conn.execute(DDL)
        conn.execute("SET statement_timeout = 0")
        conn.commit()
        for t in ("products", "patents", "exclusivity"):
            conn.execute(f"DROP TABLE IF EXISTS orangebook.{t}_new")
            conn.execute(f"CREATE TABLE orangebook.{t}_new (LIKE orangebook.{t} INCLUDING DEFAULTS)")
        seen = set()

        def prods():
            for r in _rows(RAW / "products.txt"):
                x = product_row(r)
                if x and x[:3] not in seen:
                    seen.add(x[:3])
                    yield x
        n = _copy(conn, "orangebook.products_new", "appl_type,appl_no,product_no,ingredient,dosage_form,route,trade_name,applicant,applicant_full,applicant_norm,strength,te_code,approval_date,pre_1982,rld,rs,ptype", prods())
        _mark(conn, "products", n)
        status(f"orangebook: products: {n:,}")
        n = _copy(conn, "orangebook.patents_new", "appl_type,appl_no,product_no,patent_no,expires,substance,product,use_code,delisted,submitted",
                  (patent_row(r) for r in _rows(RAW / "patent.txt")))
        _mark(conn, "patents", n)
        status(f"orangebook: patent listings: {n:,}")
        n = _copy(conn, "orangebook.exclusivity_new", "appl_type,appl_no,product_no,code,expires", (exclusivity_row(r) for r in _rows(RAW / "exclusivity.txt")))
        _mark(conn, "exclusivity", n)
        status(f"orangebook: exclusivity: {n:,}")
        conn.commit()
        for t in ("products", "patents", "exclusivity"):
            db.swap_table(conn, f"orangebook.{t}")
        conn.commit()


def summarize(status=print) -> None:
    with db.connect() as conn:
        conn.execute(DDL)
        conn.execute("SET statement_timeout = 0")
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
        db.swap_table(conn, "orangebook.applications")
        conn.execute("DROP TABLE IF EXISTS orangebook.applicants_new")
        conn.execute("""
            CREATE TABLE orangebook.applicants_new AS
            SELECT a.applicant_norm AS key, (array_agg(a.applicant_full ORDER BY length(a.applicant_full)))[1] AS name, count(*)::int AS applications,
                   sum(a.products)::int AS products, sum(a.active_products)::int AS active_products, sum(a.patents)::int AS patents,
                   max(a.last_patent_expiry) AS last_patent_expiry
            FROM orangebook.applications a WHERE a.applicant_norm IS NOT NULL GROUP BY a.applicant_norm""")
        conn.commit()
        db.swap_table(conn, "orangebook.applicants")
        conn.commit()
        n = conn.execute("SELECT count(*) FROM orangebook.applicants").fetchone()[0]
    status(f"orangebook: {n:,} applicants")


def main(argv=None) -> None:
    args = list(argv if argv is not None else sys.argv[1:]) or ["download", "load", "summarize"]
    if "download" in args:
        got = download()
        if "--if-changed" in args and not got:
            print("orangebook: no new file")
            sys.exit(1)
    if "load" in args:
        load()
    if "summarize" in args:
        summarize()


if __name__ == "__main__":
    main()
