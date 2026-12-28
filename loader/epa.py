"""EPA ECHO: facilities, inspections, enforcement cases, penalties (owner request 2026-12-07).

Source: https://echo.epa.gov/tools/data-downloads (US government work, public domain; EPA asks for the data date to be shown).
Zips live in /bulk/echo: echo_exporter (one row per FRS facility with compliance, inspection and penalty summaries),
case_downloads (civil/criminal enforcement cases, defendants, facilities, penalties, inspections, informal actions),
frs_downloads (FRS registry). Tables in schema epa. EPA publishes whole files only (weekly), so (owner, 2026-12-27) a newer file
is staged in a TEMP table and only the rows that differ are written into the live table, 20,000 keys a transaction; nothing is
dropped or swapped. epa.meta 'src:<zip>' holds the Last-Modified of each file loaded.

  python -m loader.epa update      the nightly command (also `nightly`): anything newer at EPA? exit 9 when not
  python -m loader.epa download    fetch the newer zips and unzip them into /bulk/echo
  python -m loader.epa load        write every table's differences from the CSVs
  python -m loader.epa summarize   company-level rollups (epa.defendant_totals, epa.facility_owner_names)
  python -m loader.epa status
"""
from __future__ import annotations

import csv
import os
import re
import subprocess
import sys
from datetime import date, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path

from loader import db, fetch
from loader.source import SourceDown

DIR = Path("/bulk/echo")
BASE = "https://echo.epa.gov/files/echodownloads/"
ZIPS = ["echo_exporter", "case_downloads", "frs_downloads"]
csv.field_size_limit(1 << 28)

