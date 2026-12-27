"""State business registries published as free downloadable files (no login, no CAPTCHA), one file per state:

  IA  Iowa Secretary of State, "Active Iowa Business Entities" (data.iowa.gov dataset 554, CC BY 4.0): active
      entities only, with registered agent and home office; monthly. A zip holding one CSV.
  DC  DC Department of Licensing and Consumer Protection, corporate registrations (opendata.dc.gov item
      5238c4fd99c843a1bd7679a243747a8c): every status, with registered agent; daily.
  AK  Alaska Division of Corporations, CorporationsDownload.csv, downloaded by hand (loader/alaska.py): entities in
      good standing or non-compliant, with registered agent; name reservations are skipped.

None of these files lists officers. Files go to /bulk/registry/<state>/ with the server's publish date kept (file time = Last-Modified),
and every row records the file, its date and the load date (provenance). A full run of a state removes that state's
entities the new file no longer lists. Virginia has its own loader (loader/virginia_registry.py).

A state is read again only when its file changed, and only rows that differ are written (owner, 2026-12-27). The mark
(file date and hash) is in biz_runs.

Usage: .venv/bin/python -m loader.state_files [update|fetch|load] [ia dc ak ...] [--limit N]
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import io
import re
import time
import zipfile
from pathlib import Path

from loader import db
from loader import fetch as polite   # this module has its own fetch(src) command, so the helper is imported under another name
from loader import rawarchive
from loader.uspto import STATES
from loader.virginia_registry import clean

ROOT = Path("/bulk/registry")
csv.field_size_limit(1 << 30)


def _date(v) -> dt.date | None:
    s = clean(v)
    if not s:
        return None
    s = s[:10].replace("/", "-") if s[:4].isdigit() else s.split()[0]
    try:
        if "-" in s:
            return dt.date.fromisoformat(s)
        m, d, y = s.split("/")
        return dt.date(int(y), int(m), int(d))
    except ValueError:
        return None


def _st(v) -> str | None:
    s = clean(v)
    return None if not s else s.upper() if len(s) == 2 else STATES.get(s.upper(), s[:30])


def _addr(*parts) -> str | None:
    return " ".join(x for x in (clean(p) for p in parts) if x) or None


def ia(r):
    t = clean(r.get("corporation_type")) or ""
    return {"entity_id": clean(r.get("corp_number")), "name": clean(r.get("legal_name")),
            "entity_type": t.split(" - ", 1)[-1].title() or None, "status": "Active", "formed": _date(r.get("effective_date")),
            "street": _addr(r.get("ho_address_1"), r.get("ho_address_2")), "city": clean(r.get("ho_city")),
            "addr_state": _st(r.get("ho_state")), "zip": clean(r.get("ho_zip")), "agent_name": clean(r.get("registered_agent")),
            "agent_address": _addr(r.get("ra_address_1"), r.get("ra_city"), r.get("ra_state"), r.get("ra_zip")),
            "jurisdiction": "IA" if "DOMESTIC" in t.upper() else None,
            "extra": {"corporation_type_code": t.split(" - ", 1)[0] if " - " in t else None}}


def dc(r):
    return {"entity_id": clean(r.get("FILE_NUMBER")), "name": clean(r.get("BUSINESS_NAME")),
            "entity_type": clean(r.get("MODELTYPE")), "status": clean(r.get("ENTITY_STATUS")),
            "formed": _date(r.get("EFFECTIVE_DATE")),
            "street": _addr(r.get("BUSNIESS_ADDRESS_LINE1"), r.get("BUSNIESS_ADDRESS_LINE2")),
            "city": clean(r.get("BUSINESS_CITY")), "addr_state": _st(r.get("BUSINESS_STATE")), "zip": clean(r.get("ZIPCODE")),
            "agent_name": clean(r.get("RA_NAME")),
            "agent_address": _addr(r.get("RA_ADDRESS1"), r.get("RA_CITY"), r.get("RA_STATE"), r.get("RA_ZIPCODE")),
            "jurisdiction": "DC" if clean(r.get("LOCALE")) == "Domestic" else None,
            "extra": {"locale": clean(r.get("LOCALE")), "foreign_formed": (_date(r.get("FOREIGN_DATEOF_ORGANIZATION")) or "") and
                      _date(r.get("FOREIGN_DATEOF_ORGANIZATION")).isoformat(),
                      "last_report_filed": (_date(r.get("DATE_LAST_REPORT_FILED")) or "") and
                      _date(r.get("DATE_LAST_REPORT_FILED")).isoformat()}}


def ak(r):
    if clean(r.get("CORPTYPE")) == "Name Reservation":
        return None
    phys = clean(r.get("ENTITYPHYSADDRESS1"))
    p = "ENTITYPHYS" if phys else "ENTITYMAILING"
    home = clean(r.get("HOMESTATE"))
    return {"entity_id": clean(r.get("ENTITYNUMBER")), "name": clean(r.get("LEGALNAME")),
            "entity_type": clean(r.get("CORPTYPE")), "status": clean(r.get("STATUS")), "formed": _date(r.get("AKFORMEDDATE")),
            "street": _addr(r.get(p + "ADDRESS1"), r.get(p + "ADDRESS2")), "city": clean(r.get(p + "CITY")),
            "addr_state": _st(r.get(p + "STATEPROVINCE")), "zip": clean(r.get(p + "ZIP")),
            "agent_name": clean(r.get("REGISTEREDAGENT")),
            "agent_address": _addr(r.get("REGISTEREDPHYSADDRESS1") or r.get("REGISTEREDMAILADDRESS1"),
                                   r.get("REGISTEREDPHYSCITY") or r.get("REGISTEREDMAILCITY"),
                                   r.get("REGISTEREDPHYSSTATEPROVINCE") or r.get("REGISTEREDMAILSTATEPROVINCE")),
            "jurisdiction": _st(home) if home else None,
            "extra": {"assumed_name": clean(r.get("ASSUMEDNAME")), "next_report_due": clean(r.get("NEXTBRDUEDATE"))}}


# state: (file, URL, label, mapper, zipped)
SOURCES = {
    "ia": ("ia.zip", "https://idh-be.iowa.gov/api/v1/datasets/554/rows.csv",
           "Iowa Secretary of State, Active Iowa Business Entities (data.iowa.gov 554, CC BY 4.0)", ia, True),
    "dc": ("dc.csv", "https://opendata.dc.gov/api/download/v1/items/5238c4fd99c843a1bd7679a243747a8c/csv?layers=0",
           "DC Department of Licensing and Consumer Protection, corporate registrations (opendata.dc.gov)", dc, False),
    "ak": ("ak.csv", "https://www.commerce.alaska.gov/cbp/DBDownloads/CorporationsDownload.CSV",
           "Alaska Division of Corporations, CorporationsDownload.CSV", ak, False),
}


def fresh(url: str, p: Path, source: str, **kw):
    """polite.download, but never leave an old local copy in place: the fetch history is shared by both servers, so
    "unchanged" can be said of a file only the other one holds."""
    r = polite.download(url, p, source=source, **kw)
    if r.sha256 and p.exists() and rawarchive.sha256_file(p) != r.sha256:
        p.replace(p.with_name(p.name + ".old"))
        r = polite.download(url, p, source=source, force=True, **kw)
    return r


# Alaska put a bot check (DataDome) in front of its file: HTTP 401 for any program since December 2026. Not to be worked around, so the file is
# downloaded in a browser and placed on the server; the site is asked again on Sundays in case the check is gone. Not a failed load:
# loader/datasets.py names Alaska in the 8:11 report when its file is over five weeks old.
BY_HAND = {"ak"}


def path(src: str) -> Path:
    return ROOT / src / SOURCES[src][0]


class DownloadFailed(RuntimeError):
    """A state file could not be downloaded; the message carries curl's exit code and the HTTP status."""


