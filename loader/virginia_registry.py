"""Virginia business registry: the State Corporation Commission's files on data.virginia.gov (free, no login): LLCs
(llc.csv), corporations, stock and nonstock (corp.xlsx; nonstock includes nonprofits), and officers (officer.csv).
Every status is listed, inactive too; filings the SCC rejected (StatusReason "Rejected": never formed) are skipped.

- Getting the files: `fetch` downloads them to /bulk/registry/va/ and stamps each with the date the state published it.
  As of 2026-10-26 the newest files are from November-December 2024, though the portal says "monthly".
- llc.csv has exactly 1,048,576 lines, Excel's row limit: the state's export looks cut off there, so some Virginia
  LLCs are missing until the SCC publishes a complete file.
- Every row records where it came from (provenance: file, publish date, load date). A full run removes Virginia
  entities the new files no longer list. Only rows that differ are written, and only when a file is newer (owner,
  2026-12-27; mark in biz_runs).

Usage: .venv/bin/python -m loader.virginia_registry [update|fetch|load] [--limit N]
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import re
import time
from pathlib import Path

from loader import db
from loader import fetch as polite   # this module has its own fetch(status), so the helper is imported under another name
from loader.uspto import STATES

DIR = Path("/bulk/registry/va")
STATE = "VA"
SOURCE = "va"
BASE = "https://data.virginia.gov/dataset/"
FILES = {"llc.csv": "cdb25eb3-b177-42c6-97e9-be2b170fd778/resource/6d55efe1-1784-414a-a38e-ce1f6b4be5fe/download/llc.csv",
         "corp.xlsx": "3c73d9b4-a544-4cd5-a25f-f522d32815f1/resource/9d79f14f-86cd-4ce2-b2da-2df005958e0d/download/corp.xlsx",
         "officer.csv": "178aa97e-3398-4bc2-98c1-0a2ca7f6398f/resource/c72f2bcd-13f7-4b10-b9ba-d2c88802661e/download/officer.csv"}
EXCEL_ROWS = 1048576


def fetch(status=print) -> None:
    """Download the three files through loader.fetch (conditional, archived, paced); the file time is the server's Last-Modified."""
    DIR.mkdir(parents=True, exist_ok=True)
    for name, path in FILES.items():
        from loader.state_files import fresh
        r = fresh(BASE + path, DIR / name, "virginia_registry", heavy=name == "llc.csv", status=status)
        if r.deferred or r.path is None:
            status(f"virginia: {name} download deferred to the quiet hours; nothing new this run")
            continue
        status(f"virginia: {name} {(DIR / name).stat().st_size:,} bytes, published {published(DIR / name)}")


def published(p: Path) -> str:
    return dt.date.fromtimestamp(p.stat().st_mtime).isoformat()


def clean(v) -> str | None:
    if v is None:
        return None
    if isinstance(v, (dt.datetime, dt.date)):
        return v.date().isoformat() if isinstance(v, dt.datetime) else v.isoformat()
    s = " ".join(str(v).split())                         # the SCC pads fields: "TRACI G   CORCORAN"
    return s or None


def day(v) -> dt.date | None:
    if isinstance(v, dt.datetime):
        return v.date()
    s = clean(v)
    if not s:
        return None
    try:
        m, d, y = s.split("/")
        return dt.date(int(y), int(m), int(d))
    except ValueError:
        try:
            return dt.date.fromisoformat(s[:10])
        except ValueError:
            return None


def abbr(v) -> str | None:
    s = clean(v)
    if not s:
        return None
    return s.upper() if len(s) == 2 else STATES.get(s.upper(), s[:30])


def rows_csv(p: Path):
    with p.open(newline="", encoding="utf-8-sig", errors="replace") as f:
        yield from csv.DictReader(f)


def rows_xlsx(p: Path):
    import openpyxl
    ws = openpyxl.load_workbook(p, read_only=True).worksheets[0]
    it = ws.iter_rows(values_only=True)
    head = [str(h).strip() for h in next(it)]
    for r in it:
        yield dict(zip(head, r))


def entity(r: dict, kind: str, prov: str) -> tuple | None:
    from loader.recalls import core
    eid, name = clean(r.get("EntityID")), clean(r.get("Name"))
    if not eid or not name or (clean(r.get("StatusReason")) or "").lower() == "rejected":
        return None
    if kind == "corp":
        etype = {"S": "Stock corporation", "N": "Nonstock corporation"}.get(clean(r.get("StockInd")) or "", "Corporation")
    else:
        etype = "Limited liability company" + (" (series)" if clean(r.get("Is Series LLC")) else "")
    st, reason = clean(r.get("Status")), clean(r.get("StatusReason"))
    status = (st or "").title() + (f" ({reason})" if reason and reason.lower() != (st or "").lower() else "")
    extra = {k: v for k, v in (("status_date", day(r.get("Status Date"))), ("industry_code", clean(r.get("IndustryCode"))),
                                ("agent_status", clean(r.get("RA-Status"))), ("total_shares", clean(r.get("TotalShares"))))
             if v not in (None, "0")}
    extra = {k: (v.isoformat() if isinstance(v, dt.date) else v) for k, v in extra.items()}
    return (STATE, eid, name[:500], core(name)[:500], etype, status or None, day(r.get("IncorpDate")),
            " ".join(x for x in (clean(r.get("Street1")), clean(r.get("Street2"))) if x) or None, clean(r.get("City")),
            abbr(r.get("State")), clean(r.get("Zip")), clean(r.get("RA-Name")),
            " ".join(x for x in (clean(r.get("RA-Street1")), clean(r.get("RA-City")), abbr(r.get("RA-State")),
                                 clean(r.get("RA-Zip"))) if x) or None,
            abbr(r.get("IncorpState")), SOURCE, None, prov, json.dumps(extra))


