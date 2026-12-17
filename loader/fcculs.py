"""FCC Universal Licensing System (ULS): radio licenses held by organizations, from the FCC's weekly complete license databases at
https://data.fcc.gov/download/pub/uls/complete/ (l_*.zip; U.S. government work, public domain; owner data queue #10, 2026-12-17).

Loaded: broadcast auxiliary (LMbcast), commercial and private land mobile (LMcomm, LMpriv), cellular, fixed microwave, paging, market-based/auction
licenses, MDS/ITFS and marine coast. NOT loaded: amateur radio, GMRS, ship and aircraft licenses, which are held by private individuals, and any
licensee whose record is an individual (applicant type I, or a first or last name filled in). Telephone numbers, e-mail addresses and street addresses
are never stored; city, state and ZIP are.

Raw zips in /bulk/fcc_uls. Schema fcc: licenses (one row per license), licensees (rolled up per FCC Registration Number or normalized name), loads.

Usage: python -m loader.fcculs [download] [load] [summarize] [--if-changed]
Refresh: Sundays; the zips' Last-Modified is checked and a changed group is re-read (the load takes about 15 minutes).
"""
from __future__ import annotations

import datetime as dt
import re
import subprocess
import sys
import urllib.request
from pathlib import Path

from loader import db

RAW = Path("/bulk/fcc_uls")
UA = "furp.org research michael@furp.org"
BASE = "https://data.fcc.gov/download/pub/uls/complete/"
GROUPS = {"LMbcast": "Broadcast auxiliary", "LMcomm": "Commercial land mobile", "LMpriv": "Private land mobile", "cell": "Cellular", "micro": "Fixed microwave",
          "paging": "Paging", "market": "Market-based and auction", "mdsitfs": "MDS and ITFS", "coast": "Marine coast"}
STATUS = {"A": "Active", "C": "Canceled", "E": "Expired", "L": "Pending legal status", "P": "Pending renewal", "T": "Terminated", "X": "Termination pending"}
LICENSE_PAGE = "https://wireless2.fcc.gov/UlsApp/UlsSearch/license.jsp?licKey="

DDL = """
CREATE SCHEMA IF NOT EXISTS fcc;
CREATE TABLE IF NOT EXISTS fcc.licenses (
    usi bigint PRIMARY KEY, call_sign text, grp text, service text, status text, grant_date date, expired date, canceled date, licensee text, name_norm text,
    frn text, ekey text, city text, state text, zip text);
CREATE INDEX IF NOT EXISTS fcc_lic_call ON fcc.licenses (call_sign);
CREATE INDEX IF NOT EXISTS fcc_lic_ekey ON fcc.licenses (ekey);
CREATE INDEX IF NOT EXISTS fcc_lic_name ON fcc.licenses (name_norm);
CREATE TABLE IF NOT EXISTS fcc.licensees (
    ekey text PRIMARY KEY, name text, name_norm text, frn text, state text, city text, licenses integer, active integer, bcast integer, comm integer, priv integer,
    cell integer, micro integer, paging integer, market integer, other integer, first_grant date, last_grant date, grants_2y integer);
CREATE INDEX IF NOT EXISTS fcc_le_name ON fcc.licensees (name_norm);
CREATE INDEX IF NOT EXISTS fcc_le_frn ON fcc.licensees (frn);
CREATE TABLE IF NOT EXISTS fcc.loads (name text PRIMARY KEY, rows integer, source_date text, loaded timestamptz);
"""


def _d(v):
    m = re.fullmatch(r"(\d\d)/(\d\d)/(\d{4})", (v or "").strip())
    if not m:
        return None
    try:
        return dt.date(int(m[3]), int(m[1]), int(m[2]))
    except ValueError:
        return None


def _s(v, n=200):
    v = (v or "").strip()
    return v[:n] or None


def org_norm(name):
    from loader.recalls import core
    c = core(name or "")
    return c[:200] if c and len(c) >= 3 else None


def _head(url):
    out = subprocess.run(["curl", "-sI", "-A", UA, url], capture_output=True, text=True, timeout=180).stdout
    m = re.search(r"(?im)^last-modified:\s*(.+?)\s*$", out)
    return m.group(1) if m else ""


def _fetch(url, dest):
    subprocess.run(["curl", "-sSL", "--fail", "-A", UA, "-o", str(dest), url], check=True, timeout=3600)


def download(status=print, force=False) -> dict:
    RAW.mkdir(parents=True, exist_ok=True)
    got = {}
    for g in GROUPS:
        url = f"{BASE}l_{g}.zip"
        z, stamp = RAW / f"l_{g}.zip", RAW / f"l_{g}.stamp"
        lm = _head(url)
        if not force and z.exists() and stamp.exists() and stamp.read_text() == lm:
            continue
        _fetch(url, z)
        d = RAW / g
        d.mkdir(exist_ok=True)
        subprocess.run(["unzip", "-oq", str(z), "HD.dat", "EN.dat", "-d", str(d)], check=True)
        stamp.write_text(lm)
        got[g] = lm
        status(f"fcc: {g} downloaded ({lm})")
    return got


