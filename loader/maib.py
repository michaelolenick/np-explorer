"""UK Marine Accident Investigation Branch (MAIB) open data: occurrences, vessels, affected persons (owner, 2026-12-03).

Source: https://maps.dft.gov.uk/maib-data-portal/web-pages/download_files_section.html (Open Government Licence v3.0).
Three semicolon-separated CSVs in /bulk/maib, linked by Occurrence_Id, Vessel_Profile_Id and Affected_Person_Id. The data is
anonymised: no vessel names, dates rounded down to the month. Tables in schema maib, every column kept (snake_case).

  python -m loader.maib download   fetch the three CSVs (and the how-to PDF) into /bulk/maib
  python -m loader.maib load       replace the three tables from the CSVs (idempotent)
"""
from __future__ import annotations

import csv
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


def load_table(conn, name: str) -> int:
    with open(DIR / f"{name}.csv", encoding="utf-8-sig", newline="") as f:
        rd = csv.reader(f, delimiter=";")
        cols = [snake(h) for h in next(rd)]
        conn.execute(f"DROP TABLE IF EXISTS maib.{name}")
        conn.execute(f"CREATE TABLE maib.{name} ({', '.join(f'{c} {typ(c)}' for c in cols)})")
        with conn.cursor() as cur:
            return db.copy_rows(cur, f"maib.{name}", cols, ([val(c, v) for c, v in zip(cols, row)] for row in rd if row))


def load() -> None:
    with db.connect() as conn:
        conn.execute("CREATE SCHEMA IF NOT EXISTS maib")
        for name in FILES:
            n = load_table(conn, name)
            print(f"maib.{name}: {n:,} rows")
        for q in INDEXES:
            conn.execute(q)
        conn.execute("ANALYZE maib.occurrences")
        conn.execute("ANALYZE maib.vessels")
        conn.execute("ANALYZE maib.affected_persons")
        conn.commit()


if __name__ == "__main__":
    {"download": download, "load": load}[sys.argv[1] if len(sys.argv) > 1 else "load"]()