T, I, N, D = "text", "integer", "numeric", "date"
# table -> (csv path, [(csv column, db column, type)])
TABLES = {
    "facilities": ("echo_exporter/ECHO_EXPORTER.csv", [
        ("REGISTRY_ID", "registry_id", T), ("FAC_NAME", "name", T), ("FAC_STREET", "street", T), ("FAC_CITY", "city", T),
        ("FAC_STATE", "state", T), ("FAC_ZIP", "zip", T), ("FAC_COUNTY", "county", T), ("FAC_EPA_REGION", "region", T),
        ("FAC_LAT", "lat", N), ("FAC_LONG", "lon", N), ("FAC_MAJOR_FLAG", "major", T), ("FAC_ACTIVE_FLAG", "active", T),
        ("FAC_FEDERAL_FLG", "federal", T), ("FAC_INSPECTION_COUNT", "inspection_count", I),
        ("FAC_DATE_LAST_INSPECTION", "last_inspection", D), ("FAC_INFORMAL_COUNT", "informal_count", I),
        ("FAC_DATE_LAST_INFORMAL_ACTION", "last_informal", D), ("FAC_FORMAL_ACTION_COUNT", "formal_count", I),
        ("FAC_DATE_LAST_FORMAL_ACTION", "last_formal", D), ("FAC_TOTAL_PENALTIES", "total_penalties", N),
        ("FAC_PENALTY_COUNT", "penalty_count", I), ("FAC_DATE_LAST_PENALTY", "last_penalty", D),
        ("FAC_LAST_PENALTY_AMT", "last_penalty_amt", N), ("FAC_QTRS_WITH_NC", "qtrs_with_nc", I),
        ("FAC_PROGRAMS_WITH_SNC", "programs_with_snc", I), ("FAC_COMPLIANCE_STATUS", "compliance_status", T),
        ("FAC_SNC_FLG", "snc", T), ("AIR_IDS", "air_ids", T), ("NPDES_IDS", "npdes_ids", T), ("RCRA_IDS", "rcra_ids", T),
        ("SDWA_IDS", "sdwa_ids", T), ("TRI_IDS", "tri_ids", T), ("GHG_IDS", "ghg_ids", T),
        ("TRI_RELEASES_TRANSFERS", "tri_releases", N), ("GHG_CO2_RELEASES", "ghg_co2", N),
        ("FEC_NUMBER_OF_CASES", "case_count", I), ("FEC_TOTAL_PENALTIES", "case_penalties", N),
        ("FAC_NAICS_CODES", "naics", T), ("FAC_SIC_CODES", "sic", T), ("DFR_URL", "dfr_url", T)]),
    "cases": ("case_downloads/CASE_ENFORCEMENTS.csv", [
        ("ACTIVITY_ID", "activity_id", T), ("CASE_NUMBER", "case_number", T), ("CASE_NAME", "case_name", T),
        ("ACTIVITY_NAME", "activity_name", T), ("STATE_CODE", "state", T), ("REGION_CODE", "region", T),
        ("FISCAL_YEAR", "fiscal_year", I), ("ACTIVITY_TYPE_DESC", "type", T), ("ACTIVITY_STATUS_DESC", "status", T),
        ("ACTIVITY_STATUS_DATE", "status_date", D), ("LEAD", "lead", T), ("DOJ_DOCKET_NMBR", "doj_docket", T),
        ("ENF_OUTCOME_DESC", "outcome", T), ("TOTAL_PENALTY_ASSESSED_AMT", "penalty_assessed", N),
        ("TOTAL_COST_RECOVERY_AMT", "cost_recovery", N), ("TOTAL_COMP_ACTION_AMT", "compliance_action", N),
        ("ENF_SUMMARY_TEXT", "summary", T)]),
    "case_defendants": ("case_downloads/CASE_DEFENDANTS.csv", [
        ("ACTIVITY_ID", "activity_id", T), ("CASE_NUMBER", "case_number", T), ("DEFENDANT_NAME", "name", T),
        ("NAMED_IN_COMPLAINT_FLAG", "in_complaint", T), ("NAMED_IN_SETTLEMENT_FLAG", "in_settlement", T)]),
    "case_facilities": ("case_downloads/CASE_FACILITIES.csv", [
        ("ACTIVITY_ID", "activity_id", T), ("CASE_NUMBER", "case_number", T), ("REGISTRY_ID", "registry_id", T),
        ("FACILITY_NAME", "name", T), ("LOCATION_ADDRESS", "street", T), ("CITY", "city", T), ("STATE_CODE", "state", T),
        ("ZIP", "zip", T), ("PRIMARY_SIC_CODE", "sic", T), ("PRIMARY_NAICS_CODE", "naics", T)]),
    "case_penalties": ("case_downloads/CASE_PENALTIES.csv", [
        ("ACTIVITY_ID", "activity_id", T), ("CASE_NUMBER", "case_number", T), ("FED_PENALTY", "fed_penalty", N),
        ("ST_LCL_PENALTY", "state_local_penalty", N), ("TOTAL_SEP", "sep", N), ("COMPLIANCE_ACTION_COST", "compliance_cost", N),
        ("FEDERAL_COST_RECOVERY_AMT", "fed_cost_recovery", N), ("PENALTY_COLLECTED_AMT", "collected", N)]),
    "inspections": ("case_downloads/ICIS_FEC_EPA_INSPECTIONS.csv", [
        ("REGISTRY_ID", "registry_id", T), ("PGM_SYS_ACRNM", "program", T), ("PGM_SYS_ID", "program_id", T),
        ("ACTIVITY_ID", "activity_id", T), ("ACTIVITY_TYPE_DESC", "type", T), ("COMP_MONITOR_TYPES", "monitor_types", T),
        ("STATUTE_CODE", "statute", T), ("ACTUAL_BEGIN_DATE", "began", D), ("ACTUAL_END_DATE", "ended", D),
        ("AGENCY", "agency", T)]),
    "informal_actions": ("case_downloads/EPA_INFORMAL_ENFORCEMENT_ACTIONS.csv", [
        ("REGISTRY_ID", "registry_id", T), ("PGM_SYS_ACRNM", "program", T), ("PGM_SYS_ID", "program_id", T),
        ("AGENCY", "agency", T), ("ENF_TYPE_DESC", "type", T), ("ACHIEVED_DATE", "achieved", D), ("STATUTE", "statute", T)]),
}
INDEXES = {
    "facilities": ["registry_id", "state", "(lower(name))", "total_penalties", "formal_count"],  # plus the trigram index below
    "cases": ["activity_id", "case_number", "fiscal_year", "penalty_assessed"],
    "case_defendants": ["activity_id", "name_norm"],
    "case_facilities": ["activity_id", "registry_id"],
    "case_penalties": ["activity_id"],
    "inspections": ["registry_id", "began"],
    "informal_actions": ["registry_id"],
}
# table -> the column its differences are found by (rows sharing a value are compared and replaced together)
KEYS = {"facilities": "registry_id", "cases": "activity_id", "case_defendants": "activity_id", "case_facilities": "activity_id",
        "case_penalties": "activity_id", "inspections": "registry_id", "informal_actions": "registry_id"}
