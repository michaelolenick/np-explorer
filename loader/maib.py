"""UK Marine Accident Investigation Branch (MAIB) open data: occurrences, vessels, affected persons (owner, 2026-12-03).

Source: https://maps.dft.gov.uk/maib-data-portal/web-pages/download_files_section.html (Open Government Licence v3.0).
Three semicolon-separated CSVs in /bulk/maib, linked by Occurrence_Id, Vessel_Profile_Id and Affected_Person_Id. The data is
anonymised: no vessel names, dates rounded down to the month. Tables in schema maib, every column kept (snake_case).

  python -m loader.maib update     NIGHTLY: new or changed GOV.UK reports every run, the CSVs checked weekly (exit 9: nothing new)
  python -m loader.maib download   fetch the three CSVs (and the how-to PDF) into /bulk/maib
  python -m loader.maib load       write the differences between the CSVs and the three tables

The data portal sends no ETag or Last-Modified and says "republished biannually", so the check downloads the files and compares their
hash with the one recorded in maib.checks; only differing rows are written. State is in the database, never taken from local files.
"""
from __future__ import annotations

import csv
import hashlib
import os
import re
import sys
from datetime import date
from pathlib import Path

from loader import db, fetch

DIR = Path("/bulk/maib")
BASE = "https://maps.dft.gov.uk/maib-data-portal/"
FILES = {"occurrences": "csv-files/occurrences.csv", "vessels": "csv-files/vessels.csv",
         "affected_persons": "csv-files/affected_persons.csv"}
INT = {"year_reported", "year_built", "deaths_crew", "deaths_passenger", "deaths_other", "deaths_total", "injuries_crew",
       "injuries_passenger", "injuries_other", "injuries_total", "sequence_no", "age"}
FLOAT = {"latitude", "longitude", "registered_length_in_metres", "loa_length_overall_in_metres", "gt_gross_tonnage"}
DATE = {"local_date_main_event", "publication_date", "occurrence_record_modified_on", "last_updated_at", "occurrences_reported_from",
        "occurrences_reported_to", "vessel_record_modified_on", "affected_person_record_modified_on"}
INDEXES = ["CREATE INDEX IF NOT EXISTS maib_occ_year ON maib.occurrences (year_reported)",
           "CREATE INDEX IF NOT EXISTS maib_occ_event ON maib.occurrences (main_event_l1)",
           "CREATE INDEX IF NOT EXISTS maib_occ_port ON maib.occurrences (port_of_accident_l2)",
           "CREATE INDEX IF NOT EXISTS maib_occ_sev ON maib.occurrences (occurrence_severity)",
           "CREATE INDEX IF NOT EXISTS maib_ves_occ ON maib.vessels (occurrence_id)",
           "CREATE INDEX IF NOT EXISTS maib_ves_type ON maib.vessels (ship_craft_type_l1)",
           "CREATE INDEX IF NOT EXISTS maib_per_occ ON maib.affected_persons (occurrence_id)",
           "CREATE INDEX IF NOT EXISTS maib_per_ves ON maib.affected_persons (vessel_profile_id)"]


