"""ClinicalTrials.gov: every registered clinical study, from the National Library of Medicine's official API v2
(https://clinicaltrials.gov/data-api/api), public domain (owner, 2026-12-17 data queue #6).

The API is read page by page (1,000 studies per request, selected fields only, one request a second, a fixed User-Agent) into
/bulk/clinicaltrials/pages/NNNNN.json.gz, then loaded.

Schema ct:
  studies (nct_id), locations (nct_id, facility, city, state, country), study_conditions (nct_id, ckey), conditions (ckey, name, studies),
  sponsors (key: normalized lead sponsor name; studies, results overdue, terminated), loads

Usage: .venv/bin/python -m loader.clinicaltrials [update] [--force]                 nightly: only studies updated since the last load
       .venv/bin/python -m loader.clinicaltrials download load summarize --full    first build (or a deliberate full re-read)
Refresh (owner, 2026-12-27): `update` asks /version whether the registry moved, then reads only studies whose LastUpdatePostDate is on or
after the last load's newest date (less OVERLAP days) and writes the rows that differ. Removed studies: when our count differs from the
registry's, the list of IDs (not the records) is compared, at most weekly. Exit 9: nothing new.
"""

from __future__ import annotations

import datetime as dt
import gzip
import json
import re
import sys
import time
import tarfile
import urllib.parse
from pathlib import Path

from loader import db, fetch
from loader.source import SourceDown

RAW = Path("/bulk/clinicaltrials")
PAGES = RAW / "pages"
API = "https://clinicaltrials.gov/api/v2"
FIELDS = ("NCTId|BriefTitle|OfficialTitle|OverallStatus|WhyStopped|StartDate|PrimaryCompletionDate|CompletionDate|StudyFirstPostDate|LastUpdatePostDate|"
          "ResultsFirstPostDate|StudyType|Phase|EnrollmentCount|EnrollmentType|Condition|InterventionName|InterventionType|LeadSponsorName|LeadSponsorClass|"
          "CollaboratorName|LocationFacility|LocationCity|LocationState|LocationCountry|IsFDARegulatedDrug|IsFDARegulatedDevice|HasResults|"
          "ResponsiblePartyType|ResponsiblePartyInvestigatorFullName|ResponsiblePartyInvestigatorAffiliation|OrgFullName")

DDL = """
CREATE SCHEMA IF NOT EXISTS ct;
CREATE TABLE IF NOT EXISTS ct.studies (
    nct_id text PRIMARY KEY, title text, official_title text, status text, why_stopped text, start_date date, primary_completion date, completion date,
    first_posted date, last_update date, results_posted date, study_type text, phase text, enrollment integer, enrollment_type text, conditions text[],
    interventions text[], intervention_types text[], sponsor text, sponsor_class text, sponsor_norm text, collaborators text[], org text, fda_drug boolean,
    fda_device boolean, has_results boolean, n_locations integer, countries text[], pi_name text, pi_affiliation text, results_overdue boolean);
CREATE INDEX IF NOT EXISTS ct_st_sponsor ON ct.studies (sponsor_norm);
CREATE INDEX IF NOT EXISTS ct_st_title ON ct.studies (upper(title) text_pattern_ops);
CREATE INDEX IF NOT EXISTS ct_st_enroll ON ct.studies (enrollment DESC NULLS LAST);
CREATE TABLE IF NOT EXISTS ct.locations (nct_id text NOT NULL, facility text, city text, state text, country text);
CREATE INDEX IF NOT EXISTS ct_loc_nct ON ct.locations (nct_id);
CREATE TABLE IF NOT EXISTS ct.study_conditions (nct_id text NOT NULL, ckey text NOT NULL);
CREATE INDEX IF NOT EXISTS ct_sc_key ON ct.study_conditions (ckey);
CREATE INDEX IF NOT EXISTS ct_sc_nct ON ct.study_conditions (nct_id);
CREATE TABLE IF NOT EXISTS ct.conditions (ckey text PRIMARY KEY, name text, studies integer);
CREATE TABLE IF NOT EXISTS ct.sponsors (
    key text PRIMARY KEY, name text, class text, studies integer, phase3 integer, with_results integer, results_overdue integer, terminated integer,
    first_posted date, last_update date, total_enrollment bigint);
CREATE INDEX IF NOT EXISTS ct_sp_k ON ct.sponsors (key text_pattern_ops);
CREATE TABLE IF NOT EXISTS ct.loads (name text PRIMARY KEY, rows integer, source_date text, loaded timestamptz);
"""
OVERLAP = 3             # days re-read before the newest update date held
RECONCILE_DAYS = 7      # at most this often: compare ID lists when our count differs from the registry's

