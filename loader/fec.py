"""FEC bulk data: committees, candidates and individual contributions, by two-year election cycle.

Source: https://www.fec.gov/data/browse-data/?tab=bulk-data (pipe-delimited, no header; data dictionaries at
/files/bulk-downloads/data_dictionaries/). Each cycle's indivYY.zip holds itcont.txt (the whole cycle) plus
by_date/ slices of the same rows, so only itcont.txt is read.

A cycle loads into a fresh table that is indexed and then swapped in as that cycle's partition of
fec_contributions, so pages keep showing the previous load until the new one is complete. The FEC rewrites
the files for open cycles (about weekly), so refresh() reloads any cycle whenever the FEC has posted a newer file
(nightly check from scripts/offhours.py, one HEAD request per cycle).

Every contribution links to its source: the FEC's image of the report page (IMAGE_NUM) via SOURCE_URL.
"""

from __future__ import annotations

import io
import re
import time
import zipfile
from datetime import date, datetime
from email.utils import parsedate_to_datetime
from functools import lru_cache
from pathlib import Path

from app.names import normalize_name
from loader import db, fetch
from loader.source import SourceDown

BASE = "https://www.fec.gov/files/bulk-downloads"
RAW = Path("/data/raw/fec")
FIRST_CYCLE = 1980
SOURCE_URL = "https://docquery.fec.gov/cgi-bin/fecimg/?{image_num}"

CM_COLS = ["cmte_id", "name", "treasurer", "street1", "street2", "city", "state", "zip", "designation",
           "cmte_type", "party", "filing_freq", "org_type", "connected_org", "cand_id"]
CN_COLS = ["cand_id", "name", "party", "election_year", "office_state", "office", "district", "ici", "status",
           "pcc", "street1", "street2", "city", "state", "zip"]
INDIV_COLS = ["cycle", "sub_id", "cmte_id", "amendment", "report_type", "pgi", "image_num", "tran_type",
              "entity_type", "name", "name_norm", "city", "state", "zip5", "employer", "occupation", "tran_date",
              "amount", "other_id", "tran_id", "file_num", "memo_cd", "memo_text"]
# Indexes every cycle partition carries (the parent's partitioned indexes attach to them).
INDEXES = [("sub", "(cycle, sub_id)", True), ("name", "(name_norm)", False), ("cmte", "(cmte_id)", False),
           ("zip_name", "(zip5, name_norm)", False)]


def cycles(today: date | None = None) -> list[int]:
    today = today or date.today()
    last = today.year + (today.year % 2)
    return list(range(FIRST_CYCLE, last + 1, 2))


def _download(name: str, cycle: int) -> Path | None:
    """One bulk zip through loader.fetch (conditional GET, archived; the loader deletes the zip after loading, so an unchanged
    file comes back from the archive). None when the download was deferred to a later, off-peak run."""
    RAW.mkdir(parents=True, exist_ok=True)
    yy = str(cycle)[2:]
    dest = RAW / f"{name}{yy}.zip"
    r = fetch.download(f"{BASE}/{cycle}/{name}{yy}.zip", dest, source="fec", heavy=(name == "indiv"), status=print)
    if r.deferred:
        print(f"fec {cycle}: {dest.name} deferred to a later run (quiet hours are far away); nothing new this run")
        return None
    return dest


def _lines(path: Path, member: str | None = None):
    with zipfile.ZipFile(path) as z:
        info = next(i for i in z.infolist() if (member is None and "/" not in i.filename) or i.filename == member)
        with z.open(info) as raw:
            for line in io.TextIOWrapper(raw, encoding="latin-1", newline="\n"):
                yield line.rstrip("\r\n").replace("\x00", "").split("|")   # a few files carry NUL bytes


def _blank(v: str) -> str | None:
    v = v.strip()
    return v or None


def _date(v: str) -> date | None:
    """MMDDYYYY; anything else (blank, impossible dates) is NULL."""
    if len(v) != 8 or not v.isdigit():
        return None
    try:
        return date(int(v[4:]), int(v[:2]), int(v[2:4]))
    except ValueError:
        return None


@lru_cache(maxsize=2_000_000)
def _norm(name: str) -> str:
    return normalize_name(name)


