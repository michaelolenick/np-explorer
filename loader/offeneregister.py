"""German companies and officers: OffeneRegister.de, the open dump of the Handelsregister (owner request 2026-12-20).

SOURCE CHAIN (kept on every row and shown on every page): the courts' register announcements, published until 1 Aug 2022 on
handelsregisterbekanntmachungen.de (and, to a lesser extent, the search listings of handelsregister.de) -> collected by OpenCorporates
between June 2017 and January 2019 -> published by OpenCorporates and the Open Knowledge Foundation Deutschland as
https://daten.offeneregister.de/de_companies_ocdata.jsonl.bz2 (Creative Commons Attribution 4.0: credit OpenCorporates). The file is a
2017-2019 snapshot; it does not say what happened later. Per the file's terms the dataset must not be called "Handelsregister": we say OffeneRegister.
handelsregisterbekanntmachungen.de itself was shut down on 1 Aug 2022 (DiRUG) and no longer answers.

  python -m loader.offeneregister download   fetch the dump once (loader.fetch: polite, archived in furp-raw)
  python -m loader.offeneregister load       stream it into schema de_reg (company, officer), then index
  python -m loader.offeneregister summarize  de_reg.meta counts
Run it as a daemon: ~/claude_scripts/daemon.sh de-load python -m loader.offeneregister load
"""
from __future__ import annotations

import bz2
import io
import json
import re
import sys
from pathlib import Path

from loader import db, fetch
from loader.recalls import core

DIR = Path("/bulk/offeneregister")
FILE = DIR / "de_companies_ocdata.jsonl.bz2"
URL = "https://daten.offeneregister.de/de_companies_ocdata.jsonl.bz2"
SOURCE = ("OffeneRegister.de (OpenCorporates, CC BY 4.0), from court register announcements 2017-2019 "
          "(handelsregisterbekanntmachungen.de, handelsregister.de)")

DDL = """
CREATE SCHEMA IF NOT EXISTS de_reg;
DROP TABLE IF EXISTS de_reg.company, de_reg.officer CASCADE;
CREATE TABLE de_reg.company (
  company_number text PRIMARY KEY, name text, name_core text, status text, register_art text, register_nr text, registrar text,
  federal_state text, registered_office text, address text, postal text, retrieved date, native_number text);
CREATE TABLE de_reg.officer (
  id bigserial PRIMARY KEY, company_number text, name text, lastname text, firstname text, pkey text, position text,
  start_date date, end_date date, otype text, city text, flag text);
"""
INDEX = """
CREATE INDEX IF NOT EXISTS company_core ON de_reg.company (name_core);
CREATE INDEX IF NOT EXISTS company_trgm ON de_reg.company USING gin (lower(name) gin_trgm_ops);
CREATE INDEX IF NOT EXISTS company_office ON de_reg.company (registered_office);
CREATE INDEX IF NOT EXISTS officer_company ON de_reg.officer (company_number);
CREATE INDEX IF NOT EXISTS officer_pkey ON de_reg.officer (pkey);
CREATE INDEX IF NOT EXISTS officer_trgm ON de_reg.officer USING gin (lower(name) gin_trgm_ops);
"""
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _d(v):
    v = (v or "").strip() if isinstance(v, str) else None
    if v and _DATE.match(v):
        y, m, d = int(v[:4]), int(v[5:7]), int(v[8:10])
        if 1800 <= y <= 2100 and 1 <= m <= 12 and 1 <= d <= 31:
            return v
    return None


def person_key(first: str, last: str) -> str:
    """lastname|first given name, lower case: 'Marcel R Oosenbrugh' and 'Marcel Robert Oosenbrugh' share it."""
    f = re.sub(r"[^a-zäöüß ]", "", (first or "").lower()).split()
    l = re.sub(r"[^a-zäöüß\- ]", "", (last or "").lower()).strip()
    return f"{l}|{f[0] if f else ''}" if l else ""


def split_name(name: str, first: str | None, last: str | None) -> tuple[str, str]:
    if last:
        return (first or "").strip(), last.strip()
    parts = (name or "").replace(",", " ").split()
    return (" ".join(parts[:-1]), parts[-1]) if len(parts) >= 2 else ("", parts[0] if parts else "")