TERMINATED = ("TERMINATED", "WITHDRAWN", "SUSPENDED")
STATUS = {"NOT_YET_RECRUITING": "Not yet recruiting", "RECRUITING": "Recruiting", "ENROLLING_BY_INVITATION": "Enrolling by invitation",
          "ACTIVE_NOT_RECRUITING": "Active, not recruiting", "COMPLETED": "Completed", "SUSPENDED": "Suspended", "TERMINATED": "Terminated",
          "WITHDRAWN": "Withdrawn", "UNKNOWN": "Unknown status", "AVAILABLE": "Available", "NO_LONGER_AVAILABLE": "No longer available",
          "TEMPORARILY_NOT_AVAILABLE": "Temporarily not available", "APPROVED_FOR_MARKETING": "Approved for marketing", "WITHHELD": "Withheld"}


def _s(v, n=300):
    v = (v or "").strip() if isinstance(v, str) or v is None else str(v).strip()
    return v[:n] or None


def _d(struct):
    v = (struct or {}).get("date") if isinstance(struct, dict) else None
    if not v:
        return None
    m = re.fullmatch(r"(\d{4})-(\d\d)(?:-(\d\d))?", v)
    if not m:
        return None
    try:
        return dt.date(int(m[1]), int(m[2]), int(m[3] or 1))
    except ValueError:
        return None


def org_norm(name):
    from loader.recalls import core
    c = core(name or "")
    return c[:200] if c and len(c) >= 3 else None


def ckey(c: str) -> str | None:
    c = re.sub(r"\s+", " ", (c or "").strip().lower())
    return c[:120] if len(c) >= 2 else None


def _get(url, timeout=120) -> bytes:
    r = fetch.get(url, timeout=timeout, crawl=False)   # the documented public API v2: robots.txt does not apply
    r.raise_for_status()
    return r.content


def remote_size() -> int:
    return int(json.loads(_get(API + "/stats/size", 60))["totalStudies"])


def _restore_pages(status) -> dict:
    """--from-archive: bring the archived pages bundle back and unpack it into PAGES; no request to clinicaltrials.gov."""
    from loader import rawarchive
    tar = RAW / "pages.tar"
    rawarchive.restore("clinicaltrials", tar, name="pages.tar", date=fetch.FROM_ARCHIVE, status=status)
    for f in PAGES.glob("*.json.gz"):
        f.unlink()
    with tarfile.open(tar) as tf:
        tf.extractall(PAGES, filter="data")
    tar.unlink()
    status(f"clinicaltrials: restored {len(list(PAGES.glob('*.json.gz')))} pages from the raw archive")
    return {"studies": "archive"}