def fetch(src: str, status=print) -> None:
    """Download through loader.fetch (conditional, paced, archived, moved into place only on success, so a block page never replaces a
    good file). On failure raises DownloadFailed (a 403 = the state's bot protection)."""
    p = path(src)
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        r = fresh(SOURCES[src][1], p, "state_files", status=status)
    except Exception as e:  # noqa: BLE001 - FetchError / HTTP status / network
        raise DownloadFailed(f"{src} download failed: {e} ({SOURCES[src][1]})")
    if r.deferred or r.path is None:
        status(f"{src}: download deferred to the quiet hours; nothing new this run")
        return
    if r.status == "unchanged":
        status(f"{src}: unchanged at the source (file published {dt.date.fromtimestamp(p.stat().st_mtime)})")
        return
    status(f"{src}: {p.stat().st_size:,} bytes, published {dt.date.fromtimestamp(p.stat().st_mtime)}")


def rows(src: str):
    p = path(src)
    if SOURCES[src][4]:
        z = zipfile.ZipFile(p)
        f = io.TextIOWrapper(z.open(z.namelist()[0]), encoding="utf-8-sig", errors="replace", newline="")
    else:
        f = p.open(encoding="utf-8-sig", errors="replace", newline="")
    with f:
        yield from csv.DictReader(f)


