"""NHTSA vehicle safety: recalls, investigations and complaints, from the National Highway Traffic Safety Administration's official
flat files (owner, 2026-12-17 data queue #7). Public domain.

Sources (files in /bulk/nhtsa, https://static.nhtsa.gov/odi/ffdd/, field layouts in the *.doc.txt next to them, https://www.nhtsa.gov/nhtsa-datasets-and-apis):
  rcl/FLAT_RCL_POST_2010.zip and FLAT_RCL_PRE_2010.zip   every safety recall campaign since 1967, one row per make, model, year and component
  inv/FLAT_INV.zip                                        every defect investigation opened since 1972
  cmpl/FLAT_CMPL.zip                                      vehicle owner complaints. Only the counts and the make, model, year, component,
                                                          state and crash, fire, injury and death flags are loaded: never the narrative, city, VIN or names.

Schema nhtsa:
  campaigns (campno), recall_vehicles (campno, make, model, year, component), investigations (action), complaints (cmplid),
  models (make, model: complaints, deaths, recalls), manufacturers (key: normalized name), loads

Usage: .venv/bin/python -m loader.nhtsa [update]        nightly
       .venv/bin/python -m loader.nhtsa download | load | summarize
Refresh (owner, 2026-12-27): NHTSA publishes whole flat files only (republished daily; no change feed, and the recent-years
complaint file was empty when checked). `update` asks each file's Last-Modified, downloads only files newer than the database's
(nhtsa.loads 'src:<file>') and writes only the rows that differ. Nothing is emptied or swapped. Exit 9: no row changed.
"""

from __future__ import annotations

import datetime as dt
import re
import sys
import zipfile
from email.utils import parsedate_to_datetime
from pathlib import Path

from loader import db, fetch
from loader.source import Problems, SourceDown

RAW = Path("/bulk/nhtsa")
BASE = "https://static.nhtsa.gov/odi/ffdd/"
FILES = ("rcl/FLAT_RCL_POST_2010", "rcl/FLAT_RCL_PRE_2010", "inv/FLAT_INV", "cmpl/FLAT_CMPL")
KIND = {"PE": "Preliminary evaluation", "EA": "Engineering analysis", "DP": "Defect petition", "RQ": "Recall query", "AQ": "Audit query",
        "CI": "Compliance investigation", "SQ": "Special query", "PI": "Preliminary investigation"}

DDL = """
CREATE SCHEMA IF NOT EXISTS nhtsa;
CREATE TABLE IF NOT EXISTS nhtsa.campaigns (
    campno text PRIMARY KEY, mfr_name text, mfr_norm text, mfg_text text, rcl_type text, units bigint, notified date, received date, influenced_by text,
    defect text, consequence text, corrective text, notes text, do_not_drive boolean, park_outside boolean, makes text[], models text[], components text[],
    year_min integer, year_max integer, n_vehicles integer);
CREATE INDEX IF NOT EXISTS nhtsa_camp_mfr ON nhtsa.campaigns (mfr_norm, received DESC);
CREATE INDEX IF NOT EXISTS nhtsa_camp_recv ON nhtsa.campaigns (received DESC);
CREATE TABLE IF NOT EXISTS nhtsa.recall_vehicles (campno text NOT NULL, make text, model text, year integer, component text);
CREATE INDEX IF NOT EXISTS nhtsa_rv_camp ON nhtsa.recall_vehicles (campno);
CREATE INDEX IF NOT EXISTS nhtsa_rv_model ON nhtsa.recall_vehicles (make, model);
CREATE TABLE IF NOT EXISTS nhtsa.investigations (
    action text PRIMARY KEY, kind text, subject text, summary text, mfr_name text, mfr_norm text, opened date, closed date, campno text, makes text[],
    models text[], components text[], year_min integer, year_max integer);
CREATE INDEX IF NOT EXISTS nhtsa_inv_mfr ON nhtsa.investigations (mfr_norm, opened DESC);
CREATE INDEX IF NOT EXISTS nhtsa_inv_opened ON nhtsa.investigations (opened DESC);
CREATE TABLE IF NOT EXISTS nhtsa.complaints (
    cmplid text PRIMARY KEY, odino text, mfr_name text, mfr_norm text, make text, model text, year integer, crash boolean, fire boolean, injured integer, deaths integer,
    component text, state text, fail_date date, received date);
CREATE INDEX IF NOT EXISTS nhtsa_cmpl_model ON nhtsa.complaints (make, model);
CREATE TABLE IF NOT EXISTS nhtsa.models (
    make text NOT NULL, model text NOT NULL, complaints integer, crashes integer, fires integer, injuries integer, deaths integer, recalls integer,
    investigations integer, year_min integer, year_max integer, PRIMARY KEY (make, model));
CREATE TABLE IF NOT EXISTS nhtsa.manufacturers (
    key text PRIMARY KEY, name text, campaigns integer, units bigint, complaints integer, deaths integer, investigations integer, last_recall date);
CREATE INDEX IF NOT EXISTS nhtsa_mfr_k ON nhtsa.manufacturers (key text_pattern_ops);
CREATE TABLE IF NOT EXISTS nhtsa.loads (name text PRIMARY KEY, rows integer, source_date text, loaded timestamptz);
"""