def download(status=print, force=False) -> dict:
    RAW.mkdir(parents=True, exist_ok=True)
    PAGES.mkdir(exist_ok=True)
    if fetch.FROM_ARCHIVE:
        return _restore_pages(status)
    meta = RAW / "total.txt"
    total = remote_size()
    info = json.loads(_get(API + "/version", 60))
    stamp = f"{total}|{info.get('dataTimestamp', '')}"
    if not force and meta.exists() and meta.read_text() == stamp and any(PAGES.glob("*.json.gz")):
        return {}
    tmp = RAW / "pages_new"
    if tmp.exists():
        for f in tmp.glob("*"):
            f.unlink()
    tmp.mkdir(exist_ok=True)
    token, n, got = None, 0, 0
    while True:
        q = {"fields": FIELDS, "pageSize": "1000"}
        if token:
            q["pageToken"] = token
        for attempt in range(6):
            try:
                d = json.loads(_get(API + "/studies?" + urllib.parse.urlencode(q), 180))
                break
            except Exception as e:  # noqa: BLE001
                status(f"clinicaltrials: page {n} retry {attempt}: {e}")
                time.sleep(10 * (attempt + 1))
        else:
            raise RuntimeError(f"clinicaltrials: page {n} failed")
        n += 1
        got += len(d["studies"])
        with gzip.open(tmp / f"{n:05d}.json.gz", "wt", encoding="utf-8") as f:
            json.dump(d["studies"], f)
        token = d.get("nextPageToken")
        if not token:
            break
        time.sleep(1.0)
    for f in PAGES.glob("*.json.gz"):
        f.unlink()
    for f in tmp.glob("*.json.gz"):
        f.rename(PAGES / f.name)
    tmp.rmdir()
    meta.write_text(stamp)
    fetch.archive_dir("clinicaltrials", PAGES, status=status)
    status(f"clinicaltrials: {got:,} studies in {n} pages ({stamp})")
    return {"studies": stamp}


def study_rows(s, today=None):
    """(study row, location rows, condition keys) from one API study."""
    today = today or dt.date.today()
    p = s.get("protocolSection") or {}
    ident, st = p.get("identificationModule") or {}, p.get("statusModule") or {}
    nct = _s(ident.get("nctId"), 12)
    if not nct:
        return None
    sp = (p.get("sponsorCollaboratorsModule") or {})
    lead = sp.get("leadSponsor") or {}
    rp = sp.get("responsibleParty") or {}
    ov = p.get("oversightModule") or {}
    ds = p.get("designModule") or {}
    ei = ds.get("enrollmentInfo") or {}
    iv = (p.get("armsInterventionsModule") or {}).get("interventions") or []
    locs = (p.get("contactsLocationsModule") or {}).get("locations") or []
    conds = [c for c in ((p.get("conditionsModule") or {}).get("conditions") or []) if isinstance(c, str)]
    status = _s(st.get("overallStatus"), 40)
    completion, comp_p = _d(st.get("completionDateStruct")), _d(st.get("primaryCompletionDateStruct"))
    results = _d(st.get("resultsFirstPostDateStruct"))
    has = bool(s.get("hasResults"))
    fda = bool(ov.get("isFdaRegulatedDrug") or ov.get("isFdaRegulatedDevice"))
    done = completion or comp_p
    overdue = bool(fda and ds.get("studyType") == "INTERVENTIONAL" and status == "COMPLETED" and done and (today - done).days > 365 and not has)
    sponsor = _s(lead.get("name"), 300)
    row = (nct, _s(ident.get("briefTitle"), 600), _s(ident.get("officialTitle"), 1000), status, _s(st.get("whyStopped"), 600), _d(st.get("startDateStruct")),
           comp_p, completion, _d(st.get("studyFirstPostDateStruct")), _d(st.get("lastUpdatePostDateStruct")), results, _s(ds.get("studyType"), 30),
           ", ".join(ds.get("phases") or []) or None, ei.get("count") if isinstance(ei.get("count"), int) else None, _s(ei.get("type"), 12),
           [c[:200] for c in conds][:40] or None, [str(i.get("name"))[:200] for i in iv if i.get("name")][:40] or None,
           sorted({str(i.get("type")) for i in iv if i.get("type")}) or None, sponsor, _s(lead.get("class"), 20), org_norm(sponsor),
           [c.get("name")[:200] for c in (sp.get("collaborators") or []) if c.get("name")][:40] or None,
           _s((ident.get("organization") or {}).get("fullName"), 300), ov.get("isFdaRegulatedDrug"), ov.get("isFdaRegulatedDevice"), has, len(locs),
           sorted({l.get("country") for l in locs if l.get("country")}) or None, _s(rp.get("investigatorFullName"), 200),
           _s(rp.get("investigatorAffiliation"), 300), overdue)
    lrows = [(nct, _s(l.get("facility"), 300), _s(l.get("city"), 100), _s(l.get("state"), 60), _s(l.get("country"), 80)) for l in locs[:400]]
    keys = sorted({k for k in (ckey(c) for c in conds) if k})
    return row, lrows, keys