def snake(h: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", h.strip().lower()).strip("_")


def typ(col: str) -> str:
    return "integer" if col in INT else "double precision" if col in FLOAT else "date" if col in DATE else "text"


def val(col: str, v: str):
    v = (v or "").strip()
    if v == "":
        return None
    try:
        if col in INT:
            return int(float(v))
        if col in FLOAT:
            return float(v)
        if col in DATE:
            return date.fromisoformat(v[:10])
    except ValueError:
        return None
    return v


def download() -> None:
    DIR.mkdir(parents=True, exist_ok=True)
    for name, path in {**FILES, "How_To_Use_MAIB_Data": "pbix-how-to/How_To_Use_MAIB_Data.pdf"}.items():
        dest = DIR / (name + (".pdf" if path.endswith(".pdf") else ".csv"))
        r = fetch.download(BASE + path, dest, source="maib", timeout=300)
        if r.deferred:
            print(f"maib: {dest.name} download deferred to a quieter hour; nothing new this run")
            continue
        if r.path is None or not r.path.exists():
            print(f"maib: {dest.name} not available")
            continue
        print(f"maib: {dest} {dest.stat().st_size:,} bytes ({r.status})")


CSV_EVERY_DAYS = 7
# whole-file stamps that move on every republish: stored with new rows, not compared
STAMPS = ("last_updated_at", "occurrences_reported_from", "occurrences_reported_to")
CHECKS = """CREATE TABLE IF NOT EXISTS maib.checks (id bigserial PRIMARY KEY, source text NOT NULL, checked_at timestamptz NOT NULL DEFAULT now(),
    ok boolean NOT NULL, changed int NOT NULL DEFAULT 0, sha text, data_date date, note text)"""


def data_date(path: Path) -> date | None:
    """The newest Last_Updated_At (or record-modified) date inside a CSV."""
    best = None
    with open(path, encoding="utf-8-sig", newline="") as f:
        rd = csv.reader(f, delimiter=";")
        cols = [snake(h) for h in next(rd)]
        idx = [i for i, c in enumerate(cols) if c == "last_updated_at" or c.endswith("_record_modified_on")]
        for row in rd:
            for i in idx:
                d = val(cols[i], row[i]) if i < len(row) else None
                if d and (best is None or d > best):
                    best = d
    return best


def load_table(conn, name: str, path: Path) -> tuple[int, int]:
    """Write only the rows that differ. Returns (added, removed); a changed row counts in both."""
    with open(path, encoding="utf-8-sig", newline="") as f:
        rd = csv.reader(f, delimiter=";")
        cols = [snake(h) for h in next(rd)]
        conn.execute(f"CREATE TABLE IF NOT EXISTS maib.{name} ({', '.join(f'{c} {typ(c)}' for c in cols)})")
        have = {r[0] for r in conn.execute("SELECT column_name FROM information_schema.columns WHERE table_schema = 'maib' AND table_name = %s",
                                           (name,)).fetchall()}
        for c in cols:
            if c not in have:
                conn.execute(f"ALTER TABLE maib.{name} ADD COLUMN {c} {typ(c)}")
        return db.write_differences(conn, f"maib.{name}", cols, ([val(c, v) for c, v in zip(cols, row)] for row in rd if row),
                                    ignore=STAMPS)


def load(folder: Path = DIR) -> int:
    """All three tables in one transaction. Refuses files older than the data already loaded. Returns rows written."""
    with db.connect() as conn:
        conn.execute("CREATE SCHEMA IF NOT EXISTS maib")
        conn.execute(CHECKS)
        newest = data_date(folder / "occurrences.csv")
        held = None
        if conn.execute("SELECT to_regclass('maib.occurrences')").fetchone()[0]:
            held = conn.execute("SELECT max(last_updated_at) FROM maib.occurrences").fetchone()[0]
        if held and (newest is None or newest < held):
            raise RuntimeError(f"maib: the CSV is dated {newest}, the tables hold {held}; not loading an older file")
        total = 0
        for name in FILES:
            added, removed = load_table(conn, name, folder / f"{name}.csv")
            total += added + removed
            print(f"maib.{name}: +{added:,} -{removed:,} rows", flush=True)
        for q in INDEXES:
            conn.execute(q)
        if total:
            for name in FILES:
                conn.execute(f"ANALYZE maib.{name}")
        conn.commit()
    return total


def file_hash(folder: Path) -> str:
    h = hashlib.sha256()
    for name in FILES:
        h.update((folder / f"{name}.csv").read_bytes())
    return h.hexdigest()


def update_csv(force: bool = False) -> int:
    """Check the portal's CSVs (at most weekly), load the differences when the files changed. Returns rows written."""
    with db.connect() as conn:
        conn.execute(CHECKS)
        recent = conn.execute("SELECT 1 FROM maib.checks WHERE source = 'csv' AND ok AND checked_at > now() - make_interval(days => %s)",
                              (CSV_EVERY_DAYS,)).fetchone()
        last = conn.execute("SELECT sha FROM maib.checks WHERE source = 'csv' AND ok AND sha IS NOT NULL ORDER BY id DESC LIMIT 1").fetchone()
        conn.commit()
    if recent and not force:
        return 0
    new = DIR / "new"
    new.mkdir(parents=True, exist_ok=True)
    for name, path in FILES.items():
        dest = new / f"{name}.csv"
        dest.unlink(missing_ok=True)          # always the server's current copy, never a file left on this disk
        r = fetch.download(BASE + path, dest, source="maib", timeout=300, force=True)
        if r.path is None or not dest.exists():
            raise RuntimeError(f"maib: {dest.name} not downloaded ({r.status})")
    sha, newest = file_hash(new), data_date(new / "occurrences.csv")
    wrote = 0 if last and last[0] == sha else load(new)
    for name in FILES:
        os.replace(new / f"{name}.csv", DIR / f"{name}.csv")
    with db.connect() as conn:
        conn.execute("INSERT INTO maib.checks (source, ok, changed, sha, data_date) VALUES ('csv', true, %s, %s, %s)", (wrote, sha, newest))
        conn.commit()
    print(f"maib csv: data dated {newest}, {wrote:,} rows written", flush=True)
    return wrote


def update() -> int:
    """One nightly command. Exit code: 0 something new, 9 nothing new, 1 a failure."""
    from loader import maib_reports
    lock = db.only_one("maib")
    if lock is None:
        print("maib: an update is already running")
        return 3
    changed, failed = 0, False
    for part in (maib_reports.update, update_csv):
        try:
            changed += part()
        except Exception as e:  # noqa: BLE001 - the other part still runs
            failed = True
            print(f"maib: {part.__module__}.{part.__name__} FAILED {type(e).__name__}: {e}", flush=True)
    lock.close()
    return 1 if failed else (0 if changed else 9)


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "load"
    if cmd == "update":
        sys.exit(update())
    {"download": download, "load": load}[cmd]()
