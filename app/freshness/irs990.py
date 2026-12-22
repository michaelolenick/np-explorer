"""Form 990 / 990-EZ / 990-PF: a row passes only when no newer or amended return exists for any EIN behind it.

Two places are asked. The IRS's own per-year e-file index files (index_YYYY.csv on apps.irs.gov, every released
return) and our filings table. A row is held when either shows a tax period later than the latest one the row used,
or an amended / later-submitted return for a period it used. If an index file can't be read, every row is held
(this module raises; the gate holds). Not covered: returns the IRS has not released yet, and paper returns.

cols: {"ein": column} for one organization per row, or {"eins": column} for a list.
      {"object_ids": column} names the returns the row's numbers come from (filings.object_id, one or a list; every
      EIN of the row needs at least one). Without it, the return is the one filed on row["filed"].

The index files are kept in FURP_FRESH_DIR and turned into a small SQLite lookup once a day.
"""

from __future__ import annotations

import csv
import datetime as dt
import fcntl
import json
import logging
import os
import sqlite3
from contextlib import closing
from pathlib import Path

from app import db
from app.freshness import as_date
from loader import fetch, irs

log = logging.getLogger("np.freshness.irs990")

YEARS_BACK = 3      # index years read besides the current one (rows are built from returns filed in this span)


def _today() -> dt.date:
    return dt.datetime.now(dt.timezone.utc).date()


def _dir() -> Path:
    d = Path(os.environ.get("FURP_FRESH_DIR", str(Path.home() / ".cache" / "furp-freshness"))) / "irs990"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _index_csv(year: int, folder: Path, today: dt.date) -> Path | None:
    """The IRS's current index_{year}.csv. Downloaded only when the server's copy differs from ours. None: the current
    year's file is not published yet (January only). Anything else that goes wrong raises."""
    url = f"{irs.IRS_BASE}/{year}/index_{year}.csv"
    r = fetch._do("HEAD", url, timeout=60, allow_redirects=True)       # polite; we need the status code
    if r.status_code == 404 or "irs.gov/404" in r.url:
        if year == today.year and today.month == 1:
            return None
        raise IOError(f"IRS index {year}: not found")
    if r.status_code != 200:
        raise IOError(f"IRS index {year}: HTTP {r.status_code}")
    stamp = {k: r.headers.get(k) for k in ("etag", "last-modified", "content-length")}
    dest = folder / f"index_{year}.csv"
    side = folder / f"index_{year}.json"
    if dest.exists() and side.exists() and any(stamp.values()) and json.loads(side.read_text()) == stamp:
        return dest
    got = fetch.download(url, dest, source=irs.SOURCE, force=True, status=log.info)
    if got.deferred or not dest.exists():
        raise IOError(f"IRS index {year}: not downloaded")
    side.write_text(json.dumps(stamp))
    return dest


def _build(target: Path, folder: Path, today: dt.date) -> None:
    tmp = target.with_suffix(".part")
    tmp.unlink(missing_ok=True)
    with closing(sqlite3.connect(tmp)) as con:
        con.execute("CREATE TABLE r (ein TEXT, period INTEGER, oid INTEGER)")
        for year in range(today.year - YEARS_BACK, today.year + 1):
            path = _index_csv(year, folder, today)
            if path is None:
                continue
            with open(path, newline="", encoding="utf-8-sig", errors="replace") as f:
                rd = csv.reader(f)
                head = [h.strip().upper() for h in next(rd)]
                i_ein, i_per, i_type, i_oid = (head.index(k) for k in ("EIN", "TAX_PERIOD", "RETURN_TYPE", "OBJECT_ID"))
                n = 0

                def rows():
                    nonlocal n
                    for x in rd:
                        if not irs.is_wanted_type(x[i_type]):
                            continue
                        n += 1
                        yield x[i_ein].strip().zfill(9), int(x[i_per]), int(x[i_oid])

                con.executemany("INSERT INTO r VALUES (?,?,?)", rows())
            if not n:
                raise IOError(f"IRS index {year}: no returns in the file")
        con.execute("CREATE INDEX r_ein ON r (ein)")
        con.commit()
    os.replace(tmp, target)


def lookup_db() -> Path:
    """Today's lookup file, building it if this is the first check of the day."""
    folder, today = _dir(), _today()
    target = folder / f"lookup-{today.isoformat()}.sqlite"
    if target.exists():
        return target
    with open(folder / ".lock", "a+") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        if not target.exists():
            _build(target, folder, today)
            for old in folder.glob("lookup-*.sqlite"):
                if old != target:
                    old.unlink(missing_ok=True)
    return target