ST_COLS = ("nct_id,title,official_title,status,why_stopped,start_date,primary_completion,completion,first_posted,last_update,results_posted,study_type,phase,"
           "enrollment,enrollment_type,conditions,interventions,intervention_types,sponsor,sponsor_class,sponsor_norm,collaborators,org,fda_drug,fda_device,"
           "has_results,n_locations,countries,pi_name,pi_affiliation,results_overdue")


def _mark(conn, name, rows):
    f = RAW / "total.txt"
    conn.execute("""INSERT INTO ct.loads (name, rows, source_date, loaded) VALUES (%s, %s, %s, now())
                    ON CONFLICT (name) DO UPDATE SET rows = excluded.rows, source_date = excluded.source_date, loaded = now()""",
                 (name, rows, f.read_text() if f.exists() else None))


def refuse_old_pages(conn) -> None:
    """Never load pages older than what the database already holds (the two servers keep their own files)."""
    held = conn.execute("SELECT source_date FROM ct.loads WHERE name = 'studies'").fetchone()
    f = RAW / "total.txt"
    have = f.read_text().split("|")[-1] if f.exists() else ""
    if held and held[0] and not fetch.FROM_ARCHIVE and have < held[0].split("|")[-1]:
        raise RuntimeError(f"clinicaltrials: the pages here are from {have or 'an unknown date'}, the database holds {held[0]}: run download first")


def load(status=print) -> None:
    with db.connect() as conn:
        conn.execute("SET lock_timeout = '10s'")
        conn.execute(DDL)
        conn.execute("SET statement_timeout = 0")
        refuse_old_pages(conn)
        conn.commit()
        for t in ("studies", "locations", "study_conditions"):
            conn.execute(f"DROP TABLE IF EXISTS ct.{t}_new")
            conn.execute(f"CREATE TABLE ct.{t}_new (LIKE ct.{t} INCLUDING DEFAULTS)")
        conn.commit()
        seen, n_s, n_l, n_c = set(), 0, 0, 0
        today = dt.date.today()
        c1, c2, c3 = db.connect(), db.connect(), db.connect()   # one COPY per connection
        try:
            with c1.cursor() as cs, c2.cursor() as cl, c3.cursor() as cc, \
                    cs.copy(f"COPY ct.studies_new ({ST_COLS}) FROM STDIN") as ws, \
                    cl.copy("COPY ct.locations_new (nct_id,facility,city,state,country) FROM STDIN") as wl, \
                    cc.copy("COPY ct.study_conditions_new (nct_id,ckey) FROM STDIN") as wc:
                for f in sorted(PAGES.glob("*.json.gz")):
                    with gzip.open(f, "rt", encoding="utf-8") as fh:
                        for s in json.load(fh):
                            x = study_rows(s, today)
                            if not x or x[0][0] in seen:
                                continue
                            seen.add(x[0][0])
                            ws.write_row(x[0])
                            n_s += 1
                            for r in x[1]:
                                wl.write_row(r)
                                n_l += 1
                            for k in x[2]:
                                wc.write_row((x[0][0], k))
                                n_c += 1
            c1.commit(); c2.commit(); c3.commit()
        finally:
            c1.close(); c2.close(); c3.close()
        status(f"clinicaltrials: studies {n_s:,}, locations {n_l:,}, condition links {n_c:,}")
        _mark(conn, "studies", n_s)
        conn.commit()
        db.merge_table(conn, "ct.studies", "nct_id")
        for t in ("locations", "study_conditions"):      # no key: replaced in one transaction, readers are never blocked
            conn.execute(f"DELETE FROM ct.{t}")
            conn.execute(f"INSERT INTO ct.{t} SELECT * FROM ct.{t}_new")
            conn.execute(f"DROP TABLE ct.{t}_new")
        conn.commit()