def _s(v, n=300):
    v = (v or "").strip()
    return v[:n] or None


def _d(v):
    v = (v or "").strip()
    if not re.fullmatch(r"\d{8}", v):
        return None
    try:
        return dt.date(int(v[:4]), int(v[4:6]), int(v[6:]))
    except ValueError:
        return None


def _i(v):
    v = (v or "").strip().replace(",", "")
    return int(v) if re.fullmatch(r"-?\d+", v) else None


def _yr(v):
    y = _i(v)
    return y if y and 1900 <= y <= 2100 else None


def _yn(v):
    v = (v or "").strip().upper()
    return True if v in ("Y", "YES") else False if v in ("N", "NO") else None


def org_norm(name):
    from loader.recalls import core
    c = core(name or "")
    return c[:200] if c and len(c) >= 3 else None


def _lines(path: Path):
    with open(path, encoding="latin-1", errors="replace", newline="") as f:
        for line in f:
            yield line.rstrip("\r\n").split("\t")


GROUPS = {"recalls": ("rcl/FLAT_RCL_PRE_2010", "rcl/FLAT_RCL_POST_2010"), "investigations": ("inv/FLAT_INV",),
          "complaints": ("cmpl/FLAT_CMPL",)}


def _name(f: str) -> str:
    return f.split("/")[1]


def _when(stamp: str) -> dt.datetime:
    return parsedate_to_datetime(stamp)


def published() -> dict:
    """file -> (Last-Modified, size) as NHTSA has it now."""
    out = {}
    for f in FILES:
        h = fetch.head(BASE + f + ".zip")
        if not h.get("last-modified"):
            raise SourceDown(f"nhtsa: {f}.zip: no Last-Modified from the server")
        out[f] = (h["last-modified"], int(h.get("content-length") or 0))
    return out


def held_dates(conn) -> dict:
    return {r[0][4:]: r[1] for r in conn.execute("SELECT name, source_date FROM nhtsa.loads WHERE name LIKE 'src:%'").fetchall() if r[1]}


def plan(live: dict, held: dict) -> tuple[list, list]:
    """(groups with a newer file, groups that cannot be loaded because NHTSA is serving an empty file)."""
    todo, broken = [], []
    for group, files in GROUPS.items():
        names = [_name(f) for f in files]
        if all(_name(f) in held and _when(live[f][0]) <= _when(held[_name(f)]) for f in files):
            continue
        if any(n in held and _when(live[f][0]) < _when(held[n]) for f, n in zip(files, names)):
            continue                                  # an older copy at the source never replaces a newer load
        (broken if any(live[f][1] < 1000 for f in files) else todo).append(group)
    return todo, broken


def fetch_file(f: str, stamp: str, status=print) -> bool:
    """Make RAW hold the extracted file dated `stamp`. False: deferred to a quieter hour."""
    RAW.mkdir(parents=True, exist_ok=True)
    z, meta = RAW / (_name(f) + ".zip"), RAW / (_name(f) + ".date")
    if meta.exists() and meta.read_text() == stamp and (RAW / (_name(f) + ".txt")).exists():
        return True
    # always fetched: the servers share fetch history, so "unchanged" could mean the other one has it
    r = fetch.download(BASE + f + ".zip", z, source="nhtsa", heavy=f.endswith("FLAT_CMPL"), force=not fetch.FROM_ARCHIVE, status=status)
    if r.deferred:
        status(f"nhtsa: {z.name} download deferred to a quieter hour")
        return False
    if r.path is None or not r.path.exists():
        raise RuntimeError(f"nhtsa: {f}.zip not available")
    with zipfile.ZipFile(r.path) as zf:
        zf.extractall(RAW)
    meta.write_text(r.last_modified or stamp)
    status(f"nhtsa: downloaded {z.name} ({meta.read_text()})")
    return True


