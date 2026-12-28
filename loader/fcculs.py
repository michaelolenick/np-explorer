"""FCC Universal Licensing System (ULS): radio licenses held by organizations, from the FCC's weekly complete license databases at
https://data.fcc.gov/download/pub/uls/complete/ (l_*.zip; U.S. government work, public domain; owner data queue #10, 2026-12-17)
and its daily transaction files at https://data.fcc.gov/download/pub/uls/daily/ (l_<code>_<weekday>.zip, one week is kept).

Loaded: broadcast auxiliary (LMbcast), commercial and private land mobile (LMcomm, LMpriv), cellular, fixed microwave, paging, market-based/auction
licenses, MDS/ITFS and marine coast. NOT loaded: amateur radio, GMRS, ship and aircraft licenses, which are held by private individuals, and any
licensee whose record is an individual (applicant type I, or a first or last name filled in). Telephone numbers, e-mail addresses and street addresses
are never stored; city, state and ZIP are.

Raw zips in /bulk/fcc_uls. Schema fcc: licenses (one row per license), licensees (rolled up per FCC Registration Number or normalized name), loads.

Updates are incremental (owner, 2026-12-27): each night the daily files newer than the last one applied are read and only rows that
differ are written; licensees are recomputed for the keys touched. The mark is in fcc.loads (name 'daily:<group>'), never on disk.
Only when the daily files no longer reach back that far is a group's complete file fetched, and again only the differences are written.

Usage: python -m loader.fcculs            nightly update; exit 9 when nothing changed
       python -m loader.fcculs full       compare every complete file with the table and write the differences
       python -m loader.fcculs summarize  recompute all licensees in place
"""
from __future__ import annotations

import datetime as dt
import re
import sys
import zipfile
from email.utils import format_datetime, parsedate_to_datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from loader import db, fetch

RAW = Path("/bulk/fcc_uls")
BASE = "https://data.fcc.gov/download/pub/uls/complete/"
DAILY = "https://data.fcc.gov/download/pub/uls/daily/"
CODES = {"LMbcast": "lb", "LMcomm": "lc", "LMpriv": "lp", "cell": "cl", "micro": "mw", "paging": "pg", "market": "mk", "mdsitfs": "mi", "coast": "cg"}
ET = ZoneInfo("America/New_York")           # the FCC's directory listings are in Eastern time
MAX_GAP = dt.timedelta(hours=36)            # daily files come every 21 to 29 hours; a longer hole means one was missed
GROUPS = {"LMbcast": "Broadcast auxiliary", "LMcomm": "Commercial land mobile", "LMpriv": "Private land mobile", "cell": "Cellular", "micro": "Fixed microwave",
          "paging": "Paging", "market": "Market-based and auction", "mdsitfs": "MDS and ITFS", "coast": "Marine coast"}
STATUS = {"A": "Active", "C": "Canceled", "E": "Expired", "L": "Pending legal status", "P": "Pending renewal", "T": "Terminated", "X": "Termination pending"}
LICENSE_PAGE = "https://wireless2.fcc.gov/UlsApp/UlsSearch/license.jsp?licKey="

DDL = """
CREATE SCHEMA IF NOT EXISTS fcc;
CREATE TABLE IF NOT EXISTS fcc.licenses (
    usi bigint PRIMARY KEY, call_sign text, grp text, service text, status text, grant_date date, expired date, canceled date, licensee text, name_norm text,
    frn text, ekey text, city text, state text, zip text);
CREATE INDEX IF NOT EXISTS fcc_lic_call ON fcc.licenses (call_sign);
CREATE INDEX IF NOT EXISTS fcc_lic_ekey ON fcc.licenses (ekey);
CREATE INDEX IF NOT EXISTS fcc_lic_name ON fcc.licenses (name_norm);
CREATE TABLE IF NOT EXISTS fcc.licensees (
    ekey text PRIMARY KEY, name text, name_norm text, frn text, state text, city text, licenses integer, active integer, bcast integer, comm integer, priv integer,
    cell integer, micro integer, paging integer, market integer, other integer, first_grant date, last_grant date, grants_2y integer);
CREATE INDEX IF NOT EXISTS fcc_le_name ON fcc.licensees (name_norm);
CREATE INDEX IF NOT EXISTS fcc_le_frn ON fcc.licensees (frn);
CREATE TABLE IF NOT EXISTS fcc.loads (name text PRIMARY KEY, rows integer, source_date text, loaded timestamptz);
"""


