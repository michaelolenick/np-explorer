"""South Africa: Parliamentary Monitoring Group (PMG) open API -> schema za (owner, 2026-12-10).

Source: https://api.pmg.org.za (documented at https://github.com/OpenUpSA/pmg-cms-2/blob/master/API.md; read-only; content CC BY 3.0 ZA,
credit PMG). Members (with party, province, committee memberships), committees, committee meetings, and per-meeting attendance.
No MP voting endpoint exists in the API (checked 2026-12-10), so votes are not loaded. Requests go through loader.fetch (one at a time, paced, shared User-Agent; pages kept in /bulk/za_pmg/<endpoint> and the raw archive),
resumable (za.pmg_progress), idempotent upserts. Every row keeps its source URL and retrieval time. No AI.

    python -m loader.za_pmg run [--only members,committees,meetings,attendance] [--max-pages N]
    python -m loader.za_pmg update      NIGHTLY: only what is new or changed (exit 9: nothing new)
    python -m loader.za_pmg status

update reads the newest pages of meetings and attendance (both newest first) back WINDOW_DAYS, fetches attendance per meeting for new or
edited meetings older than that, and once a week re-reads members and committees and compares each committee's meeting count with ours,
reading only the committees whose count moved. It also looks for a new Register of Members' Interests (loader.za_register.update).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
import tarfile
from pathlib import Path

from loader import db, fetch

API = "https://api.pmg.org.za"
RAW = Path("/bulk/za_pmg")

DDL = """
CREATE SCHEMA IF NOT EXISTS za;
CREATE TABLE IF NOT EXISTS za.pmg_progress (endpoint text PRIMARY KEY, next_page integer NOT NULL DEFAULT 0, total integer, done boolean NOT NULL DEFAULT false, updated timestamptz DEFAULT now());
CREATE TABLE IF NOT EXISTS za.parties (pmg_id integer PRIMARY KEY, name text NOT NULL, source_url text, retrieved_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS za.members (pmg_id integer PRIMARY KEY, name text NOT NULL, name_norm text, house text, house_id integer, party_id integer, party text, province text,
    start_date date, current boolean, bio text, pa_url text, profile_pic_url text, source_url text, retrieved_at timestamptz NOT NULL DEFAULT now());
CREATE INDEX IF NOT EXISTS za_members_norm ON za.members (name_norm);
CREATE TABLE IF NOT EXISTS za.committees (pmg_id integer PRIMARY KEY, name text NOT NULL, house text, house_id integer, active boolean, ad_hoc boolean, last_active_year integer,
    source_url text, retrieved_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS za.committee_members (member_id integer NOT NULL, committee_id integer NOT NULL, membership_id integer, source_url text, retrieved_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (member_id, committee_id));
CREATE TABLE IF NOT EXISTS za.meetings (pmg_id integer PRIMARY KEY, committee_id integer, meeting_date timestamptz, title text, house_id integer, source_url text, retrieved_at timestamptz NOT NULL DEFAULT now());
CREATE INDEX IF NOT EXISTS za_meetings_committee ON za.meetings (committee_id, meeting_date);
CREATE TABLE IF NOT EXISTS za.attendance (pmg_id bigint PRIMARY KEY, member_id integer NOT NULL, meeting_id integer NOT NULL, attendance text, chairperson boolean, alternate_member boolean,
    source_url text, retrieved_at timestamptz NOT NULL DEFAULT now());
CREATE INDEX IF NOT EXISTS za_att_member ON za.attendance (member_id);
CREATE INDEX IF NOT EXISTS za_att_meeting ON za.attendance (meeting_id);
ALTER TABLE za.meetings ADD COLUMN IF NOT EXISTS pmg_updated_at timestamptz;
CREATE TABLE IF NOT EXISTS za.checks (id bigserial PRIMARY KEY, source text NOT NULL, checked_at timestamptz NOT NULL DEFAULT now(), ok boolean NOT NULL, changed int NOT NULL DEFAULT 0, note text);
CREATE TABLE IF NOT EXISTS za.pmg_counts (committee_id integer PRIMARY KEY, api_count integer NOT NULL, checked_at timestamptz NOT NULL DEFAULT now());
"""

ENDPOINTS = {"members": "member", "committees": "committee", "meetings": "committee-meeting", "attendance": "committee-meeting-attendance"}


def norm(name: str) -> str:
    """'Abader, Ms ZS' -> 'abader zs': surname + initials, titles dropped (deterministic)."""
    import re
    s = re.sub(r"\b(mr|ms|mrs|miss|dr|prof|adv|hon|rev|inkosi|chief|lt|gen|col)\b\.?", " ", name.lower())
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def get(client, url: str, params: dict | None = None) -> dict:
    """One page of the documented PMG API through loader.fetch (client is unused, kept for the old signature)."""
    try:
        r = fetch.get(url, params=params, timeout=60, crawl=False)
        r.raise_for_status()
        return r.json()
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"giving up on {url}: {e}")


def get_page(name: str, ep: str, page: int) -> dict:
    """Live: the API page, kept as RAW/<name>/NNNNN.json; with --from-archive: the same page read back from the restored bundle."""
    f = RAW / name / f"{page:05d}.json"
    if fetch.FROM_ARCHIVE:
        if not f.exists():
            raise RuntimeError(f"{name} page {page} is not in the raw archive bundle")
        return json.loads(f.read_bytes())
    data = get(None, f"{API}/{ep}/", {"page": page})
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(json.dumps(data).encode())
    return data


def _restore(name: str) -> None:
    from loader import rawarchive
    d, tar = RAW / name, RAW / f"{name}.tar"
    rawarchive.restore("za_pmg", tar, name=f"{name}.tar", date=fetch.FROM_ARCHIVE)
    d.mkdir(parents=True, exist_ok=True)
    for x in d.glob("*"):
        x.unlink()
    with tarfile.open(tar) as tf:
        tf.extractall(d, filter="data")
    tar.unlink()


def d(v):
    return (v or None) and str(v)[:10]


def _changed(table: str, cols: str) -> str:
    """WHERE clause of an upsert: update only when one of cols differs."""
    c = [x.strip() for x in cols.split(",")]
    return f" WHERE ({', '.join(f'{table}.{x}' for x in c)}) IS DISTINCT FROM ({', '.join(f'excluded.{x}' for x in c)})"


def load_member(conn, m: dict) -> int:
    house = m.get("house") or {}
    party = m.get("party") or {}
    prov = m.get("province") or {}
    n = 0
    if party.get("id"):
        n += conn.execute("INSERT INTO za.parties (pmg_id, name, source_url) VALUES (%s,%s,%s) ON CONFLICT (pmg_id) DO UPDATE SET name = excluded.name, retrieved_at = now()"
                          + _changed("za.parties", "name"), (party["id"], party.get("name") or "", m.get("url"))).rowcount
    cols = "name, name_norm, house, house_id, party_id, party, province, start_date, current, bio, pa_url, profile_pic_url, source_url"
    n += conn.execute(f"""INSERT INTO za.members (pmg_id, {cols})
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (pmg_id) DO UPDATE SET name = excluded.name, name_norm = excluded.name_norm,
                    house = excluded.house, house_id = excluded.house_id, party_id = excluded.party_id, party = excluded.party, province = excluded.province,
                    start_date = excluded.start_date, current = excluded.current, bio = excluded.bio, pa_url = excluded.pa_url, profile_pic_url = excluded.profile_pic_url,
                    source_url = excluded.source_url, retrieved_at = now()""" + _changed("za.members", cols),
                 (m["id"], m["name"], norm(m["name"]), house.get("name"), m.get("house_id"), m.get("party_id"), party.get("name"), prov.get("name"),
                  d(m.get("start_date")), m.get("current"), m.get("bio") or None, m.get("pa_url") or m.get("pa_link"), m.get("profile_pic_url"), m.get("url"))).rowcount
    for ms in m.get("memberships") or []:
        if ms.get("committee_id"):
            n += conn.execute("""INSERT INTO za.committee_members (member_id, committee_id, membership_id, source_url) VALUES (%s,%s,%s,%s)
                            ON CONFLICT (member_id, committee_id) DO NOTHING""", (m["id"], ms["committee_id"], ms.get("id"), m.get("url"))).rowcount
            c = ms.get("committee") or {}
            if c.get("id"):
                n += load_committee(conn, c)
    return n


def load_committee(conn, c: dict) -> int:
    house = c.get("house") or {}
    # the copy of a committee inside a member record is thinner than the committee endpoint's: blanks never overwrite
    return conn.execute("""INSERT INTO za.committees (pmg_id, name, house, house_id, active, ad_hoc, last_active_year, source_url) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (pmg_id) DO UPDATE SET name = excluded.name, house = coalesce(excluded.house, za.committees.house), house_id = coalesce(excluded.house_id, za.committees.house_id),
                    active = coalesce(excluded.active, za.committees.active), ad_hoc = coalesce(excluded.ad_hoc, za.committees.ad_hoc),
                    last_active_year = coalesce(excluded.last_active_year, za.committees.last_active_year), retrieved_at = now()
                    WHERE (za.committees.name, za.committees.house, za.committees.house_id, za.committees.active, za.committees.ad_hoc, za.committees.last_active_year)
                      IS DISTINCT FROM (excluded.name, coalesce(excluded.house, za.committees.house), coalesce(excluded.house_id, za.committees.house_id),
                          coalesce(excluded.active, za.committees.active), coalesce(excluded.ad_hoc, za.committees.ad_hoc), coalesce(excluded.last_active_year, za.committees.last_active_year))""",
                        (c["id"], c.get("name") or "", house.get("name"), c.get("house_id"), c.get("active"), c.get("ad_hoc"), c.get("last_active_year"), c.get("url"))).rowcount


def load_meeting(conn, m: dict) -> int:
    n = conn.execute("""INSERT INTO za.meetings (pmg_id, committee_id, meeting_date, title, house_id, source_url) VALUES (%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (pmg_id) DO UPDATE SET committee_id = excluded.committee_id, meeting_date = excluded.meeting_date, title = excluded.title, retrieved_at = now()"""
                     + _changed("za.meetings", "committee_id, meeting_date, title"),
                     (int(m["id"]), int(m["committee_id"]) if m.get("committee_id") else None, m.get("date"), (m.get("title") or "")[:500],
                      int(m["house_id"]) if m.get("house_id") else None, m.get("url"))).rowcount
    conn.execute("UPDATE za.meetings SET pmg_updated_at = %s WHERE pmg_id = %s", (m.get("updated_at"), int(m["id"])))
    return n


def load_attendance(conn, a: dict) -> int:
    return conn.execute("""INSERT INTO za.attendance (pmg_id, member_id, meeting_id, attendance, chairperson, alternate_member, source_url) VALUES (%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (pmg_id) DO UPDATE SET attendance = excluded.attendance, chairperson = excluded.chairperson, retrieved_at = now()"""
                        + _changed("za.attendance", "attendance, chairperson"),
                        (a["id"], a["member_id"], a["meeting_id"], a.get("attendance"), a.get("chairperson"), a.get("alternate_member"),
                         f"{API}/committee-meeting-attendance/?page=0")).rowcount


LOADERS = {"members": load_member, "committees": load_committee, "meetings": load_meeting, "attendance": load_attendance}


def run(only: list[str], max_pages: int | None) -> None:
    conn = db.connect()
    conn.execute(DDL)
    conn.commit()
    for name in only:
        ep = ENDPOINTS[name]
        row = conn.execute("SELECT next_page, done FROM za.pmg_progress WHERE endpoint = %s", (name,)).fetchone()
        page = row[0] if row else 0
        if row and row[1]:
            page = 0                                           # a finished endpoint is refreshed from the start
        n = 0
        if fetch.FROM_ARCHIVE:
            _restore(name)
            page = 0
        while True:
            data = get_page(name, ep, page)
            for item in data.get("results", []):
                LOADERS[name](conn, item)
            nxt = data.get("next")
            conn.execute("""INSERT INTO za.pmg_progress (endpoint, next_page, total, done, updated) VALUES (%s,%s,%s,%s,now())
                            ON CONFLICT (endpoint) DO UPDATE SET next_page = excluded.next_page, total = excluded.total, done = excluded.done, updated = now()""",
                         (name, page + 1, data.get("count"), not nxt))
            conn.commit()
            page += 1
            n += 1
            if n % 20 == 0:
                print(f"{name}: page {page} of ~{(data.get('count') or 0) // 50 + 1}", flush=True)
            if not nxt or (max_pages and n >= max_pages):
                break
        if not nxt:
            fetch.archive_dir("za_pmg", RAW / name, name=f"{name}.tar")
        print(f"{name}: finished at page {page}", flush=True)


# ---------- nightly update ----------
WINDOW_DAYS = 60        # meetings this recent are re-read every night (attendance is added after the meeting)
WEEKLY_DAYS = 7


def _date(v) -> dt.date | None:
    return dt.date.fromisoformat(v[:10]) if v else None


def _page(path: str, **params) -> dict:
    return get(None, path if path.startswith("http") else f"{API}/{path}/", params or None)


def recent_meetings(conn, floor: dt.date) -> tuple[int, list[tuple[int, str]]]:
    """Read meeting pages (newest first) down to floor. Returns (rows written, [(id, attendance_url)] of new or edited meetings)."""
    held = {r[0]: r[1] for r in conn.execute("SELECT pmg_id, pmg_updated_at FROM za.meetings WHERE meeting_date >= %s", (floor - dt.timedelta(days=1),)).fetchall()}
    page, n, todo = 0, 0, []
    while True:
        data = _page("committee-meeting", page=page)
        for m in data.get("results", []):
            if not m.get("date") or _date(m["date"]) < floor:
                continue
            was, now = held.get(int(m["id"])), m.get("updated_at")
            if int(m["id"]) not in held or (was and now and dt.datetime.fromisoformat(now) != was):
                todo.append((int(m["id"]), m.get("attendance_url")))
            n += load_meeting(conn, m)
        conn.commit()
        dates = [_date(m["date"]) for m in data.get("results", []) if m.get("date")]
        page += 1
        if not data.get("next") or (dates and max(dates) < floor):
            return n, todo


def recent_attendance(conn, floor: dt.date) -> int:
    """Attendance pages are ordered by meeting date, newest first: read until a page holds only meetings older than floor."""
    page, n = 0, 0
    while True:
        data = _page("committee-meeting-attendance", page=page)
        rows = data.get("results", [])
        for a in rows:
            n += load_attendance(conn, a)
        conn.commit()
        dates = dict(conn.execute("SELECT pmg_id, meeting_date::date FROM za.meetings WHERE pmg_id = ANY(%s)", ([a["meeting_id"] for a in rows],)).fetchall())
        page += 1
        if not data.get("next") or (dates and max(dates.values()) < floor):
            return n


def meeting_attendance(conn, todo) -> int:
    n = 0
    for mid, url in todo:
        url = url or f"{API}/committee-meeting/{mid}/attendance/"
        while url:
            data = _page(url.replace("http://", "https://"))
            for a in data.get("results", []):
                n += load_attendance(conn, a)
            url = data.get("next")
        conn.commit()
    return n


def reconcile(conn) -> tuple[int, list[tuple[int, str]]]:
    """Meetings added with old dates (or missed): compare each committee's meeting count and read only those whose count moved."""
    n, todo = 0, []
    seen = dict(conn.execute("SELECT committee_id, api_count FROM za.pmg_counts").fetchall())
    for (cid,) in conn.execute("SELECT pmg_id FROM za.committees ORDER BY 1").fetchall():
        flt = {"filter[committee_id]": cid}
        data = _page("committee-meeting", page=0, **flt)
        total = data.get("count") or 0
        have = {r[0] for r in conn.execute("SELECT pmg_id FROM za.meetings WHERE committee_id = %s", (cid,)).fetchall()}
        if total > len(have) and seen.get(cid) != total:
            page = 0
            while True:
                for m in data.get("results", []):
                    if int(m["id"]) not in have:
                        n += load_meeting(conn, m)
                        todo.append((int(m["id"]), m.get("attendance_url")))
                page += 1
                if not data.get("next"):
                    break
                data = _page("committee-meeting", page=page, **flt)
        conn.execute("INSERT INTO za.pmg_counts (committee_id, api_count) VALUES (%s,%s) ON CONFLICT (committee_id) DO UPDATE SET api_count = excluded.api_count, checked_at = now()",
                     (cid, total))
        conn.commit()
    return n, todo


def _due(conn, source: str, days: int) -> bool:
    return not conn.execute("SELECT 1 FROM za.checks WHERE source = %s AND ok AND checked_at > now() - make_interval(days => %s) + interval '6 hours'",
                            (source, days)).fetchone()


def _mark(conn, source: str, changed: int) -> None:
    conn.execute("INSERT INTO za.checks (source, ok, changed) VALUES (%s, true, %s)", (source, changed))
    conn.commit()


def update() -> int:
    """Exit code: 0 something new, 9 nothing new (failures raise)."""
    from loader import za_register
    lock = db.only_one("za_pmg")
    if lock is None:
        print("za_pmg: an update is already running")
        return 3
    conn = db.connect(autocommit=True)      # never idle in a transaction while fetching
    conn.execute("SET lock_timeout = '10s'")
    conn.execute(DDL)
    conn.execute("SET lock_timeout = 0")
    total = 0
    if _due(conn, "weekly", WEEKLY_DAYS):
        n = 0
        for name in ("committees", "members"):
            page = 0
            while True:
                data = _page(ENDPOINTS[name], page=page)
                for item in data.get("results", []):
                    n += LOADERS[name](conn, item)
                conn.commit()
                page += 1
                if not data.get("next"):
                    break
        added, todo = reconcile(conn)
        att = meeting_attendance(conn, todo)
        print(f"za_pmg weekly: {n} member/committee rows, {added} older meetings, {att} attendance rows", flush=True)
        _mark(conn, "weekly", n + added + att)
        total += n + added + att
    newest = conn.execute("SELECT max(meeting_date)::date FROM za.meetings WHERE meeting_date <= now() + interval '1 day'").fetchone()[0]
    last = conn.execute("SELECT max(checked_at)::date FROM za.checks WHERE source = 'daily' AND ok").fetchone()[0]
    floor = min(x for x in (newest, last, dt.date.today()) if x) - dt.timedelta(days=WINDOW_DAYS)
    m, todo = recent_meetings(conn, floor)
    a = recent_attendance(conn, floor) + meeting_attendance(conn, todo)
    print(f"za_pmg: meetings back to {floor}: {m} written, {a} attendance rows written", flush=True)
    _mark(conn, "daily", m + a)
    total += m + a
    if _due(conn, "register", 30):
        r = za_register.update(conn)
        _mark(conn, "register", r)
        total += r
    conn.close()
    lock.close()
    return 0 if total else 9


def status() -> None:
    conn = db.connect()
    try:
        for t in ("parties", "members", "committees", "committee_members", "meetings", "attendance"):
            print(t, conn.execute(f"SELECT count(*) FROM za.{t}").fetchone()[0])
        print(conn.execute("SELECT endpoint, next_page, total, done FROM za.pmg_progress ORDER BY endpoint").fetchall())
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        print("not created yet:", str(e)[:80])


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["run", "status", "update"])
    ap.add_argument("--only", default="members,committees,meetings,attendance")
    ap.add_argument("--max-pages", type=int)
    a = ap.parse_args()
    if a.cmd == "run":
        run([x for x in a.only.split(",") if x in ENDPOINTS], a.max_pages)
    elif a.cmd == "update":
        sys.exit(update())
    else:
        status()
