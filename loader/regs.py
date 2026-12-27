"""Regulations.gov: federal rulemaking dockets and public comments (owner request 2026-12-07; first loaded 2026-12-27).

Source: https://open.gsa.gov/api/regulationsgov/ (API v4, US government data). Needs a free api.data.gov key in .env as REGULATIONS_API_KEY
(1,000 requests an hour); without it the nightly fails and says so.

The comment list gives only a title ("Comment submitted by <name>") for each comment; the commenter's own fields sit behind one request per
comment, which is out of reach. So the commenter is read from the title, and only commenters whose name reads as an organization (legal form or
institution word) are stored by name; every other comment is counted on its docket and its author's name is never stored (private individuals).

Comments are read by agency in the order they were last modified, 250 a request (docket by docket would take months). Each agency has two readers
in regs.agency_state: "new" starts 30 days before the first run and is what the nightly continues; "old" is the history up to there (8.7 million
comments, about 40 hours), read by `backfill` in chunks that give the load queue back in between. The dates come back in UTC and the filter takes
Eastern time (tested 2026-12-27).

  python -m loader.regs nightly     dockets and comments changed since the last run (exit 9: nothing new)
  python -m loader.regs backfill    the history, until done; safe to stop and start
  python -m loader.regs status
"""
from __future__ import annotations

import os
import re
import sys
import time
import datetime as dt
from zoneinfo import ZoneInfo

from loader import db, fetch

KEY = os.environ.get("REGULATIONS_API_KEY", "")
BASE = "https://api.regulations.gov/v4/"
AGENCIES = ["EPA", "DOE", "DOI", "NRC", "PHMSA", "USDA", "FWS", "NOAA", "BLM", "BOEM", "BSEE", "OSM", "EERE", "FS"]
PAUSE = 3.2                                   # with the request itself, about 950 an hour
EASTERN = ZoneInfo("America/New_York")
DDL = """
CREATE SCHEMA IF NOT EXISTS regs;
CREATE TABLE IF NOT EXISTS regs.dockets (id text PRIMARY KEY, agency text, title text, type text, modified timestamptz, program text,
    n_comments integer, n_org_comments integer, fetched timestamptz DEFAULT now());
CREATE TABLE IF NOT EXISTS regs.comments (id text PRIMARY KEY, docket_id text NOT NULL, agency text, posted date, title text,
    commenter text, norm text, withdrawn boolean);
CREATE TABLE IF NOT EXISTS regs.comment_state (docket_id text PRIMARY KEY, cursor text, done boolean DEFAULT false, updated timestamptz DEFAULT now());
CREATE TABLE IF NOT EXISTS regs.agency_state (agency text, part text, cursor timestamptz, until timestamptz, done boolean NOT NULL DEFAULT false,
    updated timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (agency, part));
CREATE INDEX IF NOT EXISTS regs_comments_docket ON regs.comments (docket_id);
CREATE INDEX IF NOT EXISTS regs_comments_norm ON regs.comments (norm);
CREATE INDEX IF NOT EXISTS regs_dockets_agency ON regs.dockets (agency, modified DESC);
"""
ORG = re.compile(r"\b(inc|llc|l\.l\.c|corp|corporation|co|company|ltd|lp|llp|plc|association|assn|coalition|council|alliance|institute|foundation|"
                 r"society|federation|union|committee|commission|department|dept|agency|authority|district|county|city|town|state of|"
                 r"university|college|school|hospital|chamber|partnership|group|fund|trust|network|center|centre|cooperative|coop|"
                 r"utility|utilities|electric|energy|power|gas|oil|petroleum|pipeline|resources|industries|bureau|office of|tribe|tribal|nation|"
                 r"club|league|project|campaign|action|watch|conservancy|sierra|earthjustice|riverkeeper|alliance)\b", re.I)
TITLE = re.compile(r"^(?:comment|comments|public comment|public submission|submission|letter|response)s?\s+(?:submitted\s+|from\s+|by\s+|on\s+behalf\s+of\s+)+(.+)$", re.I)


def norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def commenter(title: str | None) -> str | None:
    """The organization named in a comment title, or None for a private individual or an anonymous comment."""
    m = TITLE.match((title or "").strip())
    if not m:
        return None
    name = re.sub(r"\s*\(.*?\)\s*$", "", m.group(1)).strip(" .")
    if not name or name.lower().startswith(("anonymous", "no name", "unknown", "an anonymous")):
        return None
    return name[:300] if ORG.search(name) else None