def download(status=print) -> dict:
    live = published()
    return {f: live[f][0] for f in FILES if live[f][1] >= 1000 and fetch_file(f, live[f][0], status)}


def campaigns_from(paths):
    """Aggregate recall rows (one per make, model, year, component) into campaigns and distinct vehicles."""
    camps, veh = {}, set()
    for path in paths:
        for r in _lines(path):
            if len(r) < 22 or not r[1].strip():
                continue
            c = r[1].strip()
            x = camps.get(c)
            if x is None:
                x = camps[c] = {"mfr": _s(r[7], 120), "mfgtxt": _s(r[14], 120), "type": _s(r[10], 4), "units": 0, "notified": _d(r[12]), "received": _d(r[15]),
                                "infl": _s(r[13], 40), "defect": _s(r[19], 6000), "cons": _s(r[20], 2000), "corr": _s(r[21], 6000),
                                "notes": _s(r[22], 2000) if len(r) > 22 else None, "dnd": _yn(r[27]) if len(r) > 27 else None,
                                "park": _yn(r[28]) if len(r) > 28 else None, "makes": set(), "models": set(), "comps": set(), "years": set(), "n": 0}
            u = _i(r[11])
            if u and u > x["units"]:
                x["units"] = u
            make, model, year, comp = _s(r[2], 40), _s(r[3], 120), _yr(r[4]), _s(r[6], 200)
            if make:
                x["makes"].add(make)
            if model:
                x["models"].add(model)
            if comp:
                x["comps"].add(comp)
            if year:
                x["years"].add(year)
            key = (c, make, model, year, comp)
            if key not in veh:
                veh.add(key)
                x["n"] += 1
    return camps, veh


def investigations_from(path):
    inv = {}
    for r in _lines(path):
        if len(r) < 10 or not r[0].strip():
            continue
        a = r[0].strip()
        x = inv.get(a)
        if x is None:
            x = inv[a] = {"subject": _s(r[9], 400), "summary": _s(r[10], 6000) if len(r) > 10 else None, "mfr": _s(r[5], 200), "opened": _d(r[6]), "closed": _d(r[7]),
                          "campno": _s(r[8], 12), "makes": set(), "models": set(), "comps": set(), "years": set()}
        if _s(r[1], 40):
            x["makes"].add(_s(r[1], 40))
        if _s(r[2], 120):
            x["models"].add(_s(r[2], 120))
        if _s(r[4], 200):
            x["comps"].add(_s(r[4], 200))
        if _yr(r[3]):
            x["years"].add(_yr(r[3]))
    return inv


_NORM = {}


def _mfr_norm(name):
    if name not in _NORM:
        _NORM[name] = org_norm(name)
    return _NORM[name]


def complaint_row(r):
    if len(r) < 17 or not r[0].strip():
        return None
    comp = (r[11] or "").strip()
    return (r[0].strip()[:12], _s(r[1], 12), _s(r[2], 120), _mfr_norm(_s(r[2], 120)), _s(r[3], 40), _s(r[4], 120), _yr(r[5]), _yn(r[6]), _yn(r[8]), _i(r[9]), _i(r[10]),
            _s(comp.split(":")[0], 100), (_s(r[13], 2) if re.fullmatch(r"[A-Z]{2}", (r[13] or "").strip()) else None), _d(r[7]), _d(r[16]))


CAMP_COLS = ("campno,mfr_name,mfr_norm,mfg_text,rcl_type,units,notified,received,influenced_by,defect,consequence,corrective,notes,"
             "do_not_drive,park_outside,makes,models,components,year_min,year_max,n_vehicles")
