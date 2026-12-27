"""EPA UCMR (Unregulated Contaminant Monitoring Rule): what public water systems found when they tested their drinking water for contaminants
EPA does not yet regulate, including PFAS (UCMR 5, 2023 to 2025), from the occurrence data files at
https://www.epa.gov/dwucmr/occurrence-data-unregulated-contaminant-monitoring-rule (U.S. government work, public domain; owner data queue #9, 2026-12-17).
UCMR 3 (2013-2015) and UCMR 4 (2018-2020) are loaded alongside; UCMR 1 and 2 predate the PFAS testing and use another layout.

Raw zips in /bulk/ucmr. Sample rows are rolled up per water system, round and contaminant (samples, detections, highest value), so the 4 million
sample lines become about a million rows. Schema ucmr: systems (pwsid), results (pwsid, round, contaminant), loads.

Usage: python -m loader.ucmr [update] [--force]        nightly
       python -m loader.ucmr download | load | summarize
Refresh (owner, 2026-12-27): EPA publishes whole zips only. `update` compares their Last-Modified with what the database holds; a newer
file is written as differences only (nothing emptied or swapped). Exit 9: nothing new.
"""
from __future__ import annotations

import csv
import datetime as dt
import re
import subprocess
import sys
from email.utils import parsedate_to_datetime
from pathlib import Path

from loader import db, fetch

RAW = Path("/bulk/ucmr")
ZIPS = {3: "https://www.epa.gov/system/files/other-files/2024-04/ucmr3-occurrence-data.zip",
        4: "https://www.epa.gov/system/files/other-files/2024-04/ucmr4-occurrence-data.zip",
        5: "https://www.epa.gov/system/files/other-files/2023-08/ucmr5-occurrence-data.zip"}
PAGE = "https://www.epa.gov/dwucmr/occurrence-data-unregulated-contaminant-monitoring-rule"
PFAS = {"PFOA", "PFOS", "PFNA", "PFHxS", "PFHpA", "PFBS", "PFBA", "PFDA", "PFDoA", "PFHxA", "PFHpS", "PFPeA", "PFPeS", "PFUnA", "PFTA", "PFTrDA", "NMeFOSAA", "NEtFOSAA",
        "HFPO-DA", "ADONA", "9Cl-PF3ONS", "11Cl-PF3OUdS", "PFEESA", "PFMPA", "PFMBA", "NFDHA", "4:2 FTS", "6:2 FTS", "8:2 FTS"}

DDL = """
CREATE SCHEMA IF NOT EXISTS ucmr;
CREATE TABLE IF NOT EXISTS ucmr.systems (
    pwsid text PRIMARY KEY, name text, name_norm text, size text, state text, region text, zips text[], rounds integer[],
    pfas_detected integer DEFAULT 0, pfas_samples integer DEFAULT 0, pfoa_max numeric, pfos_max numeric, pfhxs_max numeric, pfna_max numeric, genx_max numeric,
    pfas_total_max numeric, lithium_max numeric, last_sample date);
CREATE INDEX IF NOT EXISTS ucmr_sys_name ON ucmr.systems (name_norm);
CREATE INDEX IF NOT EXISTS ucmr_sys_state ON ucmr.systems (state);
CREATE TABLE IF NOT EXISTS ucmr.results (
    pwsid text, round integer, contaminant text, pfas boolean, mrl numeric, units text, samples integer, detects integer, max_value numeric, last_date date,
    PRIMARY KEY (pwsid, round, contaminant));
CREATE TABLE IF NOT EXISTS ucmr.loads (name text PRIMARY KEY, rows integer, source_date text, loaded timestamptz);
"""


def _num(v):
    v = (v or "").strip()
    try:
        return float(v) if v else None
    except ValueError:
        return None


def _date(v):
    try:
        m, d, y = (v or "").strip().split("/")
        return dt.date(int(y), int(m), int(d))
    except ValueError:
        return None


def org_norm(name):
    from loader.recalls import core
    c = core(name or "")
    return c[:200] if c and len(c) >= 3 else None


def _when(stamp: str) -> dt.datetime:
    return parsedate_to_datetime(stamp)


def published() -> dict:
    out = {}
    for n, url in ZIPS.items():
        lm = fetch.head(url).get("last-modified")
        if not lm:
            raise RuntimeError(f"ucmr: EPA gives no Last-Modified for UCMR {n}")
        out[n] = lm
    return out


def held_dates(conn) -> dict:
    """round -> the date of the file loaded (ucmr.loads 'results', "3:date|4:date|5:date")."""
    r = conn.execute("SELECT source_date FROM ucmr.loads WHERE name = 'results'").fetchone()
    parts = (x.split(":", 1) for x in ((r and r[0]) or "").split("|"))
    return {int(p[0]): p[1] for p in parts if len(p) == 2 and p[1]}