GROUPS = {"echo_exporter": ["facilities"],
          "case_downloads": ["cases", "case_defendants", "case_facilities", "case_penalties", "inspections", "informal_actions"],
          "frs_downloads": []}       # no table reads it (the exporter covers FRS); kept in the archive
BATCH = 20000
DATE_FORMATS = ("%m/%d/%Y", "%m-%d-%Y", "%Y-%m-%d")


def norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def conv(v: str, typ: str):
    v = (v or "").replace("\x00", "").strip()
    if v == "":
        return None
    try:
        if typ == I:
            return int(float(v))
        if typ == N:
            return float(v)
        if typ == D:
            for f in DATE_FORMATS:
                try:
                    return datetime.strptime(v, f).date()
                except ValueError:
                    pass
            return None
    except ValueError:
        return None
    return v


def published() -> dict:
    """zip -> (Last-Modified, size) as EPA has it now."""
    out = {}
    for z in ZIPS:
        h = fetch.head(BASE + z + ".zip")
        if not h.get("last-modified") or int(h.get("content-length") or 0) < 1000:
            raise SourceDown(f"epa: {z}.zip: EPA gives no date or an empty file")
        out[z] = (h["last-modified"], int(h["content-length"]))
    return out


def _when(stamp: str) -> datetime:
    return parsedate_to_datetime(stamp)


def newer(live: dict, held: dict) -> list:
    """The zips with a newer file than the one loaded. An older copy never replaces a newer load."""
    return [z for z in live if z not in held or _when(live[z][0]) > _when(held[z])]


def fetch_zip(z: str, stamp: str) -> bool:
    """Make /bulk/echo/<z> hold the files dated `stamp`. False: deferred to a quieter hour."""
    DIR.mkdir(parents=True, exist_ok=True)
    path, meta = DIR / f"{z}.zip", DIR / f"{z}.date"
    if meta.exists() and meta.read_text() == stamp and (DIR / z).is_dir():
        return True
    # always fetched: the servers share fetch history, so "unchanged" could mean the other one has it
    r = fetch.download(BASE + z + ".zip", path, source="epa", heavy=True, force=not fetch.FROM_ARCHIVE, status=print)
    if r.deferred:
        print("epa:", z, "download deferred to a quieter hour", flush=True)
        return False
    if r.path is None or not r.path.exists():
        raise RuntimeError(f"epa: {z}.zip not available")
    (DIR / z).mkdir(exist_ok=True)
    subprocess.run(["unzip", "-q", "-o", str(path), "-d", str(DIR / z)], check=True)
    meta.write_text(r.last_modified or stamp)
    print("downloaded", z, meta.read_text(), flush=True)
    return True


def held_dates(conn) -> dict:
    conn.execute("CREATE SCHEMA IF NOT EXISTS epa")
    conn.execute("CREATE TABLE IF NOT EXISTS epa.meta (key text PRIMARY KEY, value text)")
    return {r[0][4:]: r[1] for r in conn.execute("SELECT key, value FROM epa.meta WHERE key LIKE 'src:%'").fetchall()}