VEH_COLS = "campno,make,model,year,component"
INV_COLS = "action,kind,subject,summary,mfr_name,mfr_norm,opened,closed,campno,makes,models,components,year_min,year_max"
CMPL_COLS = "cmplid,odino,mfr_name,mfr_norm,make,model,year,crash,fire,injured,deaths,component,state,fail_date,received"


BATCH = 50000


def _batches(conn, find: str, write: str) -> int:
    """Run `write` over the keys `find` returns, BATCH at a time, committing between batches."""
    keys = [r[0] for r in conn.execute(find).fetchall()]
    for i in range(0, len(keys), BATCH):
        if i:
            conn.commit()
        conn.execute(write, (keys[i:i + BATCH],))
    return len(keys)


def _diff(conn, table: str, key: str, cols: str, rows, least=0.95) -> tuple[int, int, int]:
    """Make keyed `table` hold exactly `rows`, writing only differences. Returns (added, changed, removed)."""
    names = cols.split(",")
    conn.execute(f"CREATE TEMP TABLE tmp_nh AS SELECT {cols} FROM {table} WITH NO DATA")
    with conn.cursor() as cur:
        db.copy_rows(cur, "tmp_nh", names, rows)
    conn.execute(f"CREATE INDEX ON tmp_nh ({key})")
    conn.execute("ANALYZE tmp_nh")
    now, held = (conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in ("tmp_nh", table))
    if not now or now < least * held:
        raise SourceDown(f"{table}: the new file has {now:,} rows, {held:,} are loaded; nothing changed")
    rest = [c for c in names if c != key]
    differs = f"({', '.join('t.' + c for c in rest)}) IS DISTINCT FROM ({', '.join('n.' + c for c in rest)})"
    gone = _batches(conn, f"SELECT t.{key} FROM {table} t WHERE NOT EXISTS (SELECT 1 FROM tmp_nh n WHERE n.{key} = t.{key})",
                    f"DELETE FROM {table} t WHERE t.{key} = ANY(%s)")
    changed = _batches(conn, f"SELECT n.{key} FROM tmp_nh n JOIN {table} t ON n.{key} = t.{key} WHERE {differs}",
                       f"UPDATE {table} t SET {', '.join(f'{c} = n.{c}' for c in rest)} FROM tmp_nh n WHERE n.{key} = t.{key} AND t.{key} = ANY(%s)")
    added = _batches(conn, f"SELECT n.{key} FROM tmp_nh n WHERE NOT EXISTS (SELECT 1 FROM {table} t WHERE t.{key} = n.{key})",
                     f"INSERT INTO {table} ({cols}) SELECT {cols} FROM tmp_nh WHERE {key} = ANY(%s)")
    conn.execute("DROP TABLE tmp_nh")
    return added, changed, gone


def refuse_old_files(held: dict, groups: list) -> dict:
    """The dates of the local files about to be loaded; raises when one is undated or older than what is loaded."""
    out = {}
    for f in (f for g in groups for f in GROUPS[g]):
        meta = RAW / (_name(f) + ".date")
        have = meta.read_text() if meta.exists() else ""
        if not have or (not fetch.FROM_ARCHIVE and _name(f) in held and _when(have) < _when(held[_name(f)])):
            raise RuntimeError(f"nhtsa: the {_name(f)} file here is from {have or 'an unknown date'}, the database holds {held.get(_name(f))}: run download first")
        out[_name(f)] = have
    return out


def _mark(conn, name, rows, source_date):
    conn.execute("""INSERT INTO nhtsa.loads (name, rows, source_date, loaded) VALUES (%s, %s, %s, now())
                    ON CONFLICT (name) DO UPDATE SET rows = excluded.rows, source_date = excluded.source_date, loaded = now()""",
                 (name, rows, source_date))


def _count(conn, t):
    return conn.execute(f"SELECT count(*) FROM nhtsa.{t}").fetchone()[0]


