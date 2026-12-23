"""ClinicalTrials.gov: every registered clinical study, from the National Library of Medicine's official API v2
(https://clinicaltrials.gov/data-api/api), public domain (owner, 2026-12-17 data queue #6).

The API is read page by page (1,000 studies per request, selected fields only, one request a second, a fixed User-Agent) into
/bulk/clinicaltrials/pages/NNNNN.json.gz, then loaded.

Schema ct:
  studies (nct_id), locations (nct_id, facility, city, state, country), study_conditions (nct_id, ckey), conditions (ckey, name, studies),
  sponsors (key: normalized lead sponsor name; studies, results overdue, terminated), loads

Usage: .venv/bin/python -m loader.clinicaltrials [download] [load] [summarize] [--if-changed]
Refresh: the registry changes daily; the nightly job re-reads it every Sunday (about 10 minutes) when the total study count or the newest
update date moved.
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


def load(status=print) -> None:
    with db.connect() as conn:
        conn.execute(DDL)
        conn.execute("SET statement_timeout = 0")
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
        for t in ("studies", "locations", "study_conditions"):
            db.swap_table(conn, f"ct.{t}")
        conn.commit()


def summarize(status=print) -> None:
    with db.connect() as conn:
        conn.execute(DDL)
        conn.execute("SET statement_timeout = 0")
        for t, sql in (
            ("sponsors", """
                SELECT sponsor_norm AS key, (array_agg(sponsor ORDER BY length(sponsor)))[1] AS name, mode() WITHIN GROUP (ORDER BY sponsor_class) AS class,
                       count(*)::int AS studies, count(*) FILTER (WHERE phase LIKE '%PHASE3%')::int AS phase3, count(*) FILTER (WHERE has_results)::int AS with_results,
                       count(*) FILTER (WHERE results_overdue)::int AS results_overdue, count(*) FILTER (WHERE status IN ('TERMINATED', 'WITHDRAWN', 'SUSPENDED'))::int AS terminated,
                       min(first_posted) AS first_posted, max(last_update) AS last_update, coalesce(sum(enrollment), 0)::bigint AS total_enrollment
                FROM ct.studies WHERE sponsor_norm IS NOT NULL GROUP BY sponsor_norm"""),
            ("conditions", """
                SELECT sc.ckey, (array_agg(c ORDER BY length(c)))[1] AS name, count(*)::int AS studies
                FROM ct.study_conditions sc JOIN ct.studies s ON s.nct_id = sc.nct_id, LATERAL unnest(s.conditions) c
                WHERE lower(regexp_replace(trim(c), '\\s+', ' ', 'g')) = sc.ckey GROUP BY sc.ckey""")):
            conn.execute(f"DROP TABLE IF EXISTS ct.{t}_new")
            conn.execute(f"CREATE TABLE ct.{t}_new AS {sql}")
            conn.commit()
            db.swap_table(conn, f"ct.{t}")
            conn.commit()
        n = conn.execute("SELECT count(*) FROM ct.sponsors").fetchone()[0]
        m = conn.execute("SELECT count(*) FROM ct.conditions").fetchone()[0]
    status(f"clinicaltrials: {n:,} sponsors, {m:,} conditions")


def main(argv=None) -> None:
    args = list(argv if argv is not None else sys.argv[1:]) or ["download", "load", "summarize"]
    if "download" in args:
        got = download(force="--force" in args)
        if "--if-changed" in args and not got:
            print("clinicaltrials: registry unchanged")
            sys.exit(3)          # nothing new: not a failure (scripts/nightly.sh)
    if "load" in args:
        load()
    if "summarize" in args:
        summarize()


if __name__ == "__main__":
    main()