SPONSORS_SQL = """
    SELECT sponsor_norm AS key, (array_agg(sponsor ORDER BY length(sponsor), sponsor))[1] AS name, mode() WITHIN GROUP (ORDER BY sponsor_class) AS class,
           count(*)::int AS studies, count(*) FILTER (WHERE phase LIKE '%PHASE3%')::int AS phase3, count(*) FILTER (WHERE has_results)::int AS with_results,
           count(*) FILTER (WHERE results_overdue)::int AS results_overdue, count(*) FILTER (WHERE status IN ('TERMINATED', 'WITHDRAWN', 'SUSPENDED'))::int AS terminated,
           min(first_posted) AS first_posted, max(last_update) AS last_update, coalesce(sum(enrollment), 0)::bigint AS total_enrollment
    FROM ct.studies WHERE sponsor_norm IS NOT NULL {only} GROUP BY sponsor_norm"""
CONDITIONS_SQL = """
    SELECT sc.ckey, (array_agg(c ORDER BY length(c), c))[1] AS name, count(*)::int AS studies
    FROM ct.study_conditions sc JOIN ct.studies s ON s.nct_id = sc.nct_id, LATERAL unnest(s.conditions) c
    WHERE lower(regexp_replace(trim(c), '\\s+', ' ', 'g')) = sc.ckey {only} GROUP BY sc.ckey"""


def summarize(status=print) -> None:
    """Every sponsor and condition, written as differences (db.merge_table)."""
    with db.connect() as conn:
        conn.execute("SET lock_timeout = '10s'")
        conn.execute(DDL)
        conn.execute("SET statement_timeout = 0")
        for t, key, sql in (("sponsors", "key", SPONSORS_SQL), ("conditions", "ckey", CONDITIONS_SQL)):
            conn.execute(f"DROP TABLE IF EXISTS ct.{t}_new")
            conn.execute(f"CREATE TABLE ct.{t}_new AS " + sql.format(only=""))
            conn.commit()
            db.merge_table(conn, f"ct.{t}", key)
            conn.commit()
        n = conn.execute("SELECT count(*) FROM ct.sponsors").fetchone()[0]
        m = conn.execute("SELECT count(*) FROM ct.conditions").fetchone()[0]
    status(f"clinicaltrials: {n:,} sponsors, {m:,} conditions")


# ---------------------------------------------------------------- nightly: only what changed
def _pages(params: dict):
    """Every study of one filtered API query, a page at a time."""
    token = None
    while True:
        q = {**params, "pageSize": "1000", **({"pageToken": token} if token else {})}
        d = json.loads(_get(API + "/studies?" + urllib.parse.urlencode(q), 180))
        yield from d["studies"]
        token = d.get("nextPageToken")
        if not token:
            return


def fetch_since(since: dt.date) -> list:
    return list(_pages({"fields": FIELDS, "filter.advanced": f"AREA[LastUpdatePostDate]RANGE[{since.isoformat()},MAX]"}))


def fetch_ids(ids: list) -> list:
    out = []
    for i in range(0, len(ids), 500):
        out += _pages({"fields": FIELDS, "filter.ids": ",".join(ids[i:i + 500])})
    return out


def all_ids() -> set:
    return {s["protocolSection"]["identificationModule"]["nctId"] for s in _pages({"fields": "NCTId"})}


