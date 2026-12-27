"""Average undergraduate tuition by academic year: NCES Digest of Education Statistics Table 330.10.

The Digest publishes one edition a year (d24 = 2024, covering 1963-64 through 2023-24). refresh() looks for the
newest edition by plain GET (newest first; robots.txt honored), and replaces tuition_averages in one transaction
only when the edition or the file changed. Run weekly by the student loan cron (loader/student_loans.py refresh):

    python -m loader.tuition refresh
    python -m loader.tuition update      WEEKLY: the same, recorded in tuition_checks (exit 9: nothing new); only rows that differ
"""

from __future__ import annotations

import datetime as dt
import hashlib
import io
import re
import sys
from pathlib import Path

from loader import db, fetch

URL = "https://nces.ed.gov/programs/digest/d{yy:02d}/tables/xls/tabn330.10.xlsx"
RAW = Path("/bulk/tuition")   # the Digest workbook, kept as tabn330.10-dYY.xlsx (also in the raw archive, source "tuition")
FIRST_EDITION = 22          # oldest edition checked (d22)

SECTIONS = {"all institutions": "all", "public institutions": "public", "private institutions": "private",
            "nonprofit": "private_nonprofit", "for-profit": "private_for_profit"}
LEVELS = ("all", "4-year", "2-year")
# Column positions in Table 330.10 (0 = the year label): current dollars 1-12, constant dollars 13-24.
COLS = {"total_current": (1, 2, 3), "tuition_fees_current": (4, 5, 6),
        "total_constant": (13, 14, 15), "tuition_fees_constant": (16, 17, 18)}
_YEAR = re.compile(r"^(\d{4})-(\d{4}|\d{2})")   # 1999-2000 before 1976-77