def _d(v):
    m = re.fullmatch(r"(\d\d)/(\d\d)/(\d{4})", (v or "").strip())
    if not m:
        return None
    try:
        return dt.date(int(m[3]), int(m[1]), int(m[2]))
    except ValueError:
        return None


def _s(v, n=200):
    v = (v or "").strip()
    return v[:n] or None


def org_norm(name):
    from loader.recalls import core
    c = core(name or "")
    return c[:200] if c and len(c) >= 3 else None


def records(hd_lines, en_lines):
    """(usi, row or None) for every license that has both a header (HD) and a licensee record (EN type L) in these lines.
    None: the license is not one we hold (an individual, no name or no key)."""
    hd = {}
    for line in hd_lines:
        p = line.rstrip("\r\n").split("|")
        if len(p) < 10 or p[0] != "HD":
            continue
        try:
            usi = int(p[1])
        except ValueError:
            continue
        hd[usi] = (p[4].strip(), p[5].strip(), p[6].strip(), _d(p[7]), _d(p[8]), _d(p[9]))
    seen, out = set(), set()
    for line in en_lines:
        p = line.rstrip("\r\n").split("|")
        if len(p) < 24 or p[0] != "EN" or p[5].strip() != "L":
            continue
        try:
            usi = int(p[1])
        except ValueError:
            continue
        h = hd.get(usi)
        if not h or usi in out:
            continue
        seen.add(usi)
        name = _s(p[7])
        if not name or p[23].strip() == "I" or p[8].strip() or p[10].strip():
            continue
        frn = _s(p[22], 10)
        nn = org_norm(name)
        ekey = frn if frn and frn.strip("0") else (nn or None)
        if not ekey:
            continue
        out.add(usi)
        yield usi, (_s(h[0], 12), _s(h[2], 4), _s(h[1], 1), h[3], h[4], h[5], name, nn, frn, ekey, _s(p[16], 40),
                    (_s(p[17], 2) if re.fullmatch(r"[A-Za-z]{2}", p[17].strip()) else None), (_s(p[18], 10)))
    for usi in seen - out:
        yield usi, None


def rows_of(g, hd_lines, en_lines):
    """(usi, full row in COLS order, or None to drop it)."""
    for usi, r in records(hd_lines, en_lines):
        yield usi, None if r is None else (usi, r[0], g, *r[1:])


def read_group(g):
    """Yield license rows for one unpacked file group."""
    d = RAW / g
    with open(d / "HD.dat", encoding="latin-1") as hd, open(d / "EN.dat", encoding="latin-1") as en:
        for _, row in rows_of(g, hd, en):
            if row:
                yield row


def read_zip(g, path):
    """rows_of() straight from a complete or daily zip; a day without changes has no HD.dat."""
    with zipfile.ZipFile(path) as z:
        if "HD.dat" not in z.namelist():
            return
        with z.open("HD.dat") as hd, z.open("EN.dat") as en:
            yield from rows_of(g, (x.decode("latin-1") for x in hd), (x.decode("latin-1") for x in en))


def fetch_file(url, name, status=print, archive=True):
    # force: the name is reused every week and dev and prod share the fetch history, so never trust a local copy
    (RAW / "daily").mkdir(parents=True, exist_ok=True)
    r = fetch.download(url, RAW / name, source="fcculs", force=True, archive=archive, heavy=not name.startswith("daily/"), varies=name.startswith("daily/"), status=status)
    if r.deferred or r.path is None:
        raise RuntimeError(f"fcc: {url} not downloaded ({r.status})")
    return r.path


def listing(url, name) -> dict:
    """File name -> modification time (Eastern, naive) from the FCC's directory page."""
    text = fetch_file(url, f"daily/{name}.html", archive=False).read_text(errors="replace")
    found = re.findall(r'href="(l_\w+\.zip)">[^<]*</a>\s+(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)', text)
    if not found:
        raise RuntimeError(f"fcc: no files listed at {url}")
    return {f: dt.datetime.fromisoformat(t) for f, t in found}