def load(status=print, groups=None) -> int:
    """Write the local files of `groups` (default: all) as differences, a group a transaction. Returns rows written or removed."""
    groups = list(groups if groups is not None else GROUPS)
    total = 0

    def report(table, a, c, r):
        nonlocal total
        total += a + c + r
        status(f"nhtsa: {table}: {a:,} added, {c:,} changed, {r:,} removed")

    with db.connect() as conn:
        conn.execute("SET lock_timeout = '10s'")
        conn.execute(DDL)
        conn.execute("SET statement_timeout = 0")
        conn.commit()
        for g in groups:
            dates = refuse_old_files(held_dates(conn), [g])
            if g == "recalls":
                camps, veh = campaigns_from([RAW / "FLAT_RCL_PRE_2010.txt", RAW / "FLAT_RCL_POST_2010.txt"])
                rows = ((c, x["mfr"], org_norm(x["mfr"]), x["mfgtxt"], x["type"], x["units"] or None, x["notified"], x["received"], x["infl"], x["defect"], x["cons"], x["corr"],
                         x["notes"], x["dnd"], x["park"], sorted(x["makes"])[:30] or None, sorted(x["models"])[:60] or None, sorted(x["comps"])[:30] or None,
                         min(x["years"]) if x["years"] else None, max(x["years"]) if x["years"] else None, x["n"]) for c, x in camps.items())
                report("recall campaigns", *_diff(conn, "nhtsa.campaigns", "campno", CAMP_COLS, rows))
                new, gone = db.write_differences(conn, "nhtsa.recall_vehicles", VEH_COLS.split(","), veh, least=0.95)
                report("recalled vehicles", new, 0, gone)
                del camps, veh
                _mark(conn, "campaigns", _count(conn, "campaigns"), dates["FLAT_RCL_POST_2010"])
            elif g == "investigations":
                inv = investigations_from(RAW / "FLAT_INV.txt")
                rows = ((a, KIND.get(re.match(r"[A-Z]+", a).group(0) if re.match(r"[A-Z]+", a) else "", None), x["subject"], x["summary"], x["mfr"], org_norm(x["mfr"]), x["opened"], x["closed"],
                         x["campno"], sorted(x["makes"])[:30] or None, sorted(x["models"])[:60] or None, sorted(x["comps"])[:30] or None,
                         min(x["years"]) if x["years"] else None, max(x["years"]) if x["years"] else None) for a, x in inv.items())
                report("investigations", *_diff(conn, "nhtsa.investigations", "action", INV_COLS, rows))
                _mark(conn, "investigations", _count(conn, "investigations"), dates["FLAT_INV"])
            else:
                seen = set()

                def cmpl():
                    for r in _lines(RAW / "FLAT_CMPL.txt"):
                        x = complaint_row(r)
                        if x and x[0] not in seen:
                            seen.add(x[0])
                            yield x
                report("complaints", *_diff(conn, "nhtsa.complaints", "cmplid", CMPL_COLS, cmpl()))
                _mark(conn, "complaints", _count(conn, "complaints"), dates["FLAT_CMPL"])
            for name, d in dates.items():
                _mark(conn, f"src:{name}", 0, d)
            conn.commit()
    return total


