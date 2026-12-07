"""EPA ECHO: facilities, inspections, enforcement cases, penalties (owner request 2026-12-07).

Source: https://echo.epa.gov/tools/data-downloads (US government work, public domain; EPA asks for the data date to be shown).
Zips live in /bulk/echo: echo_exporter (one row per FRS facility with compliance, inspection and penalty summaries),
case_downloads (civil/criminal enforcement cases, defendants, facilities, penalties, inspections, informal actions),
frs_downloads (FRS registry). Tables in schema epa; each is built next to the live one and swapped in a single transaction.

  python -m loader.epa download    fetch the zips (conditional on Last-Modified) and unzip them into /bulk/echo
  python -m loader.epa load        rebuild every table from the CSVs
  python -m loader.epa summarize   company-level rollups (epa.defendant_totals, epa.facility_owner_names)
  python -m loader.epa status
  python -m loader.epa nightly     download; if anything changed: load + summarize
"""
from __future__ import annotations

import csv
import os
import re
import subprocess
import sys
import urllib.request
from datetime import date, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path

from loader import db

DIR = Path("/bulk/echo")
BASE = "https://echo.epa.gov/files/echodownloads/"
UA = "FURP research (+https://furp.org)"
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


def download() -> bool:
    DIR.mkdir(parents=True, exist_ok=True)
    changed = False
    for z in ZIPS:
        path = DIR / f"{z}.zip"
        req = urllib.request.Request(BASE + z + ".zip", method="HEAD", headers={"User-Agent": UA})
        remote = parsedate_to_datetime(urllib.request.urlopen(req, timeout=60).headers["Last-Modified"]).timestamp()
        if path.exists() and path.stat().st_mtime >= remote - 1:
            continue
        subprocess.run(["curl", "-sS", "-A", UA, "-o", str(path) + ".part", BASE + z + ".zip"], check=True)
        os.replace(str(path) + ".part", path)
        os.utime(path, (remote, remote))
        (DIR / z).mkdir(exist_ok=True)
        subprocess.run(["unzip", "-q", "-o", str(path), "-d", str(DIR / z)], check=True)
        changed = True
        print("downloaded", z, flush=True)
    return changed


def load_table(conn, table: str) -> int:
    rel, cols = TABLES[table]
    new = f"epa.{table}_new"
    conn.execute(f"DROP TABLE IF EXISTS {new}")
    defs = ", ".join(f"{c} {t}" for _, c, t in cols)
    extra = ", name_norm text" if table == "case_defendants" else ""
    conn.execute(f"CREATE TABLE {new} ({defs}{extra})")
    names = [c for _, c, _ in cols] + (["name_norm"] if extra else [])
    n = 0
    with open(DIR / rel, newline="", encoding="utf-8", errors="replace") as f, conn.cursor() as cur:
        rd = csv.DictReader(f)
        with cur.copy(f"COPY {new} ({', '.join(names)}) FROM STDIN") as cp:
            for row in rd:
                vals = [conv(row.get(src), t) for src, _, t in cols]
                if extra:
                    vals.append(norm((row.get("DEFENDANT_NAME") or "").replace("\x00", "")))
                cp.write_row(vals)
                n += 1
    if table == "facilities":
        conn.execute(f"CREATE INDEX ON {new} USING gin (lower(name) gin_trgm_ops)")
    for ix in INDEXES.get(table, []):
        conn.execute(f"CREATE INDEX ON {new} {ix if ix.startswith('(') else '(' + ix + ')'}")
    conn.execute(f"ALTER TABLE {new} SET (autovacuum_enabled = true)")
    conn.commit()
    with conn.transaction():
        conn.execute(f"DROP TABLE IF EXISTS epa.{table}")
        conn.execute(f"ALTER TABLE {new} RENAME TO {table}")
    return n


def load(only: list[str] | None = None) -> None:
    conn = db.connect()
    conn.execute("CREATE SCHEMA IF NOT EXISTS epa")
    conn.commit()
    for t in (only or TABLES):
        print(t, load_table(conn, t), flush=True)
    # FRS registry rows not in the exporter (name, address, coordinates) are not needed: the exporter covers FRS
    conn.execute("CREATE TABLE IF NOT EXISTS epa.meta (key text PRIMARY KEY, value text)")
    stamp = max(p.stat().st_mtime for p in (DIR / z for z in ZIPS) if p.exists())
    conn.execute("INSERT INTO epa.meta VALUES ('data_date', %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                 (date.fromtimestamp(stamp).isoformat(),))
    conn.execute("INSERT INTO epa.meta VALUES ('loaded', %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                 (date.today().isoformat(),))
    conn.commit()


def summarize() -> None:
    conn = db.connect()
    # CASE_ENFORCEMENTS carries no state: a case's state is the most common state of its facilities
    conn.execute("""UPDATE epa.cases c SET state = s.st FROM (SELECT activity_id, mode() WITHIN GROUP (ORDER BY state) AS st
                    FROM epa.case_facilities WHERE state ~ '^[A-Z][A-Z]$' GROUP BY activity_id) s
                    WHERE s.activity_id = c.activity_id AND coalesce(c.state, '') = ''""")
    conn.execute("CREATE INDEX IF NOT EXISTS epa_cases_state ON epa.cases (state)")
    conn.commit()
    new = "epa.defendant_totals_new"
    conn.execute(f"DROP TABLE IF EXISTS {new}")
    conn.execute(f"""
        CREATE TABLE {new} AS
        SELECT d.name_norm, (array_agg(d.name ORDER BY length(d.name)))[1] AS name, count(DISTINCT d.activity_id) AS cases,
               min(c.fiscal_year) AS first_year, max(c.fiscal_year) AS last_year,
               sum(c.penalty_assessed) AS penalties, sum(c.cost_recovery) AS cost_recovery,
               sum(c.compliance_action) AS compliance_action
        FROM epa.case_defendants d JOIN epa.cases c USING (activity_id)
        WHERE d.name_norm <> '' GROUP BY d.name_norm""")
    conn.execute(f"CREATE INDEX ON {new} (name_norm)")
    conn.execute(f"CREATE INDEX ON {new} USING gin (name_norm gin_trgm_ops)")
    conn.execute(f"CREATE INDEX ON {new} (penalties DESC NULLS LAST)")
    conn.commit()
    with conn.transaction():
        conn.execute("DROP TABLE IF EXISTS epa.defendant_totals")
        conn.execute(f"ALTER TABLE {new} RENAME TO defendant_totals")
    for k, sql in (("n_facilities", "SELECT count(*) FROM epa.facilities"), ("n_inspections", "SELECT count(*) FROM epa.inspections")):
        conn.execute("INSERT INTO epa.meta VALUES (%s, %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                     (k, str(conn.execute(sql).fetchone()[0])))
    conn.commit()
    print("defendant_totals", conn.execute("SELECT count(*) FROM epa.defendant_totals").fetchone()[0])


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
    elif cmd == "nightly":
        if download():
            load()
            summarize()
    else:
        status()