def pending(g, days: dict, mark: dt.datetime | None):
    """Daily files newer than the mark, oldest first; None when they do not reach back to it (the complete file is needed)."""
    if mark is None:
        return None
    new = sorted((t, f) for f, t in days.items() if re.fullmatch(f"l_{CODES[g]}_(mon|tue|wed|thu|fri|sat|sun)[.]zip", f) and t > mark)
    before = [mark] + [t for t, _ in new]
    if any(b - a > MAX_GAP for a, b in zip(before, before[1:])):
        return None
    return new


def apply(conn, g, records_, table="fcc.licenses", full=False) -> dict:
    """Write only what differs. records_: (usi, row or None). full: they are the group's whole file, so other rows of the group go.
    The ekey of every row touched is put in temp table touched."""
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS touched (ekey text)")
    conn.execute(f"DROP TABLE IF EXISTS pg_temp.stage")
    conn.execute(f"CREATE TEMP TABLE stage AS SELECT {COLS} FROM {table} WITH NO DATA")
    conn.execute("DROP TABLE IF EXISTS pg_temp.dropped")
    conn.execute("CREATE TEMP TABLE dropped (usi bigint)")
    keep, gone = {}, set()
    for usi, row in records_:
        if row is None:
            keep.pop(usi, None)
            gone.add(usi)
        else:
            gone.discard(usi)
            keep[usi] = row
    with conn.cursor() as cur:
        db.copy_rows(cur, "stage", COLS.split(","), keep.values())
        db.copy_rows(cur, "dropped", ["usi"], ((u,) for u in gone))
    conn.execute("CREATE UNIQUE INDEX ON stage (usi)")
    conn.execute("ANALYZE stage")
    cols = COLS.split(",")
    differs = f"({', '.join('t.' + c for c in cols)}) IS DISTINCT FROM ({', '.join('s.' + c for c in cols)})"
    if full:
        held = conn.execute(f"SELECT count(*) FROM {table} WHERE grp = %s", (g,)).fetchone()[0]
        if len(keep) < 0.8 * held:
            raise RuntimeError(f"fcc: the complete {g} file has {len(keep):,} licenses, {held:,} are loaded; nothing changed")
        conn.execute(f"""INSERT INTO dropped SELECT t.usi FROM {table} t WHERE t.grp = %s
                         AND NOT EXISTS (SELECT 1 FROM stage s WHERE s.usi = t.usi)""", (g,))
    conn.execute(f"INSERT INTO touched SELECT t.ekey FROM {table} t JOIN dropped d ON d.usi = t.usi")
    conn.execute(f"INSERT INTO touched SELECT t.ekey FROM {table} t JOIN stage s ON s.usi = t.usi WHERE {differs}")
    out = {"deleted": conn.execute(f"DELETE FROM {table} t USING dropped d WHERE d.usi = t.usi").rowcount}
    out["changed"] = conn.execute(f"""WITH x AS (UPDATE {table} t SET {', '.join(f'{c} = s.{c}' for c in cols[1:])} FROM stage s
        WHERE s.usi = t.usi AND {differs} RETURNING t.ekey), y AS (INSERT INTO touched SELECT ekey FROM x) SELECT count(*) FROM x""").fetchone()[0]
    out["added"] = conn.execute(f"""WITH x AS (INSERT INTO {table} ({COLS}) SELECT {COLS} FROM stage s
        WHERE NOT EXISTS (SELECT 1 FROM {table} t WHERE t.usi = s.usi) RETURNING ekey), y AS (INSERT INTO touched SELECT ekey FROM x)
        SELECT count(*) FROM x""").fetchone()[0]
    conn.execute("DROP TABLE stage")
    conn.execute("DROP TABLE dropped")
    return out


COLS = "usi,call_sign,grp,service,status,grant_date,expired,canceled,licensee,name_norm,frn,ekey,city,state,zip"