def summarize(status=print) -> None:
    with db.connect() as conn:
        conn.execute("SET lock_timeout = '10s'")
        conn.execute(DDL)
        conn.execute("SET statement_timeout = 0")
        for t, sql in (
            ("models", """
                WITH c AS (SELECT make, model, count(*)::int AS complaints, count(*) FILTER (WHERE crash)::int AS crashes, count(*) FILTER (WHERE fire)::int AS fires,
                                  coalesce(sum(injured), 0)::int AS injuries, coalesce(sum(deaths), 0)::int AS deaths, min(year) AS y0, max(year) AS y1
                           FROM nhtsa.complaints WHERE make IS NOT NULL AND model IS NOT NULL GROUP BY make, model),
                     r AS (SELECT make, model, count(DISTINCT campno)::int AS recalls, min(year) AS y0, max(year) AS y1 FROM nhtsa.recall_vehicles
                           WHERE make IS NOT NULL AND model IS NOT NULL GROUP BY make, model),
                     i AS (SELECT make, model, count(DISTINCT action)::int AS investigations FROM (
                               SELECT action, unnest(makes) AS make, unnest(models) AS model FROM nhtsa.investigations) q GROUP BY make, model)
                SELECT coalesce(c.make, r.make) AS make, coalesce(c.model, r.model) AS model, coalesce(c.complaints, 0) AS complaints, coalesce(c.crashes, 0) AS crashes,
                       coalesce(c.fires, 0) AS fires, coalesce(c.injuries, 0) AS injuries, coalesce(c.deaths, 0) AS deaths, coalesce(r.recalls, 0) AS recalls,
                       coalesce(i.investigations, 0) AS investigations, least(c.y0, r.y0) AS year_min, greatest(c.y1, r.y1) AS year_max
                FROM c FULL JOIN r ON r.make = c.make AND r.model = c.model LEFT JOIN i ON i.make = coalesce(c.make, r.make) AND i.model = coalesce(c.model, r.model)"""),
            ("manufacturers", """
                WITH k AS (SELECT mfr_norm AS key, (array_agg(mfr_name ORDER BY length(mfr_name), mfr_name))[1] AS name, count(*)::int AS campaigns, sum(coalesce(units, 0))::bigint AS units,
                                  max(received) AS last_recall FROM nhtsa.campaigns WHERE mfr_norm IS NOT NULL GROUP BY 1),
                     cm AS (SELECT mfr_norm AS key, (array_agg(mfr_name ORDER BY length(mfr_name), mfr_name))[1] AS name, count(*)::int AS complaints, coalesce(sum(deaths), 0)::int AS deaths
                            FROM nhtsa.complaints WHERE mfr_norm IS NOT NULL GROUP BY 1),
                     v AS (SELECT mfr_norm AS key, (array_agg(mfr_name ORDER BY length(mfr_name), mfr_name))[1] AS name, count(*)::int AS investigations
                           FROM nhtsa.investigations WHERE mfr_norm IS NOT NULL GROUP BY 1),
                     keys AS (SELECT key FROM k UNION SELECT key FROM cm UNION SELECT key FROM v)
                SELECT keys.key, coalesce(k.name, cm.name, v.name) AS name, coalesce(k.campaigns, 0) AS campaigns, coalesce(k.units, 0) AS units,
                       coalesce(cm.complaints, 0) AS complaints, coalesce(cm.deaths, 0) AS deaths, coalesce(v.investigations, 0) AS investigations, k.last_recall
                FROM keys LEFT JOIN k USING (key) LEFT JOIN cm USING (key) LEFT JOIN v USING (key)""")):
            conn.execute(f"DROP TABLE IF EXISTS nhtsa.{t}_new")
            conn.execute(f"CREATE TABLE nhtsa.{t}_new AS {sql}")
            conn.commit()
            db.merge_table(conn, f"nhtsa.{t}", "make, model" if t == "models" else "key")
            conn.commit()
        n = conn.execute("SELECT count(*) FROM nhtsa.models").fetchone()[0]
        m = conn.execute("SELECT count(*) FROM nhtsa.manufacturers").fetchone()[0]
    status(f"nhtsa: {n:,} models, {m:,} manufacturers")


def update(status=print) -> int:
    """The nightly command. 0: rows written, 9: nothing new. 75: NHTSA is serving an empty file (after the others load)."""
    lock = db.only_one("nhtsa")
    if lock is None:
        status("nhtsa: another loader is running")
        return 3
    try:
        live = published()
        with db.connect() as conn:
            conn.execute("SET lock_timeout = '10s'")
            conn.execute(DDL)
            held = held_dates(conn)
        todo, broken = plan(live, held)
        ready = [g for g in todo if all([fetch_file(f, live[f][0], status) for f in GROUPS[g]])]
        n = load(status, ready) if ready else 0
        if n:
            summarize(status)
        if broken:
            down = Problems("nhtsa", status)
            for g in broken:
                down.add(g, SourceDown("NHTSA is serving an empty file"))
            return down.code(n)
        with db.connect() as conn:       # a successful look, new data or not
            _mark(conn, "check", n, max(live.values(), key=lambda v: _when(v[0]))[0])
        status(f"nhtsa: {n:,} rows added, changed or removed" if ready else "nhtsa: no newer files")
        return 0 if n else 9
    finally:
        lock.close()


def main(argv=None) -> None:
    args = list(argv if argv is not None else sys.argv[1:])
    # "download load summarize" (the old nightly line) is the same as update
    if not args or "update" in args or {"download", "load"} <= set(args):
        rc = update()
        if rc:
            sys.exit(rc)
        return
    if "download" in args:
        download()
    if "load" in args:
        load()
    if "summarize" in args:
        summarize()


if __name__ == "__main__":
    main()
