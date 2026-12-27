"""US public school districts (owner, 2026-12-05): every LEA in the federal Common Core of Data, with SAIPE poverty estimates
and Census F-33 finances, through the Urban Institute Education Data Portal (https://educationdata.urban.org, open, no key).

Los Altos was missing because FURP's "Schools" were only colleges (IPEDS): a district is a government body, files no 990 or
Form ADV, so no loaded source could contain it. Tables in schema k12, every API column kept (snake_case). Files in /bulk/k12.

  python -m loader.k12 download   fetch directory, saipe and finance JSON into /bulk/k12 (resumable, one file per state)
  python -m loader.k12 load       replace k12.directory, k12.saipe, k12.finance from the files (idempotent)
  python -m loader.k12 probe      show which finance endpoint and year answer
  python -m loader.k12 update     WEEKLY: asks only whether the portal has a year newer than the one loaded (exit 9: no); then fetches
                                  that dataset and writes only the rows that differ
"""
from __future__ import annotations

import datetime

import json
import re
import sys
import tarfile
from pathlib import Path

from loader import db
from loader import fetch as polite   # this module has its own fetch(path, fips), so the helper is imported under another name

DIR = Path("/bulk/k12")
API = "https://educationdata.urban.org/api/v1/school-districts/"
FIPS = [1, 2, 4, 5, 6, 8, 9, 10, 11, 12, 13, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26, 27, 28, 29, 30, 31, 32, 33, 34, 35,
        36, 37, 38, 39, 40, 41, 42, 44, 45, 46, 47, 48, 49, 50, 51, 53, 54, 55, 56, 60, 66, 69, 72, 78]
# dataset -> (path template, year candidates newest first)
SETS = {"directory": ("ccd/directory/{y}/", [2023, 2022]),
        "saipe": ("saipe/{y}/", [2023, 2022, 2021]),
        "finance": ("ccd/finance/{y}/", [2021, 2020, 2019, 2018])}


def get(url: str):
    """One request to the Education Data Portal's open API through loader.fetch (paced, retried on 429/5xx, shared User-Agent)."""
    r = polite.get(url, headers={"Accept": "application/json"}, timeout=180, crawl=False)
    r.raise_for_status()
    return r.json()


def fetch(path: str, fips: int):
    url = f"{API}{path}?fips={fips}&per_page=5000"
    out = []
    while url:
        d = get(url)
        out += d.get("results") or []
        url = d.get("next")
    return out


def pick_year(name: str) -> int | None:
    path, years = SETS[name]
    for y in years:
        try:
            d = get(f"{API}{path.format(y=y)}?fips=6&per_page=1")
        except Exception:  # noqa: BLE001
            continue
        if d.get("results"):
            return y
    return None


def probe() -> None:
    for name in SETS:
        y = pick_year(name)
        print(name, y)
        if y:
            d = get(f"{API}{SETS[name][0].format(y=y)}?fips=6&per_page=1")
            print("  ", d["count"], "CA rows;", sorted(d["results"][0].keys())[:60])


def _restore() -> None:
    """--from-archive: unpack the archived bundle of the per-state JSON files into DIR; no request to the portal."""
    from loader import rawarchive
    tar = DIR / "k12.tar"
    rawarchive.restore("k12", tar, name="k12.tar", date=polite.FROM_ARCHIVE)
    with tarfile.open(tar) as tf:
        tf.extractall(DIR, filter="data")
    tar.unlink()
    print("k12: restored", len(list(DIR.glob("*_*_*.json"))), "files from the raw archive")


def download() -> None:
    DIR.mkdir(parents=True, exist_ok=True)
    if polite.FROM_ARCHIVE:
        _restore()
        return
    for name in SETS:
        y = pick_year(name)
        if not y:
            print(name, "no year answered; skipped")
            continue
        for fips in FIPS:
            f = DIR / f"{name}_{y}_{fips}.json"
            if f.exists():
                continue
            rows = fetch(SETS[name][0].format(y=y), fips)
            f.write_text(json.dumps(rows))
            print(name, y, fips, len(rows), flush=True)
    polite.archive_dir("k12", DIR, name="k12.tar")