def content_mark(src: str) -> str:
    """Changes only when the data does: a zip is rebuilt on every download (Iowa), so there it is the data file inside."""
    if not SOURCES[src][4]:
        return rawarchive.sha256_file(path(src))[:16]
    with zipfile.ZipFile(path(src)) as z:
        i = z.infolist()[0]
        return f"{i.CRC:08x}-{i.file_size}"


def load(src: str, limit: int | None = None, status=print) -> dict:
    """The file on disk against the state's rows: write the differences; a whole read drops entities no longer listed."""
    from loader.business_registry import BATCH, FILE_COLS, Diff
    from loader.recalls import core
    file, _, label, mapper, _ = SOURCES[src]
    p = path(src)
    prov = f"{label}, file {file} (published {dt.date.fromtimestamp(p.stat().st_mtime)}), loaded {dt.date.today()}"
    t0 = time.time()
    n, skipped, ents = 0, 0, {}
    with db.connect() as conn:
        d = Diff(conn, src.upper(), src, cols=FILE_COLS)
        for r in rows(src):
            e = mapper(r)
            if not e or not e.get("entity_id") or not e.get("name"):
                skipped += 1
                continue
            row = {c: (e[c] if isinstance(e.get(c), dt.date) else str(e[c])[:500]) for c in FILE_COLS[2:12] if e.get(c) is not None}
            row.update(name=e["name"][:500], name_core=core(e["name"])[:500], source=src, provenance=prov,
                       extra={k: v for k, v in (e.get("extra") or {}).items() if v})
            ents[e["entity_id"]] = row
            n += 1
            if len(ents) >= BATCH:
                d.batch(ents)
                ents = {}
            if limit and n >= limit:
                break
        d.batch(ents)
        if not limit:
            d.gone()
    stats = {"entities": n, "skipped": skipped, **d.n}
    status(f"{src}: {stats} in {time.time() - t0:.0f}s")
    return stats


def update(src: str, status=print) -> int:
    """Fetch; load only a file newer than the one loaded. Returns rows written."""
    from loader.business_registry import ensure_runs, note_run, run_row
    try:
        if src not in BY_HAND or dt.date.today().weekday() == 6:
            fetch(src, status)
    except DownloadFailed as e:
        # A file the owner dropped in /bulk/registry/<state>/ still loads (if newer); otherwise this state is skipped.
        if src in BY_HAND:
            status(f"{src}: the state's site still turns away automatic downloads; only a file placed in {path(src).parent} is loaded")
        else:
            status(f"business registry {src}: {e}; skipped unless a newer file is on disk")
    p = path(src)
    if not p.exists():
        return 0
    day, sha = dt.date.fromtimestamp(p.stat().st_mtime).isoformat(), content_mark(src)
    with db.connect() as conn:
        ensure_runs(conn)
        mark = run_row(conn, src).get("mark")
        if not mark:                                  # loaded before marks were kept: the published date is in the rows
            r = conn.execute("SELECT provenance FROM biz_entities WHERE state = %s AND source = %s ORDER BY loaded DESC LIMIT 1",
                             (src.upper(), src)).fetchone()
            m = re.search(r"published (\d{4}-\d\d-\d\d)", (r and r[0]) or "")
            mark = m and f"{m[1]}|"
        conn.commit()
    had, had_sha = mark.split("|") if mark else ("", "")
    if day < had:
        status(f"{src}: the file here ({day}) is older than the one loaded ({had}); not applied")
        return 0
    if sha == had_sha or (not had_sha and day == had):
        with db.connect() as conn:
            note_run(conn, src, mark=f"{had}|{sha}")
        status(f"{src}: nothing new (file of {had})")
        return 0
    stats = load(src, status=status)
    wrote = stats["added"] + stats["changed"] + stats["removed"]
    with db.connect() as conn:
        note_run(conn, src, mark=f"{day}|{sha}", rows=stats["entities"], wrote=wrote, full=True)
    return wrote


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["update", "fetch", "load"])
    ap.add_argument("states", nargs="*", default=list(SOURCES))
    ap.add_argument("--limit", type=int)
    a = ap.parse_args()
    for s in a.states:
        fetch(s) if a.cmd == "fetch" else update(s) if a.cmd == "update" else load(s, a.limit)