def apply(conn, studies: list, gone=(), today=None) -> dict:
    """Write one batch into ct.studies, ct.locations, ct.study_conditions and the two summaries, only where they differ, in the
    caller's transaction. gone: IDs the registry no longer has. Returns counts."""
    today = today or dt.date.today()
    conn.execute("CREATE TEMP TABLE t_st (LIKE ct.studies) ON COMMIT DROP")
    conn.execute("CREATE TEMP TABLE t_loc (LIKE ct.locations) ON COMMIT DROP")
    conn.execute("CREATE TEMP TABLE t_sc (LIKE ct.study_conditions) ON COMMIT DROP")
    rows = {}
    for x in (study_rows(s, today) for s in studies):
        if x:
            rows[x[0][0]] = x
    with conn.cursor() as cur:
        db.copy_rows(cur, "t_st", ST_COLS.split(","), (x[0] for x in rows.values()))
        db.copy_rows(cur, "t_loc", ["nct_id", "facility", "city", "state", "country"], (r for x in rows.values() for r in x[1]))
        db.copy_rows(cur, "t_sc", ["nct_id", "ckey"], ((n, k) for n, x in rows.items() for k in x[2]))
    for t in ("t_st", "t_loc", "t_sc"):
        conn.execute(f"ANALYZE {t}")
    differs = " UNION ".join(
        f"""SELECT nct_id FROM ((SELECT * FROM {tmp} EXCEPT ALL SELECT * FROM ct.{t} WHERE nct_id = ANY(%(ids)s))
            UNION ALL (SELECT * FROM ct.{t} WHERE nct_id = ANY(%(ids)s) EXCEPT ALL SELECT * FROM {tmp})) x_{tmp}"""
        for tmp, t in (("t_st", "studies"), ("t_loc", "locations"), ("t_sc", "study_conditions")))
    conn.execute("CREATE TEMP TABLE t_changed (nct_id text PRIMARY KEY) ON COMMIT DROP")
    conn.execute(f"INSERT INTO t_changed {differs}", {"ids": list(rows)})
    added = conn.execute("SELECT count(*) FROM t_changed c WHERE NOT EXISTS (SELECT 1 FROM ct.studies s WHERE s.nct_id = c.nct_id)").fetchone()[0]
    changed = conn.execute("SELECT count(*) FROM t_changed").fetchone()[0] - added
    gone = list(gone)
    if gone:
        conn.execute("INSERT INTO t_changed SELECT unnest(%s::text[]) ON CONFLICT DO NOTHING", (gone,))
    ids = [r[0] for r in conn.execute("SELECT nct_id FROM t_changed").fetchall()]
    skeys, ckeys, deleted = set(), set(), 0
    if ids:
        skeys |= {r[0] for r in conn.execute("""SELECT sponsor_norm FROM ct.studies WHERE nct_id = ANY(%(i)s) AND sponsor_norm IS NOT NULL
                                                UNION SELECT sponsor_norm FROM t_st WHERE nct_id = ANY(%(i)s) AND sponsor_norm IS NOT NULL""", {"i": ids}).fetchall()}
        ckeys |= {r[0] for r in conn.execute("""SELECT ckey FROM ct.study_conditions WHERE nct_id = ANY(%(i)s)
                                                UNION SELECT ckey FROM t_sc WHERE nct_id = ANY(%(i)s)""", {"i": ids}).fetchall()}
        for t in ("locations", "study_conditions"):
            conn.execute(f"DELETE FROM ct.{t} WHERE nct_id = ANY(%s)", (ids,))
        conn.execute("INSERT INTO ct.locations SELECT * FROM t_loc WHERE nct_id = ANY(%s)", (ids,))
        conn.execute("INSERT INTO ct.study_conditions SELECT * FROM t_sc WHERE nct_id = ANY(%s)", (ids,))
        cols = ST_COLS.split(",")
        conn.execute(f"""INSERT INTO ct.studies ({ST_COLS}) SELECT {ST_COLS} FROM t_st WHERE nct_id = ANY(%s)
                         ON CONFLICT (nct_id) DO UPDATE SET {", ".join(f"{c} = excluded.{c}" for c in cols[1:])}""", (ids,))
        if gone:
            deleted = conn.execute("DELETE FROM ct.studies WHERE nct_id = ANY(%s)", (gone,)).rowcount
    # "results overdue" turns true with the calendar, without any change at the registry
    aged = conn.execute("""UPDATE ct.studies SET results_overdue = true WHERE results_overdue IS NOT TRUE AND has_results IS NOT TRUE
                           AND (fda_drug OR fda_device) AND study_type = 'INTERVENTIONAL' AND status = 'COMPLETED'
                           AND coalesce(completion, primary_completion) < %s::date - 365 RETURNING sponsor_norm""", (today,)).fetchall()
    skeys |= {r[0] for r in aged if r[0]}
    for t, key, sql, keys, col in (("sponsors", "key", SPONSORS_SQL, skeys, "sponsor_norm"), ("conditions", "ckey", CONDITIONS_SQL, ckeys, "sc.ckey")):
        if not keys:
            continue
        keys = list(keys)
        conn.execute(f"CREATE TEMP TABLE t_{t} ON COMMIT DROP AS " + sql.format(only=f"AND {col} = ANY(%(keys)s)").replace("LIKE '%PHASE3%'", "LIKE '%%PHASE3%%'"),
                     {"keys": keys})
        cols = [d.name for d in conn.execute(f"SELECT * FROM t_{t} LIMIT 0").description]
        conn.execute(f"DELETE FROM ct.{t} x WHERE {key} = ANY(%s) AND NOT EXISTS (SELECT 1 FROM t_{t} n WHERE n.{key} = x.{key})", (keys,))
        conn.execute(f"""INSERT INTO ct.{t} AS x ({", ".join(cols)}) SELECT {", ".join(cols)} FROM t_{t}
                         ON CONFLICT ({key}) DO UPDATE SET {", ".join(f"{c} = excluded.{c}" for c in cols[1:])}
                         WHERE ({", ".join("x." + c for c in cols[1:])}) IS DISTINCT FROM ({", ".join("excluded." + c for c in cols[1:])})""")
    return {"added": added, "changed": changed, "deleted": deleted, "aged": len(aged)}