LICENSEES = """
    SELECT ekey, (array_agg(licensee ORDER BY (status = 'A') DESC, grant_date DESC NULLS LAST, usi))[1] AS name, max(name_norm) AS name_norm, max(frn) AS frn,
           (array_agg(state ORDER BY (status = 'A') DESC, grant_date DESC NULLS LAST, usi))[1] AS state, (array_agg(city ORDER BY (status = 'A') DESC, grant_date DESC NULLS LAST, usi))[1] AS city,
           count(*)::int AS licenses, count(*) FILTER (WHERE status = 'A')::int AS active,
           count(*) FILTER (WHERE status = 'A' AND grp = 'LMbcast')::int AS bcast, count(*) FILTER (WHERE status = 'A' AND grp = 'LMcomm')::int AS comm,
           count(*) FILTER (WHERE status = 'A' AND grp = 'LMpriv')::int AS priv, count(*) FILTER (WHERE status = 'A' AND grp = 'cell')::int AS cell,
           count(*) FILTER (WHERE status = 'A' AND grp = 'micro')::int AS micro, count(*) FILTER (WHERE status = 'A' AND grp = 'paging')::int AS paging,
           count(*) FILTER (WHERE status = 'A' AND grp = 'market')::int AS market, count(*) FILTER (WHERE status = 'A' AND grp IN ('mdsitfs', 'coast'))::int AS other,
           min(grant_date) FILTER (WHERE grant_date >= DATE '1900-01-01') AS first_grant, max(grant_date) FILTER (WHERE grant_date <= current_date) AS last_grant,
           count(*) FILTER (WHERE grant_date BETWEEN current_date - 730 AND current_date)::int AS grants_2y
    FROM fcc.licenses {only} GROUP BY ekey"""


def licensees(conn, only_touched: bool) -> int:
    """Bring fcc.licensees up to date in place: all of it, or the keys in temp table touched. Returns rows written."""
    pick = "ekey IN (SELECT ekey FROM touched)"
    conn.execute("DROP TABLE IF EXISTS pg_temp.want")
    conn.execute(f"CREATE TEMP TABLE want AS {LICENSEES.format(only='WHERE ' + pick if only_touched else '')}")
    conn.execute("CREATE UNIQUE INDEX ON want (ekey)")
    conn.execute("ANALYZE want")
    cols = [r[0] for r in conn.execute("SELECT attname FROM pg_attribute WHERE attrelid = 'want'::regclass AND attnum > 0 ORDER BY attnum").fetchall()]
    n = conn.execute(f"""DELETE FROM fcc.licensees l WHERE NOT EXISTS (SELECT 1 FROM want w WHERE w.ekey = l.ekey)
                         {'AND l.' + pick if only_touched else ''}""").rowcount
    n += conn.execute(f"""UPDATE fcc.licensees l SET {', '.join(f'{c} = w.{c}' for c in cols[1:])} FROM want w WHERE w.ekey = l.ekey
                          AND ({', '.join('l.' + c for c in cols)}) IS DISTINCT FROM ({', '.join('w.' + c for c in cols)})""").rowcount
    n += conn.execute(f"""INSERT INTO fcc.licensees ({', '.join(cols)}) SELECT {', '.join(cols)} FROM want w
                          WHERE NOT EXISTS (SELECT 1 FROM fcc.licensees l WHERE l.ekey = w.ekey)""").rowcount
    conn.execute("DROP TABLE want")
    return n


def summarize(status=print) -> None:
    with db.connect() as conn:
        conn.execute("SET statement_timeout = '30min'")
        n = licensees(conn, only_touched=False)
    status(f"fcc: {n:,} licensee rows written")


def _put(conn, name, rows, source_date):
    conn.execute("""INSERT INTO fcc.loads (name, rows, source_date, loaded) VALUES (%s, %s, %s, now())
                    ON CONFLICT (name) DO UPDATE SET rows = excluded.rows, source_date = excluded.source_date, loaded = now()""", (name, rows, source_date))


def _eastern(http_date: str) -> dt.datetime:
    return parsedate_to_datetime(http_date).astimezone(ET).replace(tzinfo=None)


def _http(eastern: dt.datetime) -> str:
    return format_datetime(eastern.replace(tzinfo=ET).astimezone(dt.timezone.utc), usegmt=True)