def newer(live: dict, held: dict) -> list:
    return [n for n in live if n not in held or _when(live[n]) > _when(held[n])]


def download(status=print, force=False) -> dict:
    """Make /bulk/ucmr hold the files EPA has now (every round: a load reads all three)."""
    RAW.mkdir(parents=True, exist_ok=True)
    live, got = published(), {}
    for n, url in ZIPS.items():
        z = RAW / f"ucmr{n}-occurrence-data.zip"
        stamp = RAW / f"ucmr{n}.stamp"
        if not force and stamp.exists() and stamp.read_text() == live[n] and (RAW / f"ucmr{n}-occurrence-data").is_dir():
            continue
        r = fetch.download(url, z, source="ucmr", force=not fetch.FROM_ARCHIVE, status=status)
        if r.deferred:
            status(f"ucmr: UCMR {n} download deferred to a quieter hour; nothing new this run")
            continue
        subprocess.run(["unzip", "-oq", str(z), "-d", str(RAW / f"ucmr{n}-occurrence-data")], check=True)
        lm = r.last_modified or live[n]
        stamp.write_text(lm)
        got[n] = lm
        status(f"ucmr: UCMR {n} downloaded ({lm})")
    return got


def read_round(n):
    """Roll up one round's sample lines by (system, contaminant)."""
    res, sysd = {}, {}
    f = RAW / f"ucmr{n}-occurrence-data" / f"UCMR{n}_All.txt"
    with open(f, encoding="latin-1", newline="") as fh:
        for r in csv.DictReader(fh, delimiter="\t"):
            pid, con = (r.get("PWSID") or "").strip(), (r.get("Contaminant") or "").strip()
            if not pid or not con:
                continue
            s = sysd.setdefault(pid, [r.get("PWSName", "").strip(), (r.get("Size") or "").strip(), (r.get("State") or "").strip(), (r.get("Region") or "").strip()])
            k = (pid, con)
            x = res.get(k)
            if x is None:
                x = res[k] = [_num(r.get("MRL")), "ug/L" if "g/L" in (r.get("Units") or "") else (r.get("Units") or "").strip(), 0, 0, None, None]
            x[2] += 1
            d = _date(r.get("CollectionDate"))
            if d and (x[5] is None or d > x[5]):
                x[5] = d
            if (r.get("AnalyticalResultsSign") or "").strip() == "=":
                x[3] += 1
                v = _num(r.get("AnalyticalResultValue"))
                if v is not None and (x[4] is None or v > x[4]):
                    x[4] = v
    return res, sysd


def refuse_old(held: dict) -> None:
    """Never load local files older than what the database holds (each server keeps its own files)."""
    for n in ZIPS:
        f = RAW / f"ucmr{n}.stamp"
        have = f.read_text() if f.exists() else ""
        if not have or (not fetch.FROM_ARCHIVE and n in held and _when(have) < _when(held[n])):
            raise RuntimeError(f"ucmr: the UCMR {n} file here is from {have or 'an unknown date'}, the database holds {held.get(n)}: run download first")