def _num(v):
    """'$1,248' or '1,248' -> 1248.0; blanks, dashes and NCES symbols (---, †, ‡, #) -> None."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).replace("$", "").replace(",", "").strip()
    try:
        return float(s)
    except ValueError:
        return None


def parse_rows(rows) -> tuple[list[dict], str]:
    """Rows of the table (lists of cell values) -> ([{control, level, year_start, academic_year, ...}], constant_base)."""
    base = None
    for r in rows[:6]:
        for c in r:
            m = re.search(r"Constant (\d{4}-\d{2}) dollars", str(c or ""))
            if m:
                base = m.group(1)
    if not base:
        raise ValueError("Table 330.10: no 'Constant YYYY-YY dollars' header")
    out, section, seen = [], None, set()
    for r in rows:
        label = re.sub(r"\\\d+(,\d+)*\\", "", str(r[0] or "")).strip()   # footnote markers like \5\
        key = label.lower()
        if key in SECTIONS and not any(_num(c) is not None for c in r[1:]):
            section = SECTIONS[key]
            continue
        m = _YEAR.match(label)
        if not m or not section:
            continue
        year = int(m.group(1))
        for i, level in enumerate(LEVELS):
            rec = {"control": section, "level": level, "year_start": year, "academic_year": m.group(0)}
            for field, idx in COLS.items():
                rec[field] = _num(r[idx[i]]) if idx[i] < len(r) else None
            if all(rec[f] is None for f in COLS):
                continue
            if (section, level, year) in seen:
                raise ValueError(f"Table 330.10: {section} {level} {year} appears twice")
            seen.add((section, level, year))
            out.append(rec)
    return out, base


def _robots_ok() -> bool:
    return fetch.robots_allowed(URL.format(yy=FIRST_EDITION))


def latest(status=print) -> tuple[int, str, bytes] | None:
    """(edition year, url, file bytes) of the newest edition found, newest first. A header probe finds the edition (a missing
    one answers 404 or a page that is not a spreadsheet); the file itself comes through loader.fetch.download (archived)."""
    for yy in range(dt.date.today().year % 100 + 1, FIRST_EDITION - 1, -1):
        url = URL.format(yy=yy)
        dest = RAW / f"tabn330.10-d{yy:02d}.xlsx"      # one dest name per edition: also the archive key
        if fetch.FROM_ARCHIVE:                           # no probing: the newest archived edition
            try:
                r = fetch.download(url, dest, source="tuition", status=status)
            except Exception:  # noqa: BLE001 - this edition is not in the archive
                continue
            return 2000 + yy, url, Path(r.path).read_bytes()
        try:
            h = fetch.head(url)
        except fetch.FetchError:
            continue
        if "spreadsheet" in h.get("content-type", ""):
            r = fetch.download(url, dest, source="tuition", status=status)
            if r.deferred or r.path is None:
                return None
            return 2000 + yy, url, Path(r.path).read_bytes()
    return None


def refresh(status=print) -> bool:
    """True when the table is current (loaded or unchanged); False when nothing could be fetched or parsed."""
    import openpyxl
    if not fetch.FROM_ARCHIVE and not _robots_ok():
        status("tuition: robots.txt disallows the Digest tables; not fetched")
        return False
    found = latest(status)
    if not found:
        status("tuition: no Table 330.10 edition found")
        return False
    edition, url, data = found
    sha = hashlib.sha256(data).hexdigest()
    with db.connect() as conn:
        have = conn.execute("SELECT max(edition_year), max(file_sha256) FROM tuition_averages").fetchone()
        if have and have[0] == edition and have[1] == sha:
            status(f"tuition: Digest {edition} already loaded")
            return True
        ws = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True).worksheets[0]
        rows, base = parse_rows([list(r) for r in ws.iter_rows(values_only=True)])
        if len(rows) < 100:
            status(f"tuition: only {len(rows)} rows parsed from {url}; keeping the previous data")
            return False
        if have and have[0] and edition < have[0]:
            status(f"tuition: the newest edition found ({edition}) is older than the one loaded ({have[0]}); keeping the data")
            return False
        with conn.transaction():
            extra = {"base": base, "edition": edition, "url": url, "sha": sha}
            db.write_differences(conn, "tuition_averages", TABLE_COLS,
                                 [tuple({**r, **extra}[k] for k in KEYS) for r in rows])
    status(f"tuition: loaded Digest {edition} ({len(rows)} rows, constant {base} dollars)")
    return True


TABLE_COLS = ["control", "level", "year_start", "academic_year", "tuition_fees_current", "tuition_fees_constant",
        "total_current", "total_constant", "constant_base", "edition_year", "source_url", "file_sha256"]
KEYS = TABLE_COLS[:8] + ["base", "edition", "url", "sha"]
CHECKS = """CREATE TABLE IF NOT EXISTS tuition_checks (id bigserial PRIMARY KEY, checked_at timestamptz NOT NULL DEFAULT now(),
    ok boolean NOT NULL, version text, changed integer NOT NULL DEFAULT 0, note text)"""


def update(status=print) -> int:
    """Exit code: 0 the table changed, 9 nothing new, 1 nothing could be fetched or parsed."""
    lock = db.only_one("tuition")
    if lock is None:
        return 3
    have_sql = "SELECT max(file_sha256) FROM tuition_averages"
    with db.connect() as conn:
        db.setup(conn, CHECKS)
        before = conn.execute(have_sql).fetchone()[0]
    ok = refresh(status)
    with db.connect() as conn:
        after = conn.execute(have_sql).fetchone()[0]
        conn.execute("INSERT INTO tuition_checks (ok, version, changed) VALUES (%s, %s, %s)", (ok, after, int(before != after)))
    lock.close()
    return 1 if not ok else (0 if before != after else 9)


if __name__ == "__main__":
    if sys.argv[1:] == ["update"]:
        sys.exit(update())
    if sys.argv[1:] == ["refresh"]:
        sys.exit(0 if refresh() else 1)
    print(__doc__)
