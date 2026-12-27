"""Federal cohort default rates by school (Department of Education, Federal Student Aid).

  python -m loader.cohort_default [path-or-url]

Reads FSA's "Official CDRs for the past three fiscal years" Excel file (one row per school,
keyed by its 6-digit OPE school code, with the three most recent official 3-year cohort
default rates: number in default, number entering repayment, rate) into
cohort_default_rates, one row per school per cohort fiscal year. These are the federal
government's official rates for federal student loans by school (Prog Length and School Type
are FSA's codes, stored as published); the rates for cohorts that entered repayment during the
2020-2023 federal payment pause are near zero because no payments were due; they are not about the
securitized loans on the student loan ABS pages, which issuers report only as pool totals.

  python -m loader.cohort_default update   WEEKLY: reads FSA's page for the newest official file and downloads it only when it is
                                           new or changed (exit 9: nothing new); only rows that differ are written

The .xlsx is read with the standard library (zipfile + streaming XML), one row at a time.
"""

from __future__ import annotations

import io
import re
import sys
import zipfile
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from xml.etree.ElementTree import iterparse

from pathlib import Path

from loader import db, fetch

RAW = Path("/bulk/cohort_default")   # the FSA workbook, kept as cohort_default_rates.xlsx (also in the raw archive)
URL = "https://fsapartners.ed.gov/sites/default/files/2026-09/EligibleSchoolFileFY2023OfficialFinal.xlsx"
NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


def _col(ref: str) -> int:
    n = 0
    for ch in re.match(r"[A-Z]+", ref).group(0):
        n = n * 26 + ord(ch) - 64
    return n - 1


def rows(data: bytes):
    """Yield each worksheet row as a list of strings (first sheet)."""
    z = zipfile.ZipFile(io.BytesIO(data))
    shared: list[str] = []
    if "xl/sharedStrings.xml" in z.namelist():
        with z.open("xl/sharedStrings.xml") as f:
            for _, el in iterparse(f):
                if el.tag == NS + "si":
                    shared.append("".join(t.text or "" for t in el.iter(NS + "t")))
                    el.clear()
    sheet = sorted(n for n in z.namelist() if n.startswith("xl/worksheets/sheet"))[0]
    with z.open(sheet) as f:
        for _, el in iterparse(f):
            if el.tag != NS + "row":
                continue
            out: dict[int, str] = {}
            for c in el.iter(NS + "c"):
                v = c.find(NS + "v")
                if c.get("t") == "inlineStr":
                    val = "".join(t.text or "" for t in c.iter(NS + "t"))
                elif v is None:
                    continue
                else:
                    val = shared[int(v.text)] if c.get("t") == "s" else v.text
                out[_col(c.get("r"))] = (val or "").strip()
            el.clear()
            if out:
                yield [out.get(i, "") for i in range(max(out) + 1)]


def _num(v: str):
    try:
        return float(v.replace(",", "").replace("%", ""))
    except (AttributeError, ValueError):
        return None


def load(source: str = URL, status=print, url: str | None = None) -> int:
    data = open(source, "rb").read() if not source.startswith("http") else _download(source, status)
    if data is None:
        status("cohort default rates: download deferred to the quiet hours; nothing new this run")
        return 0
    it = rows(data)
    header = None
    for r in it:                       # the header row names OPEID
        if any(re.fullmatch(r"OPE ?ID|School Code", x, re.I) for x in r):
            header = [x.strip().lower() for x in r]
            break
    if header is None:
        raise ValueError("no header row with OPEID / School Code")
    find = lambda *pats: next((i for i, h in enumerate(header) if any(re.search(p, h) for p in pats)), None)  # noqa: E731
    i_ope, i_name = find(r"^ope ?id$", r"^school code$"), find(r"^name$", r"school name", r"institution")
    i_city, i_state = find(r"^city$"), find(r"^state", r"^st$")
    i_len, i_type = find(r"prog.*length", r"program length"), find(r"school type", r"^type$")
    # Three cohort years: "Year 1".."Year 3" with fiscal year, number in default, number in repay, rate.
    years = [(find(rf"^year {k}$"), find(rf"^num {k}$"), find(rf"^denom {k}$"), find(rf"^default rate {k}$"))
             for k in (1, 2, 3)]
    now = datetime.now(timezone.utc)
    n = 0
    with db.connect() as conn, conn.cursor() as cur:
        for r in it:
            get = lambda i: r[i] if i is not None and i < len(r) else ""  # noqa: E731
            ope = re.sub(r"\D", "", get(i_ope))
            if not ope:
                continue
            ope = ope.zfill(6) if len(ope) <= 6 else ope.zfill(8)
            for y, d, b, rt in years:
                fy = _num(get(y))
                rate = _num(get(rt))
                if not fy or rate is None:
                    continue
                cur.execute("""
                    INSERT INTO cohort_default_rates (opeid, fiscal_year, school_name, city, state, program_length,
                                                      school_type, borrowers, defaulters, rate, source_url, retrieved_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (opeid, fiscal_year) DO UPDATE SET school_name = excluded.school_name,
                        city = excluded.city, state = excluded.state, program_length = excluded.program_length,
                        school_type = excluded.school_type, borrowers = excluded.borrowers,
                        defaulters = excluded.defaulters, rate = excluded.rate, source_url = excluded.source_url,
                        retrieved_at = excluded.retrieved_at
                    WHERE (cohort_default_rates.school_name, cohort_default_rates.city, cohort_default_rates.state,
                           cohort_default_rates.program_length, cohort_default_rates.school_type, cohort_default_rates.borrowers,
                           cohort_default_rates.defaulters, cohort_default_rates.rate) IS DISTINCT FROM
                          (excluded.school_name, excluded.city, excluded.state, excluded.program_length, excluded.school_type,
                           excluded.borrowers, excluded.defaulters, excluded.rate)""",
                    (ope, int(fy) if fy > 1900 else int(fy) + 2000, get(i_name) or None, get(i_city) or None,
                     get(i_state) or None, get(i_len) or None, get(i_type) or None,
                     int(_num(get(b))) if _num(get(b)) is not None else None,
                     int(_num(get(d))) if _num(get(d)) is not None else None, rate,
                     url or (source if source.startswith("http") else URL), now))
                n += max(cur.rowcount, 0)
        conn.commit()
    status(f"cohort default rates: {n} school-years written")
    return n