def snake(h: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", h.strip().lower()).strip("_")


def table_of(rows: list[dict]) -> tuple[dict[str, str], list]:
    """(column -> type, row tuples) for the API's records."""
    cols: dict[str, str] = {}
    for r in rows:
        for k, v in r.items():
            c = snake(k)
            if v is None:
                cols.setdefault(c, "")
            elif isinstance(v, (int, float)) and not isinstance(v, bool):
                if cols.get(c) in (None, "", "bigint"):
                    cols[c] = "double precision" if isinstance(v, float) or cols.get(c) == "double precision" else "bigint"
            else:
                cols[c] = "text"
    cols = {c: t or "text" for c, t in cols.items()}
    if "leaid" in cols:
        cols["leaid"] = "text"
    names = list(cols)

    def conv(c, v):
        if v is None:
            return None
        if cols[c] == "text":
            s = str(v)
            if c == "leaid":
                s = s.zfill(7)
            return s
        return v
    out = []
    for r in rows:
        key = {snake(k): k for k in r}
        out.append([conv(c, r.get(key.get(c, c))) for c in names])
    return cols, out


def load_set(conn, name: str) -> int:
    files = sorted(DIR.glob(f"{name}_*_*.json"))
    if not files:
        return 0
    rows = []
    for f in files:
        rows += json.loads(f.read_text())
    cols, data = table_of(rows)
    held = conn.execute("SELECT to_regclass(%s) IS NOT NULL", (f"k12.{name}",)).fetchone()[0]
    if held:          # never drop a loaded table: only the rows that differ are written
        return write_set(conn, name, cols, data)
    conn.execute(f"CREATE TABLE k12.{name} ({', '.join(f'{c} {t}' for c, t in cols.items())})")
    with conn.cursor() as cur:
        return db.copy_rows(cur, f"k12.{name}", list(cols), data)


def write_set(conn, name: str, cols: dict, data: list) -> int:
    have = {r[0] for r in conn.execute("SELECT column_name FROM information_schema.columns WHERE table_schema = 'k12' AND table_name = %s",
                                       (name,)).fetchall()}
    for c, t in cols.items():
        if c not in have:
            conn.execute(f"SET LOCAL lock_timeout = '10s'")
            conn.execute(f"ALTER TABLE k12.{name} ADD COLUMN {c} {t}")
    added, removed = db.write_differences(conn, f"k12.{name}", list(cols), data)
    print(f"k12.{name}: {added:,} rows added or changed, {removed:,} removed or replaced", flush=True)
    return len(data)


def load() -> None:
    with db.connect() as conn:
        conn.execute("CREATE SCHEMA IF NOT EXISTS k12")
        for name in SETS:
            print(f"k12.{name}: {load_set(conn, name):,} rows", flush=True)
        for q in ["CREATE EXTENSION IF NOT EXISTS pg_trgm",
                  "CREATE INDEX IF NOT EXISTS k12_dir_leaid ON k12.directory (leaid)",
                  "CREATE INDEX IF NOT EXISTS k12_dir_state ON k12.directory (state_location)",
                  "CREATE INDEX IF NOT EXISTS k12_dir_name ON k12.directory USING gin (lower(lea_name) gin_trgm_ops)",
                  "CREATE INDEX IF NOT EXISTS k12_saipe_leaid ON k12.saipe (leaid)",
                  "CREATE INDEX IF NOT EXISTS k12_fin_leaid ON k12.finance (leaid)"]:
            try:
                conn.execute(q)
            except Exception as e:  # noqa: BLE001
                conn.rollback()
                print("index skipped:", e)
        conn.commit()


CHECKS = """CREATE TABLE IF NOT EXISTS k12.checks (id bigserial PRIMARY KEY, checked_at timestamptz NOT NULL DEFAULT now(),
    ok boolean NOT NULL, version text, changed integer NOT NULL DEFAULT 0, note text)"""


def newer_year(name: str, held: int, today: int) -> int | None:
    """The newest year after `held` the portal answers for, or None."""
    for y in range(today, held, -1):
        try:
            d = get(f"{API}{SETS[name][0].format(y=y)}?fips=6&per_page=1")
        except Exception as e:  # noqa: BLE001 - a year that does not exist answers 4xx
            if "404" in str(e) or "400" in str(e):
                continue
            raise
        if d.get("results"):
            return y
    return None


def update() -> int:
    """Exit code: 0 a new year was loaded, 9 nothing new."""
    lock = db.only_one("k12")
    if lock is None:
        return 3
    with db.connect() as conn:
        db.setup(conn, CHECKS)
        if conn.execute("SELECT 1 FROM k12.checks WHERE ok AND checked_at > now() - interval '6 days 12 hours'").fetchone():
            print("k12: checked this week")
            return 9
        held = {n: conn.execute(f"SELECT max(year) FROM k12.{n}").fetchone()[0] for n in SETS}
    changed, years = 0, dict(held)
    for name in SETS:
        y = newer_year(name, held[name], datetime.date.today().year)
        if not y:
            continue
        rows = []
        for fips in FIPS:
            rows += fetch(SETS[name][0].format(y=y), fips)
        polite.archive_bytes("k12", f"{name}_{y}.json", json.dumps(rows).encode(), url=API + SETS[name][0].format(y=y))
        cols, data = table_of(rows)
        with db.connect() as conn:
            write_set(conn, name, cols, data)
        changed, years[name] = changed + len(data), y
    with db.connect() as conn:
        conn.execute("INSERT INTO k12.checks (ok, version, changed) VALUES (true, %s, %s)",
                     (" ".join(f"{n}:{y}" for n, y in years.items()), changed))
    print(f"k12: years {years}, {changed:,} rows of a newer year")
    lock.close()
    return 0 if changed else 9


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "load"
    if cmd == "update":
        sys.exit(update())
    {"download": download, "load": load, "probe": probe}[cmd]()