def update(full=False, status=print) -> int:
    """0: rows changed. 9: nothing did."""
    conn = db.only_one("fcculs")
    if conn is None:
        status("fcc: already running")
        return 9
    conn.execute("SET statement_timeout = '30min'")
    conn.execute("SET lock_timeout = '10s'")
    if conn.execute("SELECT to_regclass('fcc.loads') IS NULL").fetchone()[0]:
        conn.execute(DDL)
    loads = {n: (r, sd, at) for n, r, sd, at in conn.execute("SELECT name, rows, source_date, loaded FROM fcc.loads").fetchall()}
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS touched (ekey text)")
    conn.commit()                                   # never hold a transaction open while downloading
    stamps = dict(p.split(":", 1) for p in (loads.get("licenses", (0, "", None))[1] or "").split("|") if ":" in p)
    days, complete = listing(DAILY, "daily"), listing(BASE, "complete")
    wrote, summary = {"added": 0, "changed": 0, "deleted": 0}, 0
    for g in GROUPS:
        kept = loads.get(f"daily:{g}", (0, None, None))[1]
        mark = dt.datetime.fromisoformat(kept) if kept else (_eastern(stamps[g]) if g in stamps else None)
        todo = None if full else pending(g, days, mark)
        whole = None
        if todo is None:
            made = complete[f"l_{g}.zip"]
            if mark is not None and made.date() < mark.date():
                raise RuntimeError(f"fcc: the complete {g} file ({made}) is older than what is loaded ({mark}); not applied")
            status(f"fcc: {g}: comparing the complete file of {made}")
            whole = fetch_file(f"{BASE}l_{g}.zip", f"l_{g}.zip", status)
            stamps[g] = _http(made)
            mark = made
            todo = pending(g, days, mark) or []
        files = [(t, fetch_file(DAILY + f, f"daily/{f}", status)) for t, f in todo]
        done = [apply(conn, g, read_zip(g, whole), full=True)] if whole else []
        for t, path in files:
            done.append(apply(conn, g, read_zip(g, path)))
            mark = t
        # the weekly complete file holds nothing beyond the dailies of its day, so it counts as loaded once they are
        made = complete.get(f"l_{g}.zip")
        if made and mark and mark.date() >= made.date():
            stamps[g] = _http(made)
        n = {k: sum(d[k] for d in done) for k in wrote}
        if done:
            summary += licensees(conn, only_touched=True)
            conn.execute("TRUNCATE touched")
            status(f"fcc: {g}: {len(done)} file(s) to {mark}: {n}")
            _put(conn, f"daily:{g}", sum(n.values()), mark.isoformat(sep=" "))
        conn.commit()                               # one group at a time: its rows, its licensees and its mark together
        wrote = {k: wrote[k] + n[k] for k in wrote}
    # grants age out of the two-year count with no change to the license
    last = loads.get("checked", (0, None, None))[2] or loads.get("licenses", (0, None, None))[2]
    if last:
        conn.execute("""INSERT INTO touched SELECT ekey FROM fcc.licenses WHERE (grant_date >= %(d)s::date - 731 AND grant_date < current_date - 730)
                        OR (grant_date > %(d)s::date - 1 AND grant_date <= current_date)""", {"d": last.date()})
    summary += licensees(conn, only_touched=True)
    total = conn.execute("SELECT count(*) FROM fcc.licenses").fetchone()[0]
    stamp = "|".join(f"{g}:{stamps[g]}" for g in GROUPS if g in stamps)
    changed = sum(wrote.values())
    if changed or "licenses" not in loads:
        _put(conn, "licenses", total, stamp)
    else:
        conn.execute("UPDATE fcc.loads SET source_date = %s WHERE name = 'licenses'", (stamp,))
    _put(conn, "checked", changed, max((t for t in days.values()), default=None).isoformat(sep=" "))
    conn.commit()
    conn.close()
    status(f"fcc: {total:,} licenses; {wrote}; {summary:,} licensee rows written")
    return 0 if changed or summary else 9


def main(argv=None) -> None:
    args = list(argv if argv is not None else sys.argv[1:])
    if args == ["summarize"]:
        summarize()
        return
    # "download load summarize --if-changed" (scripts/nightly.sh) is the nightly update
    code = update(full="full" in args or "--force" in args)
    if code:
        sys.exit(code)           # 9: nothing new, not a failure


if __name__ == "__main__":
    main()