def _download(url: str, status=print) -> bytes | None:
    """The FSA workbook through loader.fetch (conditional, archived, paced). None when the download was deferred."""
    r = fetch.download(url, RAW / "cohort_default_rates.xlsx", source="cohort_default", status=status)
    return None if r.deferred or r.path is None else Path(r.path).read_bytes()


PAGE = "https://fsapartners.ed.gov/knowledge-center/topics/default-management/official-cohort-default-rates-schools"
FILE_RX = re.compile(r"(\d{4}-\d{2})/(EligibleSchoolFileFY(\d{4})Official\w*\.xlsx)")
CHECKS = """CREATE TABLE IF NOT EXISTS cohort_default_checks (id bigserial PRIMARY KEY, checked_at timestamptz NOT NULL DEFAULT now(),
    ok boolean NOT NULL, version text, changed integer NOT NULL DEFAULT 0, note text)"""


def newest_file(page: str) -> tuple[int, str] | None:
    """(fiscal year, url) of the newest official school file the page links."""
    found = [(int(fy), folder, name) for folder, name, fy in FILE_RX.findall(page)]
    if not found:
        return None
    fy, folder, name = max(found)
    return fy, f"https://fsapartners.ed.gov/sites/default/files/{folder}/{name}"


def update(status=print) -> int:
    """Exit code: 0 rows written, 9 nothing new, 1 failed."""
    lock = db.only_one("cohort_default")
    if lock is None:
        return 3
    with db.connect() as conn:
        db.setup(conn, CHECKS)
        last = conn.execute("SELECT version FROM cohort_default_checks WHERE ok ORDER BY id DESC LIMIT 1").fetchone()
        held = conn.execute("SELECT max(fiscal_year), max(retrieved_at), max(source_url) FROM cohort_default_rates").fetchone()
    r = fetch.get(PAGE)
    r.raise_for_status()
    found = newest_file(r.text)
    if not found:
        raise RuntimeError("cohort default rates: the FSA page links no official school file")
    fy, url = found
    if fy < (held[0] or 0):
        raise RuntimeError(f"cohort default rates: the page's newest file is FY{fy}, FY{held[0]} is loaded")
    modified = fetch.head(url).get("last-modified") or ""
    version = f"{url} {modified}".strip()
    n = 0
    same = last and last[0] == version
    if not same and not last and url == held[2] and modified and parsedate_to_datetime(modified) < held[1]:
        same = True                                  # loaded after the file's last change
    if not same:
        fetch_path = RAW / "new" / "cohort_default_rates.xlsx"
        fetch_path.parent.mkdir(parents=True, exist_ok=True)
        fetch_path.unlink(missing_ok=True)
        got = fetch.download(url, fetch_path, source="cohort_default", status=status, force=True)
        if got.deferred or got.path is None:
            status("cohort default rates: download deferred to the quiet hours")
            return 9
        n = load(str(got.path), status, url)
    with db.connect() as conn:
        conn.execute("INSERT INTO cohort_default_checks (ok, version, changed) VALUES (true, %s, %s)", (version, n))
    lock.close()
    status(f"cohort default rates: FY{fy} file checked, {n} rows written")
    return 0 if n else 9


if __name__ == "__main__":
    if sys.argv[1:] == ["update"]:
        sys.exit(update())
    load(*(sys.argv[1:2] or [URL]))