def api(path: str, params: dict) -> dict:
    """One API call through loader.fetch (declared User-Agent, host pacing, back-off). The key goes in a header, so no URL in a log or an error
    message can carry it. PAUSE keeps us under the key's 1,000 requests an hour."""
    last = None
    for i in range(4):
        try:
            r = fetch.get(BASE + path, params=params, headers={"X-Api-Key": KEY}, timeout=120, crawl=False)
            if r.status_code < 400:
                left = r.headers.get("X-RateLimit-Remaining")
                data = r.json()
                time.sleep(600 if left is not None and int(left) < 5 else PAUSE)
                return data
            last = f"HTTP {r.status_code}"
            time.sleep(900 if r.status_code == 429 else 10 * (i + 1))
        except Exception as e:  # noqa: BLE001
            last = type(e).__name__
            time.sleep(10 * (i + 1))
    raise RuntimeError(f"{path}: {last}")


def when(v: str | None) -> dt.datetime | None:
    return dt.datetime.fromisoformat(v.replace("Z", "+00:00")) if v else None


def eastern(t: dt.datetime) -> str:
    """The filter's format: Eastern time, while the dates come back in UTC."""
    return t.astimezone(EASTERN).strftime("%Y-%m-%d %H:%M:%S")


def pages(path: str, params: dict, since: dt.datetime | None, until: dt.datetime | None = None):
    """Yield (rows, the date to go on from) in the order last modified: 250 a page, 20 pages a query, then again from the last date seen."""
    F, cursor = "filter[lastModifiedDate]", since
    while True:
        p, start = {**params, "page[size]": 250, "sort": "lastModifiedDate"}, cursor
        if cursor:
            p[F + "[ge]"] = eastern(cursor)
        if until:
            p[F + "[le]"] = eastern(until)
        for page in range(1, 21):
            d = api(path, {**p, "page[number]": page})
            rows = d.get("data") or []
            seen = [when(r["attributes"].get("lastModifiedDate")) for r in rows]
            cursor = max([x for x in (*seen, cursor) if x], default=None)
            yield rows, cursor
            if not (d.get("meta") or {}).get("hasNextPage"):
                return
        if cursor == start:                      # 5,000 rows in one second: the API can't list the rest
            print(f"regs: more than 5,000 {path} at {cursor}; going on after it", flush=True)
            cursor += dt.timedelta(seconds=1)


def dockets(conn, agencies: list[str]) -> int:
    wrote = 0
    for ag in agencies:
        since = conn.execute("SELECT max(modified) FROM regs.dockets WHERE agency = %s", (ag,)).fetchone()[0]
        n = 0
        for rows, _ in pages("dockets", {"filter[agencyId]": ag, "filter[docketType]": "Rulemaking"}, since):
            for r in rows:
                a = r["attributes"]
                n += conn.execute("""INSERT INTO regs.dockets AS d (id, agency, title, type, modified) VALUES (%s,%s,%s,%s,%s)
                                     ON CONFLICT (id) DO UPDATE SET title = EXCLUDED.title, modified = EXCLUDED.modified, fetched = now()
                                     WHERE (d.title, d.modified) IS DISTINCT FROM (EXCLUDED.title, EXCLUDED.modified)""",
                                  (r["id"], ag, (a.get("title") or "")[:1000], a.get("docketType"), a.get("lastModifiedDate"))).rowcount
            conn.commit()
        wrote += n
        print(f"regs: {ag} {n:,} dockets new or changed", flush=True)
    return wrote


def docket_of(comment_id: str) -> str:
    """EPA-HQ-OAR-2021-0317-0042 is comment 42 on docket EPA-HQ-OAR-2021-0317."""
    return re.sub(r"(-DRAFT)?-[^-]+$", "", comment_id)


def store(conn, ag: str, rows: list, known: set) -> set:
    """One page of comments. Returns the dockets that got new ones."""
    out = []
    for r in rows:
        did, a = docket_of(r["id"]), r["attributes"]
        if did in known:                          # rulemaking dockets only
            who = commenter(a.get("title"))
            out.append((r["id"], did, ag, (a.get("postedDate") or "")[:10] or None, (a.get("title") or "")[:300] if who else None, who,
                        norm(who) if who else None, a.get("withdrawn")))
    if not out:
        return set()
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS rc (LIKE regs.comments)")
    conn.execute("DELETE FROM rc")
    cols = ["id", "docket_id", "agency", "posted", "title", "commenter", "norm", "withdrawn"]
    with conn.cursor() as cur:
        db.copy_rows(cur, "rc", cols, out)
    return {r[0] for r in conn.execute(f"""INSERT INTO regs.comments AS c ({', '.join(cols)}) SELECT DISTINCT ON (id) {', '.join(cols)} FROM rc
        ON CONFLICT (id) DO UPDATE SET title = EXCLUDED.title, commenter = EXCLUDED.commenter, norm = EXCLUDED.norm, withdrawn = EXCLUDED.withdrawn
        WHERE (c.title, c.withdrawn) IS DISTINCT FROM (EXCLUDED.title, EXCLUDED.withdrawn) RETURNING docket_id""").fetchall()}