def indiv_row(cycle: int, f: list[str]) -> tuple | None:
    if len(f) < 21 or not f[20].strip().isdigit():
        return None
    name = _blank(f[7])
    z = re.sub(r"\D", "", f[10])
    try:
        amount = float(f[14]) if f[14].strip() else None
    except ValueError:
        amount = None
    return (cycle, int(f[20]), f[0].strip(), _blank(f[1]), _blank(f[2]), _blank(f[3]), _blank(f[4]), _blank(f[5]),
            _blank(f[6]), name, _norm(name) if name else None, _blank(f[8]), _blank(f[9]),
            z[:5] if len(z) >= 5 else None, _blank(f[11]), _blank(f[12]), _date(f[13].strip()), amount,
            _blank(f[15]), _blank(f[16]), int(f[17]) if f[17].strip().isdigit() else None, _blank(f[18]),
            _blank(f[19]))


def _master(conn, table: str, cols: list[str], cycle: int, path: Path) -> int:
    conn.execute(f"DELETE FROM {table} WHERE cycle = %s", (cycle,))
    n = 0
    seen = set()
    with conn.cursor().copy(f"COPY {table} (cycle, {', '.join(cols)}) FROM STDIN") as cp:
        for f in _lines(path):
            f = (f + [""] * len(cols))[:len(cols)]
            if not f[0].strip() or f[0] in seen:
                continue
            seen.add(f[0])
            row = [_blank(x) for x in f]
            if table == "fec_candidates":
                row[3] = int(row[3]) if row[3] and row[3].isdigit() else None
            cp.write_row([cycle] + row)
            n += 1
    return n


MERGE_CHUNK = 200_000


def merge_indiv(conn, cycle: int, path: Path, status=print) -> tuple[int, int, int, int]:
    """Only the differences between the cycle's file and what is loaded (owner, 2026-12-27: never reload a whole dataset; the FEC publishes
    each cycle only as one file). Rows are told apart by SUB_ID: new ones are added, a changed amount replaces the row, and rows the FEC has
    taken out are removed. Returns (rows in the file, added, changed, removed)."""
    import numpy as np
    part = f"fec_contributions_{cycle}"
    ids, amounts = [], []
    with conn.cursor(name="held") as cur:
        cur.itersize = 500_000
        cur.execute(f"SELECT sub_id, coalesce(amount, 'NaN')::float8 FROM {part}")
        while rows := cur.fetchmany(500_000):
            a = np.array(rows, dtype=[("i", "i8"), ("a", "f8")])
            ids.append(a["i"])
            amounts.append(a["a"])
    held = np.concatenate(ids) if ids else np.empty(0, "i8")
    amount = np.concatenate(amounts) if amounts else np.empty(0, "f8")
    order = np.argsort(held)
    held, amount, seen = held[order], amount[order], np.zeros(len(held), bool)
    conn.commit()
    t0, n, added, changed, bad = time.time(), 0, 0, 0, 0
    fresh: set[int] = set()                              # SUB_IDs added in this run: the file can repeat one

    def flush(chunk: list[list[str]]) -> None:
        nonlocal added, changed
        want = np.array([int(f[20]) for f in chunk], "i8")
        at = np.searchsorted(held, want)
        at_ok = np.minimum(at, max(len(held) - 1, 0))
        found = held[at_ok] == want if len(held) else np.zeros(len(want), bool)
        rows, drop = [], []
        for f, i, sub, hit in zip(chunk, at_ok.tolist(), want.tolist(), found.tolist()):
            if hit:
                if seen[i]:
                    continue                             # a repeated SUB_ID: the first one stands
                seen[i] = True
                try:
                    a = float(f[14]) if f[14].strip() else None
                except ValueError:
                    a = None
                if (a is None and np.isnan(amount[i])) or (a is not None and abs(a - amount[i]) < 0.005):
                    continue
                drop.append(sub)
            elif sub in fresh:
                continue
            else:
                fresh.add(sub)
            rows.append(indiv_row(cycle, f))
        if drop:
            conn.execute(f"DELETE FROM {part} WHERE cycle = %s AND sub_id = ANY(%s)", (cycle, drop))
        if rows:
            with conn.cursor().copy(f"COPY {part} ({', '.join(INDIV_COLS)}) FROM STDIN") as cp:
                for r in rows:
                    cp.write_row(r)
        conn.commit()
        changed += len(drop)
        added += len(rows) - len(drop)

    chunk = []
    for f in _lines(path):
        if len(f) < 21 or not f[20].strip().isdigit():
            bad += 1
            continue
        chunk.append(f)
        n += 1
        if len(chunk) >= MERGE_CHUNK:
            flush(chunk)
            chunk = []
        if n % 10_000_000 == 0:
            status(f"fec {cycle}: {n:,} rows compared, {added:,} new ({time.time() - t0:.0f}s)")
    if chunk:
        flush(chunk)
    gone = held[~seen]
    if len(held) and len(gone) > 0.05 * len(held):       # a cut-off file must not empty the table
        raise SourceDown(f"fec {cycle}: the file lacks {len(gone):,} of the {len(held):,} rows loaded; nothing removed")
    for i in range(0, len(gone), 50_000):
        conn.execute(f"DELETE FROM {part} WHERE cycle = %s AND sub_id = ANY(%s)", (cycle, gone[i:i + 50_000].tolist()))
        conn.commit()
    status(f"fec {cycle}: {n:,} rows in the file, {added:,} added, {changed:,} changed, {len(gone):,} removed ({bad} unreadable) in {time.time() - t0:.0f}s")
    return n, added, changed, len(gone)