def set_meta(conn, key: str, value: str) -> None:
    conn.execute("INSERT INTO epa.meta VALUES (%s, %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (key, value))


def download() -> bool:
    live = published()
    with db.connect() as conn:
        held = held_dates(conn)
    return any([fetch_zip(z, live[z][0]) for z in newer(live, held)])


def stage(conn, table: str) -> int:
    """The file's rows in a TEMP table t_<table>, shaped like the live one."""
    rel, cols = TABLES[table]
    extra = ", name_norm text" if table == "case_defendants" else ""
    conn.execute(f"DROP TABLE IF EXISTS t_{table}")
    conn.execute(f"CREATE TEMP TABLE t_{table} ({', '.join(f'{c} {t}' for _, c, t in cols)}{extra})")
    names = [c for _, c, _ in cols] + (["name_norm"] if extra else [])

    def rows(rd):
        for row in rd:
            vals = [conv(row.get(src), t) for src, _, t in cols]
            if extra:
                vals.append(norm((row.get("DEFENDANT_NAME") or "").replace("\x00", "")))
            yield vals

    with open(DIR / rel, newline="", encoding="utf-8", errors="replace") as f, conn.cursor() as cur:
        n = db.copy_rows(cur, f"t_{table}", names, rows(csv.DictReader(f)))
    conn.execute(f"CREATE INDEX ON t_{table} ({KEYS[table]})")
    conn.execute(f"ANALYZE t_{table}")
    return n


def sync(conn, table: str, src: str, key: str) -> tuple[int, int]:
    """Make `table` hold the rows of `src`: every key whose set of rows differs is deleted and inserted again, BATCH keys a
    transaction. Returns (rows removed, rows written)."""
    cols = [r[0] for r in conn.execute("""SELECT attname FROM pg_attribute WHERE attrelid = %s::regclass AND attnum > 0
                                          AND NOT attisdropped ORDER BY attnum""", (src,)).fetchall()]
    names = ", ".join(cols)
    sums = lambda t: f"SELECT coalesce({key}, '') AS k, md5(string_agg(h, '' ORDER BY h)) AS s FROM (SELECT {key}, md5(ROW({names})::text) AS h FROM {t}) x GROUP BY 1"
    conn.execute(f"""CREATE TEMP TABLE sync_keys AS SELECT coalesce(n.k, o.k) AS k FROM ({sums(src)}) n FULL JOIN ({sums(table)}) o ON o.k = n.k
                     WHERE n.s IS DISTINCT FROM o.s""")
    keys = [r[0] for r in conn.execute("SELECT k FROM sync_keys").fetchall()]
    conn.execute("DROP TABLE sync_keys")
    conn.commit()
    gone = put = 0
    for i in range(0, len(keys), BATCH):
        some = keys[i:i + BATCH]
        where = f"({key} = ANY(%(k)s) OR (%(blank)s AND ({key} IS NULL OR {key} = '')))"
        args = {"k": [k for k in some if k], "blank": "" in some}
        gone += conn.execute(f"DELETE FROM {table} WHERE {where}", args).rowcount
        put += conn.execute(f"INSERT INTO {table} ({names}) SELECT {names} FROM {src} WHERE {where}", args).rowcount
        conn.commit()
    return gone, put


def apply_table(conn, table: str) -> int:
    """Write the staged t_<table> into epa.<table>. Returns rows written or removed."""
    live, src, key = f"epa.{table}", f"t_{table}", KEYS[table]
    if not conn.execute("SELECT to_regclass(%s) IS NOT NULL", (live,)).fetchone()[0]:       # the first build
        n = conn.execute(f"CREATE TABLE {live} AS SELECT * FROM {src}").rowcount
        if table == "facilities":
            conn.execute(f"CREATE INDEX ON {live} USING gin (lower(name) gin_trgm_ops)")
        for ix in INDEXES.get(table, []):
            conn.execute(f"CREATE INDEX ON {live} {ix if ix.startswith('(') else '(' + ix + ')'}")
        conn.commit()
        print(f"{table}: {n:,} rows (first build)", flush=True)
        return n
    now, held = (conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in (src, live))
    if not now or now < 0.9 * held:
        raise SourceDown(f"epa.{table}: the new file has {now:,} rows, {held:,} are loaded; nothing changed")
    gone, put = sync(conn, live, src, key)
    print(f"{table}: {now:,} rows, {put:,} written, {gone:,} removed or replaced", flush=True)
    return gone + put


def load(only: list[str] | None = None) -> int:
    """Stage and write the tables named (default: all). Refuses files older than what is loaded."""
    tables = only or list(TABLES)
    total = 0
    with db.connect() as conn:
        conn.execute("SET lock_timeout = '10s'")
        conn.execute("SET statement_timeout = '30min'")
        held = held_dates(conn)
        conn.commit()
        dates = {}
        for z, ts in GROUPS.items():
            if not set(ts) & set(tables):
                continue
            meta = DIR / f"{z}.date"
            have = meta.read_text() if meta.exists() else ""
            if not have or (not fetch.FROM_ARCHIVE and z in held and _when(have) < _when(held[z])):
                raise RuntimeError(f"epa: the {z} files here are from {have or 'an unknown date'}, the database holds {held.get(z)}: run download first")
            dates[z] = have
        for t in [t for ts in GROUPS.values() for t in ts if t in tables]:
            stage(conn, t)
            # CASE_ENFORCEMENTS carries no state: filled before comparing, so it does not read as a difference
            if t == "case_facilities" and "cases" in tables:
                conn.execute(STATE_SQL.format(cases="t_cases", facilities="t_case_facilities"))
                total += apply_table(conn, "cases")
            if t != "cases" or "case_facilities" not in tables:
                total += apply_table(conn, t)
                conn.commit()
        for z, d in dates.items():
            set_meta(conn, f"src:{z}", d)
        if dates:
            set_meta(conn, "data_date", max(_when(d) for d in dates.values()).date().isoformat())
        conn.commit()
    return total


STATE_SQL = """UPDATE {cases} c SET state = s.st FROM (SELECT activity_id, mode() WITHIN GROUP (ORDER BY state) AS st
    FROM {facilities} WHERE state ~ '^[A-Z][A-Z]$' GROUP BY activity_id) s
    WHERE s.activity_id = c.activity_id AND coalesce(c.state, '') = ''"""


def summarize() -> None:
    """epa.defendant_totals (written as differences) and the counts in epa.meta."""
    with db.connect() as conn:
        conn.execute("SET lock_timeout = '10s'")
        conn.execute("SET statement_timeout = '30min'")
        sql = """SELECT d.name_norm, (array_agg(d.name ORDER BY length(d.name), d.name))[1] AS name, count(DISTINCT d.activity_id) AS cases,
                        min(c.fiscal_year) AS first_year, max(c.fiscal_year) AS last_year,
                        sum(c.penalty_assessed) AS penalties, sum(c.cost_recovery) AS cost_recovery,
                        sum(c.compliance_action) AS compliance_action
                 FROM epa.case_defendants d JOIN epa.cases c USING (activity_id)
                 WHERE d.name_norm <> '' GROUP BY d.name_norm"""
        if conn.execute("SELECT to_regclass('epa.defendant_totals') IS NULL").fetchone()[0]:
            conn.execute(f"CREATE TABLE epa.defendant_totals AS {sql}")
            conn.execute("CREATE INDEX ON epa.defendant_totals (name_norm)")
            conn.execute("CREATE INDEX ON epa.defendant_totals USING gin (name_norm gin_trgm_ops)")
            conn.execute("CREATE INDEX ON epa.defendant_totals (penalties DESC NULLS LAST)")
        else:
            conn.execute(f"CREATE TEMP TABLE t_totals AS {sql}")
            sync(conn, "epa.defendant_totals", "t_totals", "name_norm")
        for k, sql in (("n_facilities", "SELECT count(*) FROM epa.facilities"), ("n_inspections", "SELECT count(*) FROM epa.inspections")):
            set_meta(conn, k, str(conn.execute(sql).fetchone()[0]))
        conn.commit()
        print("defendant_totals", conn.execute("SELECT count(*) FROM epa.defendant_totals").fetchone()[0])


def update() -> int:
    """The nightly command. 0: rows written, 9: nothing new."""
    lock = db.only_one("epa")
    if lock is None:
        print("epa: another loader is running")
        return 3
    try:
        live = published()
        with db.connect() as conn:
            held = held_dates(conn)
        todo = newer(live, held)
        ready = [z for z in todo if fetch_zip(z, live[z][0])]
        tables = [t for z in ready for t in GROUPS[z]]
        n = load(tables) if tables else 0
        if n:
            summarize()
        with db.connect() as conn:
            if "frs_downloads" in ready:
                set_meta(conn, "src:frs_downloads", (DIR / "frs_downloads.date").read_text())
            if len(ready) == len(todo):
                # 'loaded': the day what we hold was last seen to be current (app/freshness reads it)
                set_meta(conn, "loaded", date.today().isoformat())
        print(f"epa: {n:,} rows written or removed" if ready else "epa: nothing newer at EPA" if not todo else "epa: download deferred")
        return 0 if n else 9
    finally:
        lock.close()


def status() -> None:
    conn = db.connect()
    for t in list(TABLES) + ["defendant_totals"]:
        try:
            print(t, conn.execute(f"SELECT count(*) FROM epa.{t}").fetchone()[0])
        except Exception as e:
            conn.rollback()
            print(t, "missing", str(e)[:60])
    try:
        print(conn.execute("SELECT key, value FROM epa.meta").fetchall())
    except Exception:
        conn.rollback()


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "download":
        download()
    elif cmd == "load":
        load(sys.argv[2:] or None)
    elif cmd == "summarize":
        summarize()
    elif cmd in ("nightly", "update"):
        sys.exit(update())
    else:
        status()