def load(status=print) -> int:
    """Writes the files' differences into ucmr.systems and ucmr.results. Returns rows written or removed."""
    with db.connect() as conn:
        conn.execute("SET lock_timeout = '10s'")
        conn.execute(DDL)
        conn.execute("SET statement_timeout = '15min'")
        refuse_old(held_dates(conn))
        conn.commit()
        for t in ("systems", "results"):
            conn.execute(f"DROP TABLE IF EXISTS ucmr.{t}_new")
            conn.execute(f"CREATE TABLE ucmr.{t}_new (LIKE ucmr.{t} INCLUDING DEFAULTS)")
        conn.commit()
        names, rounds, nres = {}, {}, 0
        with conn.cursor() as cur, cur.copy("COPY ucmr.results_new (pwsid, round, contaminant, pfas, mrl, units, samples, detects, max_value, last_date) FROM STDIN") as cp:
            for n in (3, 4, 5):
                res, sysd = read_round(n)
                for (pid, con), x in res.items():
                    cp.write_row((pid, n, con[:60], con in PFAS, x[0], x[1], x[2], x[3], x[4], x[5]))
                    nres += 1
                for pid, v in sysd.items():
                    names[pid] = v
                    rounds.setdefault(pid, set()).add(n)
                status(f"ucmr: round {n}: {len(res):,} system-contaminant rows")
        zips = {}
        for n in (3, 5):
            f = RAW / f"ucmr{n}-occurrence-data" / f"UCMR{n}_ZIPCodes.txt"
            if f.exists():
                with open(f, encoding="latin-1", newline="") as fh:
                    for r in csv.DictReader(fh, delimiter="\t"):
                        z = (r.get("ZIPCODE") or "").strip()
                        if re.fullmatch(r"\d{5}", z):
                            zips.setdefault((r.get("PWSID") or "").strip(), set()).add(z)
        with conn.cursor() as cur, cur.copy("COPY ucmr.systems_new (pwsid, name, name_norm, size, state, region, zips, rounds) FROM STDIN") as cp:
            for pid, (nm, size, st, reg) in names.items():
                state = st.upper() if re.fullmatch(r"[A-Za-z]{2}", st) else None
                cp.write_row((pid, nm[:200], org_norm(nm), size[:3] or None, state, reg[:3] or None, sorted(zips.get(pid, []))[:40] or None, sorted(rounds[pid])))
        conn.execute("INSERT INTO ucmr.loads (name, rows, source_date, loaded) VALUES ('results', %s, %s, now()) ON CONFLICT (name) DO UPDATE SET rows = excluded.rows, source_date = excluded.source_date, loaded = now()",
                     (nres, "|".join(f"{n}:{(RAW / f'ucmr{n}.stamp').read_text() if (RAW / f'ucmr{n}.stamp').exists() else ''}" for n in (3, 4, 5))))
        conn.execute("INSERT INTO ucmr.loads (name, rows, loaded) VALUES ('systems', %s, now()) ON CONFLICT (name) DO UPDATE SET rows = excluded.rows, loaded = now()", (len(names),))
        highlights(conn, "ucmr.systems_new", "ucmr.results_new")          # before comparing, or every system would differ
        total = 0
        for t, key, n in (("results", "pwsid, round, contaminant", nres), ("systems", "pwsid", len(names))):
            held = conn.execute(f"SELECT count(*) FROM ucmr.{t}").fetchone()[0]
            if not n or n < 0.8 * held:
                raise RuntimeError(f"ucmr: the new files give {n:,} {t}, {held:,} are loaded; nothing changed")
            gone, put = db.merge_table(conn, f"ucmr.{t}", key)
            total += gone + put
            status(f"ucmr: {t}: {n:,}, {put:,} written, {gone:,} removed")
        conn.commit()
    return total


def highlights(conn, systems: str, results: str) -> None:
    """Per-system PFAS and lithium highlights."""
    conn.execute(f"""UPDATE {systems} s SET pfas_detected = a.n, pfas_samples = a.samples, pfoa_max = a.pfoa, pfos_max = a.pfos, pfhxs_max = a.pfhxs, pfna_max = a.pfna,
                    genx_max = a.genx, pfas_total_max = a.total, last_sample = a.last
                    FROM (SELECT pwsid, count(DISTINCT contaminant) FILTER (WHERE detects > 0)::int AS n, coalesce(sum(samples), 0)::int AS samples,
                                 max(max_value) FILTER (WHERE contaminant = 'PFOA') AS pfoa, max(max_value) FILTER (WHERE contaminant = 'PFOS') AS pfos,
                                 max(max_value) FILTER (WHERE contaminant = 'PFHxS') AS pfhxs, max(max_value) FILTER (WHERE contaminant = 'PFNA') AS pfna,
                                 max(max_value) FILTER (WHERE contaminant = 'HFPO-DA') AS genx, coalesce(sum(max_value), 0) AS total, max(last_date) AS last
                          FROM {results} WHERE pfas GROUP BY pwsid) a WHERE a.pwsid = s.pwsid""")
    conn.execute(f"""UPDATE {systems} s SET lithium_max = a.v FROM (SELECT pwsid, max(max_value) AS v FROM {results} WHERE contaminant = 'lithium' GROUP BY pwsid) a WHERE a.pwsid = s.pwsid""")


def summarize(status=print) -> None:
    """The highlights are written by load; this only reports."""
    with db.connect() as conn:
        n = conn.execute("SELECT count(*) FROM ucmr.systems WHERE pfas_detected > 0").fetchone()[0]
    status(f"ucmr: {n:,} systems with a PFAS detection")


def update(status=print, force=False) -> int:
    """The nightly command. 0: rows written, 9: nothing new."""
    lock = db.only_one("ucmr")
    if lock is None:
        status("ucmr: another loader is running")
        return 3
    try:
        live = published()
        with db.connect() as conn:
            conn.execute("SET lock_timeout = '10s'")
            conn.execute(DDL)
            held = held_dates(conn)
        n = 0
        if force or newer(live, held):
            download(status, force=force)
            if any(not (RAW / f"ucmr{i}.stamp").exists() or _when((RAW / f"ucmr{i}.stamp").read_text()) < _when(live[i]) for i in ZIPS):
                return 9                        # deferred: tried again next run
            n = load(status)
            if n:
                summarize(status)
        with db.connect() as conn:       # a successful look, new data or not
            conn.execute("""INSERT INTO ucmr.loads (name, rows, loaded) VALUES ('check', %s, now())
                            ON CONFLICT (name) DO UPDATE SET rows = excluded.rows, loaded = now()""", (n,))
        status(f"ucmr: {n:,} rows written or removed")
        return 0 if n else 9
    finally:
        lock.close()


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