def load_cycle(cycle: int, status=print, keep_zip: bool = False) -> int:
    """Committees, candidates and individual contributions for one cycle: the differences when the cycle is loaded already, else all of it,
    swapped in when complete."""
    t0 = time.time()
    p = _download("indiv", cycle)          # the big file first: if it is deferred to a quiet hour, nothing changes this run
    if p is None:
        return 0
    with db.connect() as conn:
        run = conn.execute("INSERT INTO fec_runs (cycle) VALUES (%s) RETURNING id", (cycle,)).fetchone()[0]
        conn.commit()
        try:
            for name, table, cols in (("cm", "fec_committees", CM_COLS), ("cn", "fec_candidates", CN_COLS)):
                pm = _download(name, cycle)
                if pm is None:
                    raise RuntimeError(f"fec {cycle}: {name}{str(cycle)[2:]}.zip deferred; try again later")
                status(f"fec {cycle}: {table} {_master(conn, table, cols, cycle, pm):,}")
                conn.commit()
                pm.unlink()
            status(f"fec {cycle}: downloaded {p.stat().st_size / 1e9:.1f} GB in {time.time() - t0:.0f}s")
            if conn.execute("SELECT to_regclass(%s) IS NOT NULL", (f"fec_contributions_{cycle}",)).fetchone()[0]:
                conn.execute("SET statement_timeout = 0")
                n, added, changed, gone = merge_indiv(conn, cycle, p, status)
                conn.execute("UPDATE fec_runs SET finished = now(), status = 'done', rows = %s, note = %s WHERE id = %s",
                             (n, f"{added} added, {changed} changed, {gone} removed", run))
                conn.commit()
                if not keep_zip:
                    p.unlink()
                return n
            new = f"fec_contributions_{cycle}_new"
            conn.execute(f"DROP TABLE IF EXISTS {new}")
            conn.execute(f"CREATE TABLE {new} (LIKE fec_contributions INCLUDING DEFAULTS)")
            conn.execute(f"ALTER TABLE {new} SET (autovacuum_enabled = false)")
            conn.commit()
            n, bad = 0, 0
            with conn.cursor().copy(f"COPY {new} ({', '.join(INDIV_COLS)}) FROM STDIN") as cp:
                for f in _lines(p):
                    row = indiv_row(cycle, f)
                    if row is None:
                        bad += 1
                        continue
                    cp.write_row(row)
                    n += 1
                    if n % 5_000_000 == 0:
                        status(f"fec {cycle}: {n:,} contributions ({time.time() - t0:.0f}s)")
            conn.commit()
            # Re-filed rows can repeat a SUB_ID; keep one.
            conn.execute(f"""DELETE FROM {new} a USING {new} b
                             WHERE a.sub_id = b.sub_id AND a.ctid > b.ctid""")
            for suffix, cols, unique in INDEXES:
                conn.execute(f"CREATE {'UNIQUE ' if unique else ''}INDEX {new}_{suffix} ON {new} {cols}")
            conn.execute(f"ALTER TABLE {new} ADD CONSTRAINT {new}_cycle CHECK (cycle = {cycle})")
            conn.execute(f"ALTER TABLE {new} SET (autovacuum_enabled = true)")
            conn.commit()
            conn.execute(f"ANALYZE {new}")
            conn.commit()
            _swap(conn, cycle, new)
            conn.execute("UPDATE fec_runs SET finished = now(), status = 'done', rows = %s, note = %s WHERE id = %s",
                         (n, f"{bad} unreadable lines", run))
            conn.commit()
            if not keep_zip:
                p.unlink()
            status(f"fec {cycle}: {n:,} contributions loaded ({bad} unreadable lines) in {time.time() - t0:.0f}s")
            return n
        except Exception as e:
            conn.rollback()
            conn.execute("UPDATE fec_runs SET finished = now(), status = 'failed', note = %s WHERE id = %s",
                         (str(e)[:500], run))
            conn.commit()
            raise