def download() -> bool:
    DIR.mkdir(parents=True, exist_ok=True)
    r = fetch.download(URL, FILE, source="offeneregister", heavy=True, status=print)
    return not r.deferred


def _esc(v) -> str:
    return r"\N" if v is None else str(v).replace("\\", "\\\\").replace("\t", " ").replace("\n", " ").replace("\r", " ")


def load() -> None:
    if not FILE.exists():
        raise SystemExit("run download first")
    with db.connect(autocommit=True) as conn, db.connect(autocommit=True) as conn2:
        conn.execute(DDL)
        n = no = 0
        with conn.cursor().copy("COPY de_reg.company (company_number, name, name_core, status, register_art, register_nr, registrar, federal_state,"
                                " registered_office, address, postal, retrieved, native_number) FROM STDIN") as cc, \
             conn2.cursor().copy("COPY de_reg.officer (company_number, name, lastname, firstname, pkey, position, start_date, end_date, otype, city, flag)"
                                " FROM STDIN") as co:
            seen = set()
            with bz2.open(FILE, "rt", encoding="utf-8") as f:
                for line in f:
                    try:
                        d = json.loads(line)
                    except ValueError:
                        continue
                    num = d.get("company_number")
                    if not num or num in seen:
                        continue
                    seen.add(num)
                    a = d.get("all_attributes") or {}
                    addr = d.get("registered_address") or ""
                    pm = re.search(r"\b(\d{5})\b", addr)
                    cc.write("\t".join(_esc(x) for x in (
                        num, d.get("name"), core(d.get("name") or "")[:200], d.get("current_status"), a.get("_registerArt"), a.get("_registerNummer"),
                        a.get("registrar"), a.get("federal_state"), a.get("registered_office"), addr.rstrip("."), pm.group(1) if pm else None,
                        _d((d.get("retrieved_at") or "")[:10]), a.get("native_company_number"))) + "\n")
                    n += 1
                    for o in d.get("officers") or []:
                        oa = o.get("other_attributes") or {}
                        fn, ln = split_name(o.get("name") or "", oa.get("firstname"), oa.get("lastname"))
                        co.write("\t".join(_esc(x) for x in (
                            num, o.get("name"), ln, fn, person_key(fn, ln) if (o.get("type") or "person") == "person" else None,
                            o.get("position"), _d(o.get("start_date")), _d(o.get("end_date")), o.get("type"), oa.get("city"), oa.get("flag"))) + "\n")
                        no += 1
                    if n % 500000 == 0:
                        print(f"offeneregister: {n} companies, {no} officers", flush=True)
        print(f"offeneregister: loaded {n} companies, {no} officers; indexing", flush=True)
        conn.execute(INDEX)
        conn.execute("ANALYZE de_reg.company")
        conn.execute("ANALYZE de_reg.officer")
        summarize(conn)


def summarize(conn=None) -> None:
    own = conn is None
    conn = conn or db.connect(autocommit=True)
    conn.execute("CREATE TABLE IF NOT EXISTS de_reg.meta (key text PRIMARY KEY, value text)")
    q = lambda s: conn.execute(s).fetchone()[0] if not hasattr(conn.execute(s).fetchone(), "keys") else list(conn.execute(s).fetchone().values())[0]
    vals = {"n_companies": q("SELECT count(*) FROM de_reg.company"), "n_officers": q("SELECT count(*) FROM de_reg.officer"),
            "n_people": q("SELECT count(DISTINCT pkey) FROM de_reg.officer WHERE pkey <> ''"),
            "source": SOURCE, "snapshot": "June 2017 - January 2019"}
    for k, v in vals.items():
        conn.execute("INSERT INTO de_reg.meta VALUES (%s, %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (k, str(v)))
    print(vals, flush=True)
    if own:
        conn.close()


if __name__ == "__main__":
    for step in sys.argv[1:] or ["download", "load"]:
        {"download": download, "load": load, "summarize": summarize}[step]()
