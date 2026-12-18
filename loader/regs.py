"""Regulations.gov: federal rulemaking dockets and public comments (owner request 2026-12-07).

Source: https://open.gsa.gov/api/regulationsgov/ (API v4, US government data). Needs a free api.data.gov key in .env as
REGULATIONS_API_KEY (the shared DEMO_KEY allows 10 requests an hour: enough to check field names, not to load). Without the key every
command prints how to get one and exits 0, so the nightly run is harmless.

The comment list endpoint returns only a title ("Comment submitted by <name>") for each comment; the commenter's own fields
(organization, first and last name) sit behind one request per comment, which is out of reach at 1,000 requests an hour. So the commenter
is read from the title, and only commenters whose name reads as an organization (legal form or institution word) are stored by name;
every other comment is counted on its docket and its author's name is never stored (private individuals).

  python -m loader.regs dockets [AGENCY ...]   rulemaking dockets (default agencies: EPA FERC DOE DOI NRC PHMSA USDA FWS NOAA BLM)
  python -m loader.regs comments [AGENCY ...]  comments on the stored dockets, newest dockets first, resumable (regs.comment_state)
  python -m loader.regs status
  python -m loader.regs nightly                dockets modified since the last run, then comments on those dockets
"""
from __future__ import annotations

import os
import re
import sys
import time
import json
from loader import db, fetch

KEY = os.environ.get("REGULATIONS_API_KEY", "")
BASE = "https://api.regulations.gov/v4/"
AGENCIES = ["EPA", "FERC", "DOE", "DOI", "NRC", "PHMSA", "USDA", "FWS", "NOAA", "BLM", "BOEM", "BSEE", "OSM", "USFS", "EERE"]
PAUSE = 3.8                                   # about 950 requests an hour
DDL = """
CREATE SCHEMA IF NOT EXISTS regs;
CREATE TABLE IF NOT EXISTS regs.dockets (id text PRIMARY KEY, agency text, title text, type text, modified timestamptz, program text,
    n_comments integer, n_org_comments integer, fetched timestamptz DEFAULT now());
CREATE TABLE IF NOT EXISTS regs.comments (id text PRIMARY KEY, docket_id text NOT NULL, agency text, posted date, title text,
    commenter text, norm text, withdrawn boolean);
CREATE TABLE IF NOT EXISTS regs.comment_state (docket_id text PRIMARY KEY, cursor text, done boolean DEFAULT false, updated timestamptz DEFAULT now());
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
    """One regulations.gov API call through loader.fetch (declared User-Agent, host pacing, 429/5xx back-off). The key goes in
    the query (params=), never into a URL that is logged. PAUSE keeps us under the key's 1,000 requests an hour."""
    last = None
    for i in range(3):
        try:
            r = fetch.get(BASE + path, params={**params, "api_key": KEY}, timeout=120, crawl=False)
            if r.status_code >= 400:
                last = f"HTTP {r.status_code}"
                time.sleep(900 if r.status_code == 429 else 10 * (i + 1))
                continue
            remaining = r.headers.get("X-RateLimit-Remaining")
            data = r.json()
            if remaining is not None and int(remaining) < 5:
                time.sleep(600)
            time.sleep(PAUSE)
            return data
        except fetch.FetchError as e:
            last = e
            time.sleep(10 * (i + 1))
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(10 * (i + 1))
    raise RuntimeError(f"{path}: {last}")


def paged(path: str, params: dict, date_field: str = "lastModifiedDate"):
    """Walk a listing: 250 per page, 20 pages per query, then restart after the last date seen (sorted ascending by that date)."""
    cursor = params.pop("_since", None)
    while True:
        p = {**params, "page[size]": 250, "sort": date_field}
        if cursor:
            p[f"filter[{date_field}][ge]"] = cursor
        last, got = None, 0
        for page in range(1, 21):
            d = api(path, {**p, "page[number]": page})
            rows = d.get("data") or []
            for r in rows:
                got += 1
                last = r["attributes"].get(date_field) or last
                yield r
            if not d.get("meta", {}).get("hasNextPage"):
                return
        if not last or last == cursor:
            return
        cursor = last.replace("T", " ").replace("Z", "")[:19]


def dockets(agencies: list[str]) -> None:
    conn = db.connect()
    conn.execute(DDL)
    conn.commit()
    for ag in agencies:
        since = conn.execute("SELECT max(modified) FROM regs.dockets WHERE agency = %s", (ag,)).fetchone()[0]
        n = 0
        for r in paged("dockets", {"filter[agencyId]": ag, "filter[docketType]": "Rulemaking",
                                   "_since": since.strftime("%Y-%m-%d %H:%M:%S") if since else None}):
            a = r["attributes"]
            conn.execute("""INSERT INTO regs.dockets (id, agency, title, type, modified, program) VALUES (%s,%s,%s,%s,%s,%s)
                            ON CONFLICT (id) DO UPDATE SET title = EXCLUDED.title, modified = EXCLUDED.modified, fetched = now()""",
                         (r["id"], a.get("agencyId") or ag, (a.get("title") or "")[:1000], a.get("docketType"), a.get("lastModifiedDate"),
                          None))
            n += 1
            if n % 250 == 0:
                conn.commit()
        conn.commit()
        print(ag, "dockets", n, flush=True)


def comments(agencies: list[str], limit: int = 100000) -> None:
    conn = db.connect()
    conn.execute(DDL)
    conn.commit()
    todo = conn.execute("""SELECT d.id, d.agency, s.cursor FROM regs.dockets d LEFT JOIN regs.comment_state s ON s.docket_id = d.id
                           WHERE d.agency = ANY(%s) AND coalesce(s.done, false) = false ORDER BY d.modified DESC LIMIT %s""",
                        (agencies, limit)).fetchall()
    for did, ag, cur in todo:
        n = 0
        for r in paged("comments", {"filter[docketId]": did, "_since": cur}):
            a = r["attributes"]
            who = commenter(a.get("title"))
            conn.execute("""INSERT INTO regs.comments (id, docket_id, agency, posted, title, commenter, norm, withdrawn)
                            VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (id) DO NOTHING""",
                         (r["id"], did, a.get("agencyId") or ag, (a.get("postedDate") or "")[:10] or None,
                          (a.get("title") or "")[:300] if who else None, who, norm(who) if who else None, a.get("withdrawn")))
            n += 1
            if n % 250 == 0:
                conn.commit()
        conn.execute("""INSERT INTO regs.comment_state (docket_id, done) VALUES (%s, true) ON CONFLICT (docket_id)
                        DO UPDATE SET done = true, updated = now()""", (did,))
        conn.execute("""UPDATE regs.dockets d SET n_comments = (SELECT count(*) FROM regs.comments c WHERE c.docket_id = d.id),
                        n_org_comments = (SELECT count(*) FROM regs.comments c WHERE c.docket_id = d.id AND c.commenter IS NOT NULL)
                        WHERE d.id = %s""", (did,))
        conn.commit()
        print(did, n, flush=True)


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
    ags = [a.upper() for a in sys.argv[2:]] or AGENCIES
    if cmd == "status":
        status()
    elif need_key():
        pass
    elif cmd == "dockets":
        dockets(ags)
    elif cmd == "comments":
        comments(ags)
    elif cmd == "nightly":
        dockets(AGENCIES)
        comments(AGENCIES, limit=60)