def _listed(eins: list[str]) -> dict[str, list[tuple[int, int]]]:
    """ein -> [(tax period YYYYMM, object id)] from the IRS index files."""
    out: dict[str, list] = {}
    with closing(sqlite3.connect(lookup_db())) as con:
        for i in range(0, len(eins), 900):
            part = eins[i:i + 900]
            for ein, per, oid in con.execute(f"SELECT ein, period, oid FROM r WHERE ein IN ({','.join('?' * len(part))})", part):
                out.setdefault(ein, []).append((per, oid))
    return out


def _filings(eins: list[str]) -> dict[str, list[dict]]:
    """ein -> the returns we have loaded."""
    out: dict[str, list] = {}
    with db.conn(timeout="120s") as conn:
        for i in range(0, len(eins), 2000):
            for f in conn.execute("""SELECT ein, object_id, tax_period_end, filed_date, superseded FROM filings
                                     WHERE ein = ANY(%s)""", (eins[i:i + 2000],)).fetchall():
                out.setdefault(f["ein"], []).append(f)
    return out


def _list(v) -> list:
    if v is None or v == "":
        return []
    return list(v) if isinstance(v, (list, tuple)) else [v]


def _ym(d) -> int | None:
    d = as_date(d)
    return d.year * 100 + d.month if d else None


def _one(ein: str, used_ids: set[int] | None, filed, loaded: list[dict], listed: list[tuple[int, int]]) -> str | None:
    if used_ids is None:
        used = [f for f in loaded if filed and as_date(f["filed_date"]) == filed and not f["superseded"]]
    else:
        used = [f for f in loaded if f["object_id"] in used_ids]
    if not used:
        return f"EIN {ein}: could not identify the return this figure comes from"
    if any(f["superseded"] for f in used):
        return f"EIN {ein}: the return used has been superseded"
    ids = {f["object_id"] for f in used}
    newest_used: dict[int, int] = {}                    # tax period -> latest object id used for it
    for f in used:
        p = _ym(f["tax_period_end"])
        if p is None:
            return f"EIN {ein}: the return used has no tax period"
        newest_used[p] = max(newest_used.get(p, 0), f["object_id"])
    last = max(newest_used)

    def later(period: int | None, oid: int) -> str | None:
        if oid in ids or period is None:
            return None
        if period > last:
            return "a newer return"
        if period in newest_used and oid > newest_used[period]:
            return "an amended or later return"
        return None

    for f in loaded:
        what = later(_ym(f["tax_period_end"]), f["object_id"])
        if what:
            return f"EIN {ein}: we hold {what} (tax period {f['tax_period_end']}, filed {f['filed_date']})"
    for period, oid in sorted(listed, reverse=True):
        what = later(period, oid)
        if what:
            return f"EIN {ein}: the IRS lists {what} (tax period {period}, object {oid}) that this figure does not use"
    return None


def check(rows: list[dict], cols: dict) -> list[str | None]:
    def eins_of(r) -> list[str]:
        vals = _list(r.get(cols["eins"])) if "eins" in cols else [r.get(cols["ein"])]
        return [] if not all(vals) else [str(v).replace("-", "").zfill(9) for v in vals]

    per_row = [eins_of(r) for r in rows]
    everyone = sorted({e for es in per_row for e in es})
    if not everyone:
        return ["no EIN to check with the IRS"] * len(rows)
    listed = _listed(everyone)          # raises when the index can't be read: the gate holds every row
    loaded = _filings(everyone)
    out = []
    for r, eins in zip(rows, per_row):
        used_ids = None
        if "object_ids" in cols:
            used_ids = {int(x) for x in _list(r.get(cols["object_ids"])) if x is not None}
        if not eins:
            out.append("no EIN to check with the IRS")
            continue
        if used_ids is not None:
            known = {f["object_id"] for e in eins for f in loaded.get(e, [])}
            if not used_ids or used_ids - known:
                out.append("the returns this figure comes from are not all in our filings")
                continue
        reason = None
        for e in eins:
            reason = _one(e, used_ids, as_date(r.get("filed")), loaded.get(e, []), listed.get(e, []))
            if reason:
                break
        out.append(reason)
    return out