def read_group(g):
    """Yield license rows for one file group: HD (license header) joined to its licensee entity (EN with type L)."""
    d = RAW / g
    hd = {}
    with open(d / "HD.dat", encoding="latin-1") as f:
        for line in f:
            p = line.rstrip("\r\n").split("|")
            if len(p) < 10 or p[0] != "HD":
                continue
            try:
                usi = int(p[1])
            except ValueError:
                continue
            hd[usi] = (p[4].strip(), p[5].strip(), p[6].strip(), _d(p[7]), _d(p[8]), _d(p[9]))
    with open(d / "EN.dat", encoding="latin-1") as f:
        for line in f:
            p = line.rstrip("\r\n").split("|")
            if len(p) < 24 or p[0] != "EN" or p[5].strip() != "L":
                continue
            try:
                usi = int(p[1])
            except ValueError:
                continue
            h = hd.get(usi)
            name = _s(p[7])
            if not h or not name:
                continue
            if p[23].strip() == "I" or p[8].strip() or p[10].strip():
                continue
            frn = _s(p[22], 10)
            nn = org_norm(name)
            ekey = frn if frn and frn.strip("0") else (nn or None)
            if not ekey:
                continue
            yield (usi, _s(h[0], 12), g, _s(h[2], 4), _s(h[1], 1), h[3], h[4], h[5], name, nn, frn, ekey, _s(p[16], 40),
                   (_s(p[17], 2) if re.fullmatch(r"[A-Za-z]{2}", p[17].strip()) else None), (_s(p[18], 10)))
            del hd[usi]


COLS = "usi,call_sign,grp,service,status,grant_date,expired,canceled,licensee,name_norm,frn,ekey,city,state,zip"


def load(status=print) -> None:
    with db.connect() as conn:
        conn.execute(DDL)
        conn.execute("SET statement_timeout = 0")
        conn.commit()
        conn.execute("DROP TABLE IF EXISTS fcc.licenses_new")
        conn.execute("CREATE TABLE fcc.licenses_new (LIKE fcc.licenses INCLUDING DEFAULTS)")
        conn.commit()
        total = 0
        for g in GROUPS:
            if not (RAW / g / "HD.dat").exists():
                continue
            n = 0
            with conn.cursor() as cur, cur.copy(f"COPY fcc.licenses_new ({COLS}) FROM STDIN") as cp:
                for row in read_group(g):
                    cp.write_row(row)
                    n += 1
            total += n
            conn.commit()
            status(f"fcc: {g}: {n:,} licenses")
        stamps = "|".join(f"{g}:{(RAW / f'l_{g}.stamp').read_text()}" for g in GROUPS if (RAW / f"l_{g}.stamp").exists())
        conn.execute("""INSERT INTO fcc.loads (name, rows, source_date, loaded) VALUES ('licenses', %s, %s, now())
                        ON CONFLICT (name) DO UPDATE SET rows = excluded.rows, source_date = excluded.source_date, loaded = now()""", (total, stamps))
        conn.commit()
        db.swap_table(conn, "fcc.licenses")
        conn.commit()


def summarize(status=print) -> None:
    with db.connect() as conn:
        conn.execute("SET statement_timeout = 0")
        conn.execute("DROP TABLE IF EXISTS fcc.licensees_new")
        conn.execute("CREATE TABLE fcc.licensees_new (LIKE fcc.licensees INCLUDING DEFAULTS)")
        conn.execute("""
            INSERT INTO fcc.licensees_new
            SELECT ekey, (array_agg(licensee ORDER BY (status = 'A') DESC, grant_date DESC NULLS LAST))[1], max(name_norm), max(frn),
                   (array_agg(state ORDER BY (status = 'A') DESC, grant_date DESC NULLS LAST))[1], (array_agg(city ORDER BY (status = 'A') DESC, grant_date DESC NULLS LAST))[1],
                   count(*)::int, count(*) FILTER (WHERE status = 'A')::int,
                   count(*) FILTER (WHERE status = 'A' AND grp = 'LMbcast')::int, count(*) FILTER (WHERE status = 'A' AND grp = 'LMcomm')::int,
                   count(*) FILTER (WHERE status = 'A' AND grp = 'LMpriv')::int, count(*) FILTER (WHERE status = 'A' AND grp = 'cell')::int,
                   count(*) FILTER (WHERE status = 'A' AND grp = 'micro')::int, count(*) FILTER (WHERE status = 'A' AND grp = 'paging')::int,
                   count(*) FILTER (WHERE status = 'A' AND grp = 'market')::int, count(*) FILTER (WHERE status = 'A' AND grp IN ('mdsitfs', 'coast'))::int,
                   min(grant_date) FILTER (WHERE grant_date >= DATE '1900-01-01'), max(grant_date) FILTER (WHERE grant_date <= current_date), count(*) FILTER (WHERE grant_date BETWEEN current_date - 730 AND current_date)::int
            FROM fcc.licenses GROUP BY ekey""")
        conn.commit()
        db.swap_table(conn, "fcc.licensees")
        conn.commit()
        n = conn.execute("SELECT count(*) FROM fcc.licensees").fetchone()[0]
    status(f"fcc: {n:,} licensees")


def main(argv=None) -> None:
    args = list(argv if argv is not None else sys.argv[1:]) or ["download", "load", "summarize"]
    if "download" in args:
        got = download(force="--force" in args)
        if "--if-changed" in args and not got:
            print("fcc: files unchanged")
            sys.exit(1)
    if "load" in args:
        load()
    if "summarize" in args:
        summarize()


if __name__ == "__main__":
    main()