def comments(conn, part: str, seconds: float) -> tuple[int, bool]:
    """Go on with each agency's reader for up to `seconds`. Returns (dockets that got comments, whether every agency is up to date)."""
    end, touched, finished = time.time() + seconds, set(), True
    known = {r[0] for r in conn.execute("SELECT id FROM regs.dockets").fetchall()}
    todo = conn.execute("SELECT agency, cursor, until FROM regs.agency_state WHERE part = %s AND NOT done ORDER BY updated, agency", (part,)).fetchall()
    for ag, cursor, until in todo:
        whole = False
        if time.time() < end:
            for rows, cursor in pages("comments", {"filter[agencyId]": ag}, cursor, until):
                touched |= store(conn, ag, rows, known)
                conn.execute("UPDATE regs.agency_state SET cursor = %s, updated = now() WHERE agency = %s AND part = %s", (cursor, ag, part))
                conn.commit()
                if time.time() > end:
                    break
            else:
                whole = True
        if whole and part == "old":
            conn.execute("UPDATE regs.agency_state SET done = true WHERE agency = %s AND part = 'old'", (ag,))
            print(f"regs: {ag} history done", flush=True)
        finished = finished and whole
    conn.execute("""UPDATE regs.dockets d SET n_comments = c.n, n_org_comments = c.o FROM (SELECT docket_id, count(*) AS n, count(commenter) AS o
                    FROM regs.comments WHERE docket_id = ANY(%s) GROUP BY 1) c WHERE d.id = c.docket_id""", (list(touched),))
    conn.commit()
    return len(touched), finished


def setup(conn) -> None:
    db.setup(conn, DDL)
    start = dt.datetime.now(dt.timezone.utc).replace(microsecond=0) - dt.timedelta(days=30)
    for ag in AGENCIES:
        conn.execute("""INSERT INTO regs.agency_state (agency, part, cursor, until) VALUES (%s, 'new', %s, NULL), (%s, 'old', NULL, %s)
                        ON CONFLICT DO NOTHING""", (ag, start, ag, start))
    conn.commit()


def nightly() -> int:
    with db.only_one("regs"), db.connect() as conn:
        setup(conn)
        n = dockets(conn, AGENCIES)
        m, whole = comments(conn, "new", 3600)
    print(f"regs: {n:,} dockets new or changed, {m:,} dockets with new comments" + ("" if whole else "; the rest tomorrow"), flush=True)
    return 0 if n or m else 9


def backfill(chunk: float = 900) -> int:
    """A chunk at a time, letting the queue go in between so the nightly gets its turn."""
    while True:
        with db.only_one("regs"), db.connect() as conn:
            setup(conn)
            if not conn.execute("SELECT 1 FROM regs.agency_state WHERE part = 'old' AND NOT done LIMIT 1").fetchone():
                print("regs: the history is complete", flush=True)
                return 0
            n, _ = comments(conn, "old", chunk)
            print(f"{dt.datetime.now():%m-%d %H:%M} regs history: {n:,} dockets this turn,", conn.execute("SELECT count(*), count(commenter) FROM regs.comments").fetchone(), flush=True)
        time.sleep(15)


def status() -> None:
    conn = db.connect()
    try:
        for q in ("SELECT agency, count(*) FROM regs.dockets GROUP BY 1 ORDER BY 2 DESC", "SELECT count(*), count(commenter) FROM regs.comments"):
            print(conn.execute(q).fetchall())
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        print("not loaded", str(e)[:80])


def need_key() -> bool:
    if KEY and KEY != "DEMO_KEY":
        return False
    print("REGULATIONS_API_KEY is not set in .env: sign up free at https://api.data.gov/signup/ and add REGULATIONS_API_KEY=<key>")
    return True


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "status":
        status()
    elif need_key():
        sys.exit(1)
    else:
        sys.exit({"nightly": nightly, "backfill": backfill}[cmd]())