COLS = ["state", "entity_id", "name", "name_core", "entity_type", "status", "formed", "street", "city", "addr_state",
        "zip", "agent_name", "agent_address", "jurisdiction", "source", "ein", "provenance", "extra"]


def officers(p: Path, limit: int | None = None) -> dict:
    """EntityID -> [(name, name_norm, role, False, None, provenance)]."""
    from app.names import normalize_name
    prov = f"VA State Corporation Commission, data.virginia.gov officer.csv (published {published(p)}), loaded {dt.date.today()}"
    out: dict = {}
    for i, r in enumerate(rows_csv(p)):
        eid = clean(r.get("EntityID"))
        nm = " ".join(x for x in (clean(r.get("OfficerFirstName")), clean(r.get("OfficerMiddleName")),
                                  clean(r.get("OfficerLastName"))) if x)
        if eid and nm:
            out.setdefault(eid, []).append((nm[:300], (normalize_name(nm[:300]) or "")[:200] or None,
                                            (clean(r.get("OfficerTitle")) or "Officer")[:100], False, None, prov))
        if limit and i >= limit * 3:
            break
    return out


def run(limit: int | None = None, status=print) -> dict:
    """The files on disk against Virginia's rows: write the differences; a whole read drops entities no longer listed."""
    from loader.business_registry import BATCH, FILE_COLS, Diff
    t0 = time.time()
    stats = {"llc": 0, "corp": 0, "rejected_or_blank": 0}
    today = dt.date.today()
    people = officers(DIR / "officer.csv", limit)
    with db.connect() as conn:
        d = Diff(conn, STATE, SOURCE, cols=FILE_COLS, people=True)
        for name, kind, reader in (("llc.csv", "llc", rows_csv), ("corp.xlsx", "corp", rows_xlsx)):
            p = DIR / name
            prov = f"VA State Corporation Commission, data.virginia.gov {name} (published {published(p)}), loaded {today}"
            ents, n = {}, 0
            for r in reader(p):
                e = entity(r, kind, prov)
                if not e:
                    stats["rejected_or_blank"] += 1
                    continue
                row = dict(zip(COLS, e))
                row["extra"] = json.loads(row["extra"])
                ents[e[1]] = row
                n += 1
                if len(ents) >= BATCH:
                    d.batch(ents, {i: people[i] for i in ents if i in people})
                    ents = {}
                if n % 250000 == 0:
                    status(f"virginia {name}: {n:,} {d.n}")
                if limit and n >= limit:
                    break
            d.batch(ents, {i: people[i] for i in ents if i in people})
            stats[kind] = n
            status(f"virginia {name}: {n:,} entities ({time.time() - t0:.0f}s)")
        if not limit:
            stats["llc_file_lines"] = sum(1 for _ in (DIR / "llc.csv").open("rb"))
            stats["llc_file_cut_at_excel_limit"] = stats["llc_file_lines"] == EXCEL_ROWS
            d.gone()
    stats.update(d.n)
    status(f"virginia: {stats} in {time.time() - t0:.0f}s")
    return stats


def update(status=print) -> int:
    """Fetch; load only when the files are newer than the ones loaded. Returns rows written."""
    from loader.business_registry import ensure_runs, note_run, run_row
    fetch(status)
    if not all((DIR / n).exists() for n in FILES):
        raise RuntimeError("virginia: a file is missing")
    here = {n: published(DIR / n) for n in FILES}
    now = "|".join(f"{n}:{d}" for n, d in here.items())
    with db.connect() as conn:
        ensure_runs(conn)
        mark = run_row(conn, SOURCE).get("mark")
        if not mark:                                  # loaded before marks were kept: the published dates are in the rows
            have = {}
            for table in ("biz_entities", "biz_people"):
                for (prov,) in conn.execute(f"SELECT DISTINCT provenance FROM {table} WHERE state = %s AND source = %s",
                                            (STATE, SOURCE)).fetchall():
                    m = re.search(r"data\.virginia\.gov (\S+) \(published (\d{4}-\d\d-\d\d)\)", prov or "")
                    if m:
                        have[m[1]] = max(m[2], have.get(m[1], ""))
            mark = "|".join(f"{n}:{have[n]}" for n in FILES if n in have) or None
        conn.commit()
    had = dict(x.split(":") for x in mark.split("|")) if mark else {}
    older = [n for n in FILES if here[n] < had.get(n, "")]
    if older:
        status(f"virginia: {', '.join(older)} here is older than the one loaded; not applied")
        return 0
    if here == had:
        with db.connect() as conn:
            note_run(conn, SOURCE, mark=now)
        status(f"virginia: nothing new ({now})")
        return 0
    stats = run(status=status)
    wrote = stats["added"] + stats["changed"] + stats["removed"] + stats["people"]
    with db.connect() as conn:
        note_run(conn, SOURCE, mark=now, rows=stats["llc"] + stats["corp"], wrote=wrote, full=True)
    return wrote


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", nargs="?", choices=["update", "fetch", "load"], default="update")
    ap.add_argument("--limit", type=int, help="entities per file (a test run)")
    a = ap.parse_args()
    fetch() if a.cmd == "fetch" else update() if a.cmd == "update" else run(a.limit)