def _archive_delta(studies: list, status=print) -> None:
    if studies:
        fetch.archive_bytes("clinicaltrials", f"delta-{dt.date.today().isoformat()}.json.gz",
                            gzip.compress(json.dumps(studies).encode(), mtime=0), url=API + "/studies", status=status)


def update(status=print, force=False) -> int:
    """The nightly command. 0: rows written, 9: nothing new."""
    lock = db.only_one("clinicaltrials")
    if lock is None:
        status("clinicaltrials: another loader is running")
        return 3
    try:
        with db.connect() as conn:
            conn.execute("SET lock_timeout = '10s'")
            conn.execute(DDL)
            conn.commit()
            conn.execute("SET statement_timeout = '15min'")
            conn.commit()
            conn.autocommit = True          # nothing stays open while the registry is read; the writes are one transaction below
            marks = {r[0]: r for r in conn.execute("SELECT name, rows, source_date, loaded FROM ct.loads").fetchall()}
            stamp = json.loads(_get(API + "/version", 60)).get("dataTimestamp", "")
            total = remote_size()
            held = marks.get("studies")
            if not force and held and held[2] == f"{total}|{stamp}" and "check" in marks:
                out = {"added": 0, "changed": 0, "deleted": 0}
                studies, gone, n = [], [], held[1]
                status(f"clinicaltrials: registry unchanged since {stamp}")
                with conn.transaction():
                    out = apply(conn, [], ())          # only the calendar-driven "results overdue"
            else:
                newest = conn.execute("SELECT max(last_update) FROM ct.studies").fetchone()[0]
                if newest is None:
                    raise RuntimeError("ct.studies is empty: run download load summarize --full first")
                # the mark of the last COMPLETE run, so a failed run is read again
                mark = dt.date.fromisoformat(marks["check"][2]) if "check" in marks else newest
                studies = fetch_since(mark - dt.timedelta(days=OVERLAP))
                status(f"clinicaltrials: {len(studies):,} studies updated since {mark - dt.timedelta(days=OVERLAP)}")
                got = {s["protocolSection"]["identificationModule"]["nctId"] for s in studies}
                have = {r[0] for r in conn.execute("SELECT nct_id FROM ct.studies").fetchall()}
                gone, last, checked = [], marks.get("reconcile"), False
                if len(have | got) != total and (not last or dt.datetime.now(dt.timezone.utc) - last[3] > dt.timedelta(days=RECONCILE_DAYS)):
                    ids = all_ids()
                    if len(ids) < total * 0.999:
                        raise SourceDown(f"clinicaltrials: ID list short ({len(ids):,} of {total:,}), nothing removed")
                    gone = sorted(have - ids - got)
                    if len(gone) > max(500, total // 100):
                        raise RuntimeError(f"clinicaltrials: {len(gone):,} studies would be removed, stopping")
                    missing = sorted(ids - have - got)
                    status(f"clinicaltrials: ID check: {len(missing):,} missing here, {len(gone):,} gone from the registry")
                    studies += fetch_ids(missing)
                    checked = True
                with conn.transaction():
                    out = apply(conn, studies, gone)
                    n = conn.execute("SELECT count(*) FROM ct.studies").fetchone()[0]
                    newest = conn.execute("SELECT max(last_update) FROM ct.studies").fetchone()[0]
                    conn.execute("""INSERT INTO ct.loads VALUES ('check', %s, %s, now()) ON CONFLICT (name)
                                    DO UPDATE SET rows = excluded.rows, source_date = excluded.source_date, loaded = now()""", (len(studies), newest.isoformat()))
                    if checked:
                        conn.execute("""INSERT INTO ct.loads VALUES ('reconcile', %s, %s, now()) ON CONFLICT (name)
                                        DO UPDATE SET rows = excluded.rows, source_date = excluded.source_date, loaded = now()""", (len(gone), stamp))
            wrote = sum(out.values())
            # 'studies': what is held and, in source_date, "count|registry data time" (app/freshness reads it); loaded moves on each good run
            conn.execute("""INSERT INTO ct.loads VALUES ('studies', %s, %s, now()) ON CONFLICT (name)
                            DO UPDATE SET rows = excluded.rows, source_date = excluded.source_date, loaded = now()""", (n, f"{total}|{stamp}"))
        _archive_delta(studies if wrote else [], status)
        status(f"clinicaltrials: added {out['added']:,}, changed {out['changed']:,}, removed {out['deleted']:,}, newly overdue {out.get('aged', 0):,}")
        return 0 if wrote else 9
    finally:
        lock.close()


def _built() -> bool:
    with db.connect() as conn:
        return bool(conn.execute("SELECT to_regclass('ct.studies') IS NOT NULL").fetchone()[0]
                    and conn.execute("SELECT EXISTS (SELECT 1 FROM ct.studies)").fetchone()[0])


def main(argv=None) -> None:
    args = list(argv if argv is not None else sys.argv[1:])
    full = "--full" in args or bool(fetch.FROM_ARCHIVE)
    # once built, only the changes are read (the old "download load summarize --if-changed" line does the same)
    if not full and (not args or "update" in args or "download" in args or "load" in args) and _built():
        rc = update(force="--force" in args)
        if rc:
            sys.exit(rc)
        return
    args = [a for a in args if a != "update"]
    if not {"download", "load", "summarize"} & set(args):
        args += ["download", "load", "summarize"]
    if "download" in args:
        got = download(force="--force" in args)
        if "--if-changed" in args and not got:
            print("clinicaltrials: registry unchanged")
            sys.exit(9)          # nothing new: not a failure (scripts/nightly.sh)
    if "load" in args:
        load()
    if "summarize" in args:
        summarize()


if __name__ == "__main__":
    main()