def _swap(conn, cycle: int, new: str) -> None:
    part = f"fec_contributions_{cycle}"
    conn.execute("SET lock_timeout = '60s'")
    old = conn.execute("SELECT to_regclass(%s)", (part,)).fetchone()[0]
    if old:
        conn.execute(f"ALTER TABLE fec_contributions DETACH PARTITION {part}")
        conn.execute(f"DROP TABLE {part}")
    conn.execute(f"ALTER TABLE {new} RENAME TO {part}")
    for suffix, _, _ in INDEXES:
        conn.execute(f"ALTER INDEX {new}_{suffix} RENAME TO {part}_{suffix}")
    conn.execute(f"ALTER TABLE fec_contributions ATTACH PARTITION {part} FOR VALUES IN ({cycle})")
    conn.execute("SET lock_timeout = 0")
    conn.commit()


def ensure_parent_indexes() -> None:
    """Indexes on the partitioned parent, made before any partition exists; an attached partition's matching
    index then attaches to them (and ATTACH builds any that are missing)."""
    with db.connect() as conn:
        for suffix, cols, unique in INDEXES:
            conn.execute(f"CREATE {'UNIQUE ' if unique else ''}INDEX IF NOT EXISTS fec_contributions_{suffix} "
                         f"ON fec_contributions {cols}")
        conn.commit()


def load_all(status=print, only: list[int] | None = None) -> None:
    ensure_parent_indexes()
    for c in only or cycles():
        load_cycle(c, status)


def posted(cycle: int) -> datetime | None:
    """When the FEC last rewrote the cycle's indivYY.zip (Last-Modified); None when it gives no such file."""
    lm = fetch.head(f"{BASE}/{cycle}/indiv{str(cycle)[2:]}.zip").get("last-modified")
    return parsedate_to_datetime(lm) if lm else None


def stale(status=print) -> list[int]:
    """Every cycle where the FEC has posted a newer indivYY.zip than the one in the last finished load."""
    out = []
    with db.connect() as conn:
        for c in cycles():
            last = conn.execute("SELECT max(started) FROM fec_runs WHERE cycle = %s AND status = 'done'",
                                (c,)).fetchone()[0]
            p = posted(c)
            if p is None:
                if last is None:             # a new cycle starts on January 1, weeks before its first file (2027-01-01: this stopped every cycle)
                    status(f"fec {c}: the FEC has not posted this cycle yet")
                    continue
                raise SourceDown(f"fec {c}: no date for indiv{str(c)[2:]}.zip from the FEC")
            if last is None or p > last:
                status(f"fec {c}: indiv file posted {p:%Y-%m-%d %H:%M}, newer than the load of "
                       f"{last:%Y-%m-%d %H:%M}" if last else f"fec {c}: not loaded yet")
                out.append(c)
    return out


def refresh(status=print) -> list[int]:
    """Every cycle, each only when the FEC has posted a newer file (open cycles about weekly).
    Returns the cycles reloaded; links and boards are rebuilt after (scripts/offhours.py)."""
    cs = stale(status)
    for c in cs:
        load_cycle(c, status)
    return cs
