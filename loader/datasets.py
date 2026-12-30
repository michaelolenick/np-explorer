"""The update register: every dataset FURP holds, where it comes from, how often the source updates, the job that keeps it current, and when that
job last succeeded (owner, 2026-12-27: "keep every FURP dataset up to date with small incremental updates").

A job's success is recorded by the job runner itself (scripts/nightly.sh src, scripts/offhours.py step), not inferred from its log: exit 0 = new
data loaded, 9 = checked, nothing new, 75 = the source is down and nothing changed (loader/source.py), anything else = failed. A dataset is overdue when its last success is older than its schedule allows, or when
its newest record is older than the source's own pace allows (patents once sat two months behind a job that "succeeded" every week).
app/report.py names every overdue dataset in the 8:11 report; scripts/stale_watch.py emails about old records.

  python -m loader.datasets                       the whole register, as a table
  python -m loader.datasets overdue               only what is late
  python -m loader.datasets record NAME RC [WHY]  what the job runner calls (NP_RETRY=1: a retry, not another night)
  python -m loader.datasets down                  the steps whose source is down and is to be tried again now
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sys
from typing import NamedTuple

from loader import db, source

DDL = """CREATE TABLE IF NOT EXISTS dataset_updates (step text PRIMARY KEY, checked timestamptz, changed timestamptz, failed timestamptz, error text, fails int NOT NULL DEFAULT 0);
ALTER TABLE dataset_updates ADD COLUMN IF NOT EXISTS down_since timestamptz, ADD COLUMN IF NOT EXISTS down_at timestamptz,
    ADD COLUMN IF NOT EXISTS down_tried timestamptz, ADD COLUMN IF NOT EXISTS downs int NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS outs jsonb NOT NULL DEFAULT '{}'"""     # outs: {source: {since, texted}}, each source of a load by itself
RETRY_HOURS = 12                                  # a source that is down is tried again this often, until it answers (owner, 2026-12-30)
TEXT_DAYS = 3                                     # the owner is texted about one source, once, when it has been down longer than this
NO_RETRY = {"fsis recalls"}                       # one request a night, agreed with FSIS
DAILY, WEEKLY, MONTHLY = 2, 9, 35                 # days since the last success before it is late


class Dataset(NamedTuple):
    name: str
    source: str
    updates: str                                  # how often the source itself updates
    how: str                                      # what one run pulls
    step: str | None                              # the job runner's name for it, or None with sql
    days: int = DAILY
    sql: str | None = None                        # the last success, for jobs that keep their own record
    newest: str | None = None                     # the newest record's date
    newest_days: int = 0


D = Dataset
# Alaska turns programs away: this is what the 8:11 report tells the owner to do when a file is over five weeks old.
BY_HAND = " (download {} in a browser from https://www.commerce.alaska.gov/cbp/main/dbDownload/ and tell Claude)"
DATASETS = [
    D("IRS 990 filings and organizations", "IRS e-file downloads and Business Master File", "monthly, irregular", "new zip files only", "irs nightly"),
    D("IRS exempt status, 990-N, revocations", "IRS Tax Exempt Organization Search files", "monthly", "files the IRS republished", "irs status"),
    D("Patents", "USPTO weekly grant files", "weekly (Tuesday)", "new weekly files", "uspto daily", newest="SELECT max(granted) FROM pat_patents", newest_days=14),
    D("Patent assignments", "USPTO daily assignment files", "daily", "new daily files", "uspto daily", newest="SELECT max(src_date) FROM pat_assignments", newest_days=10),
    D("Trademarks and assignments", "USPTO daily trademark files", "daily", "new daily files", "uspto daily", newest="SELECT max(src_date) FROM tm_marks", newest_days=6),
    D("Insider trades (Forms 3, 4, 5)", "SEC EDGAR daily index", "daily", "new filing days", "sec daily", newest="SELECT max(filing_date) FROM sec_insider_filings", newest_days=10),
    D("Form D offerings", "SEC EDGAR daily index", "daily", "new filing days", "sec daily", newest="SELECT max(filing_date) FROM sec_formd", newest_days=10),
    D("Executive pay and quarterly SEC sets", "SEC structured data", "quarterly", "new quarters", "sec refresh", WEEKLY),
    D("IPO registrations (S-1, F-1)", "SEC EDGAR index", "daily", "the current quarter's index", "s1 daily", newest="SELECT max(filed) FROM ipo_filings", newest_days=12),
    D("IPO terms and underwriters", "SEC EDGAR prospectuses", "daily", "registrants not read yet", "s1 terms"),
    D("SEC company list", "SEC submissions.zip", "daily", "whole file, weekly", "sec filers", WEEKLY),
    D("Major companies", "SEC EDGAR", "daily", "companies with a new filing", "major companies"),
    D("Exhibit 21 subsidiaries", "SEC EDGAR 10-K exhibits", "daily", "companies with a newer 10-K", "ex21"),
    D("Share buybacks", "SEC filings", "daily", "new filings", "buybacks"),
    D("Selling stockholders", "SEC resale registrations", "daily", "new filings", "sellers"),
    D("Investment advisers (Form ADV)", "SEC IAPD feeds", "daily", "new filing files", "form adv", newest="SELECT max(feed_date) FROM iapd_firms", newest_days=5),
    D("Broker-dealers and registrations", "SEC monthly lists", "monthly", "new monthly files", "registrations"),
    D("Campaign finance", "FEC bulk files", "weekly", "only the rows that differ", None, sql="SELECT max(at) FROM offhours_done WHERE key = 'fec-checked'"),
    D("Lobbying", "Senate LDA API", "daily", "filings posted since the last run", None, sql="SELECT max(at) FROM offhours_done WHERE key = 'lobbying-parsed'",
      newest="SELECT max(dt_posted) FROM lda_filings", newest_days=10),
    D("Federal awards", "USAspending monthly change files", "monthly", "new change files", "federal awards"),
    D("Federal subawards", "USAspending", "monthly", "recent months", "usasub", WEEKLY, newest="SELECT max(action_date) FROM usasub.awards WHERE action_date <= current_date + 1", newest_days=21),
    D("Federal contractors (SAM)", "SAM.gov extracts", "monthly", "new extract", "sam", newest="SELECT max(updated) FROM sam.entities", newest_days=45),
    D("Small business research (SBIR)", "sbir.gov award file", "monthly", "when the file changes", "sbir"),
    D("Foreign agents (FARA)", "Justice Department bulk files", "daily", "only the rows that differ", "fara", newest="SELECT max(registration_date) FROM fara_registrants", newest_days=35),
    D("Regulations dockets and comments", "Regulations.gov API", "daily", "dockets and comments changed since the last run", "regulations",
      newest="SELECT max(posted) FROM regs.comments WHERE posted <= current_date", newest_days=10),
    D("Tariff actions and rates", "Federal Register, USITC", "daily", "new notices, new rate revision", "tariff actions"),
    D("Import statistics", "Census trade API", "monthly", "new month", "tariff imports"),
    D("FERC filings", "FERC eLibrary", "daily", "new filing days", "ferc", newest="SELECT max(filed) FROM ferc.documents", newest_days=7),
    D("State utility dockets", "TX, FL, NY, CA commissions", "daily", "recent dockets", "puc", newest="SELECT max(filed) FROM puc.dockets WHERE filed <= current_date + 1", newest_days=10),
    D("EPA enforcement", "EPA ECHO", "weekly", "when the file changes", "epa"),
    D("Tap water tests (UCMR 5)", "EPA", "quarterly", "when the file changes", "ucmr"),
    D("Clinical trials", "ClinicalTrials.gov API", "daily", "studies updated since the last run", "clinicaltrials", newest="SELECT max(last_update) FROM ct.studies", newest_days=10),
    D("Medical devices", "openFDA", "weekly", "new and changed records", "fda devices", newest="SELECT max(decision_date) FROM fdadevice.clearances", newest_days=35),
    D("Drug patents (Orange Book)", "FDA", "monthly", "when the file changes", "orange book"),
    D("FDA food recalls", "openFDA", "weekly", "only the rows that differ", None, sql="SELECT max(at) FROM offhours_done WHERE key = 'recalls-checked'"),
    D("USDA food recalls", "FSIS API", "daily", "one request a night", "fsis recalls"),
    D("Vehicle complaints and recalls", "NHTSA", "daily", "only the rows that differ", "nhtsa", newest="SELECT max(received) FROM nhtsa.complaints", newest_days=10),
    D("Hospitals and nursing homes", "CMS Care Compare", "monthly", "when the files change", "cms care compare"),
    D("Drug and device company payments", "CMS Open Payments", "twice a year", "when the files change", "open payments", WEEKLY),
    D("Radio licenses", "FCC ULS", "daily", "daily change files", "fcc uls", newest="SELECT max(grant_date) FROM fcc.licenses WHERE grant_date <= current_date + 1", newest_days=14),
    D("Banks", "FDIC API", "weekly", "changed banks and branches", "fdic", newest="SELECT max(updated) FROM fdic.institutions", newest_days=14),
    D("Bank financials", "FDIC API", "quarterly", "new quarter", "fdic", newest="SELECT max(repdte) FROM fdic.financials", newest_days=170),
    D("Economic data", "FRED API", "daily", "series that changed", "fred refresh", newest="SELECT max(last_updated) FROM fred.series", newest_days=14),
    D("Employee benefit plans (Form 5500)", "Labor Department", "monthly", "when the files change", "form5500"),
    D("Public payroll", "state and city portals", "yearly", "when a file changes", "gov payroll", WEEKLY),
    D("Public pension commitments", "CalPERS, CalSTRS", "quarterly, yearly", "new reports", "pensions", MONTHLY),
    D("State business registries", "state open data portals", "daily to quarterly", "changed records", "business registry"),
    D("Alaska business registry" + BY_HAND.format("CorporationsDownload"), "Alaska Division of Corporations", "daily", "a file downloaded by hand each month", None, MONTHLY,
      sql="SELECT loaded FROM biz_runs WHERE source = 'ak'"),
    D("Alaska business licenses" + BY_HAND.format("BusinessLicenseDownload"), "Alaska Division of Corporations", "daily", "a file downloaded by hand each month", None, MONTHLY,
      sql="SELECT loaded FROM biz_runs WHERE source = 'ak_business_licenses'"),
    D("Alaska professional licenses" + BY_HAND.format("ProfessionalLicenseDownload"), "Alaska Division of Corporations", "daily", "a file downloaded by hand each month", None, MONTHLY,
      sql="SELECT loaded FROM biz_runs WHERE source = 'ak_professional_licenses'"),
    D("Minnesota registry", "Minnesota Secretary of State", "irregular", "new file", "minnesota registry"),
    D("Property records", "Maricopa, Prince William, state portals", "weekly", "changed records", "property", WEEKLY),
    D("Legal entity identifiers", "GLEIF change files", "daily", "change files", "gleif"),
    D("UK charities", "Charity Commission extract", "daily", "when the extract changes", "uk charities"),
    D("UK companies and owners", "Companies House snapshots", "daily", "companies nightly, owners weekly, only the rows that differ", "uk companies"),
    D("UK company officers", "Companies House API", "daily", "one paced fetcher, always running", "uk officers ensure"),
    D("UK marine accidents", "MAIB on GOV.UK", "weekly", "new publications", "maib"),
    D("South African Parliament", "PMG API", "daily", "new items", "south africa", WEEKLY),
    D("News mentions", "GDELT", "daily", "new days", None, sql="SELECT max(loaded) FROM gdelt.loaded_days", newest="SELECT max(day) FROM gdelt.loaded_days", newest_days=4),
    D("Press releases", "organizations' own sites", "daily", "new releases, every 6 hours", None, sql="SELECT max(last_fetch) FROM press.sources"),
    D("Police releases", "German, Austrian and Swiss police", "hourly", "new releases, every 6 hours", None, sql="SELECT max(started) FROM police.runs WHERE listed > 0"),
    D("Student loan trusts", "SEC 10-D reports", "monthly", "new months, weekly", None, WEEKLY, sql="SELECT max(finished_at) FROM student_loan_runs WHERE ok"),
    D("Wikipedia bios", "Wikipedia API", "daily", "pages that changed", "wikipedia", WEEKLY),
    D("College tuition", "NCES Digest tables", "yearly", "when a new year is posted", "tuition", WEEKLY),
    D("Places, counties and ZIP codes", "Census Bureau", "yearly", "when a new year is posted", "geography", WEEKLY),
    D("School districts", "NCES Common Core of Data", "yearly", "when a new year is posted", "school districts", WEEKLY),
    D("College default rates", "Education Department", "yearly", "when a new year is posted", "college data", WEEKLY),
]
# Loaded once on purpose: the source itself is finished or comes out once in years.
FIXED = [("German companies", "OffeneRegister.de, a 2017 to 2019 snapshot the source no longer updates"),
         ("Census tables", "NHGIS and IPUMS; the next American Community Survey release is loaded when it comes out"),
         ("Court dockets", "loaded as files arrive, every 10 minutes")]


def outages(before: dict, sources: list[str], now: dt.datetime) -> dict:
    """What is down now: a source that was down already keeps its first day, one that answered again is forgotten."""
    return {s: before.get(s) or {"since": now.isoformat(), "texted": False} for s in sources}


def record(conn, step: str, rc: int, why: str = "", retry: bool = False, sources: list[str] | None = None) -> None:
    db.setup(conn, DDL)
    if rc == source.EXIT:                         # nights are counted, not tries: only two nights in a row make it a REPEAT
        conn.execute("""INSERT INTO dataset_updates (step, down_since, down_at, down_tried, downs, error) VALUES (%(s)s, now(), now(), now(), 1, %(w)s)
                        ON CONFLICT (step) DO UPDATE SET down_since = coalesce(dataset_updates.down_since, now()), down_tried = now(), error = excluded.error, fails = 0,
                        downs = dataset_updates.downs + CASE WHEN dataset_updates.downs = 0 OR (NOT %(r)s AND dataset_updates.down_at < now() - interval '12 hours') THEN 1 ELSE 0 END,
                        down_at = CASE WHEN dataset_updates.downs = 0 OR NOT %(r)s THEN now() ELSE dataset_updates.down_at END""", {"s": step, "w": why[:300], "r": retry})
        row = conn.execute("SELECT outs FROM dataset_updates WHERE step = %s", (step,)).fetchone()
        before = (row["outs"] if isinstance(row, dict) else row[0]) or {}
        conn.execute("UPDATE dataset_updates SET outs = %s::jsonb WHERE step = %s",
                     (json.dumps(outages(before, sources or [step], dt.datetime.now(dt.timezone.utc))), step))
        conn.commit()
        return
    conn.execute("UPDATE dataset_updates SET down_since = NULL, down_at = NULL, down_tried = NULL, downs = 0, outs = '{}' WHERE step = %s AND downs > 0", (step,))
    if rc in (0, 9):
        conn.execute("""INSERT INTO dataset_updates (step, checked, changed) VALUES (%s, now(), CASE WHEN %s THEN now() END) ON CONFLICT (step) DO UPDATE SET
                        checked = now(), changed = coalesce(excluded.changed, dataset_updates.changed), error = NULL, fails = 0""", (step, rc == 0))
    else:
        conn.execute("""INSERT INTO dataset_updates (step, failed, error, fails) VALUES (%s, now(), %s, 1) ON CONFLICT (step) DO UPDATE SET
                        fails = dataset_updates.fails + CASE WHEN dataset_updates.fails = 0 OR dataset_updates.failed < now() - interval '12 hours' THEN 1 ELSE 0 END,
                        failed = now(), error = excluded.error""", (step, (why or f"exit {rc}")[:300]))
    conn.commit()


def _one(conn, sql: str):
    """One value, or None when it can't be read (a dataset not there yet must not hide the others)."""
    try:
        with conn.transaction():
            row = conn.execute(sql).fetchone()
        return next(iter(row.values())) if isinstance(row, dict) else row[0]
    except Exception:  # noqa: BLE001
        return None


def _date(v):
    return v.date() if isinstance(v, dt.datetime) else v


def state(conn, now: dt.datetime | None = None) -> list[dict]:
    """Every dataset with its last success, newest record and, when it is late, why."""
    now = now or dt.datetime.now(dt.timezone.utc)
    cur = conn.execute("SELECT step, checked, changed, failed, error, downs FROM dataset_updates")
    steps, away = {}, set()
    for r in cur.fetchall():
        r = tuple(r.values()) if isinstance(r, dict) else r
        steps[r[0]] = r[1:5]
        if any(r[5:]):
            away.add(r[0])                        # its source is down: the report says so in its own line, not here
    out, seen = [], {}
    for d in DATASETS:
        checked, changed, failed, error = steps.get(d.step, (None,) * 4) if d.step else (seen.setdefault(d.sql, _one(conn, d.sql)), None, None, None)
        newest = _date(_one(conn, d.newest)) if d.newest else None              # typos such as 2095 are left out by each query
        late = []
        if d.step in away:
            pass
        elif checked is None:
            late.append("no successful update recorded")
        elif (now - checked).total_seconds() > d.days * 86400:
            late.append(f"last updated {checked:%b} {checked.day}, due every {'day' if d.days == DAILY else 'week' if d.days == WEEKLY else 'month'}")
        if late and error:
            late.append(f"last try failed: {error}")
        if d.newest and (newest is None or (now.date() - newest).days > d.newest_days):
            late.append(f"newest record is from {newest:%b} {newest.day}, {newest.year}" if newest else "no records found")
        out.append({"name": d.name, "source": d.source, "updates": d.updates, "how": d.how, "step": d.step, "checked": checked, "changed": changed,
                    "newest": newest, "late": "; ".join(late)})
    return out


def overdue(conn, now: dt.datetime | None = None) -> list[str]:
    """One line for each late dataset (the 8:11 report)."""
    return [f"{r['name']}: {r['late']}" for r in state(conn, now) if r["late"]]


def down(conn) -> list[tuple[str, int, str, bool]]:
    """(step, nights in a row, why, still to be tried again now) for every source that is down."""
    rows = conn.execute("""SELECT step, downs, coalesce(error, ''), down_tried < now() - make_interval(mins => %s)
                           FROM dataset_updates WHERE downs > 0 ORDER BY step""", (RETRY_HOURS * 60 - 30,)).fetchall()     # half an hour early: the cron comes by once an hour
    return [tuple(r.values()) if isinstance(r, dict) else tuple(r) for r in rows]


def outs(conn, now: dt.datetime | None = None) -> list[dict]:
    """Every source that is down now, each by itself: step, source, name (as said to the owner), since, long (TEXT_DAYS or more), texted, why."""
    now, out = now or dt.datetime.now(dt.timezone.utc), []
    for r in conn.execute("SELECT step, outs, coalesce(error, '') FROM dataset_updates WHERE downs > 0 ORDER BY step").fetchall():
        step, sources, why = tuple(r.values()) if isinstance(r, dict) else r
        for source_, o in (sources or {}).items():
            since = dt.datetime.fromisoformat(o["since"])
            out.append({"step": step, "source": source_, "name": step if source_ == step else f"{step} {source_}", "since": since, "days": (now - since).days,
                        "long": now - since >= dt.timedelta(days=TEXT_DAYS), "texted": o["texted"], "why": why})
    return out


def long_down(conn, now: dt.datetime | None = None) -> list[tuple[str, str, str]]:
    """(load, source, what to say) for each source down for TEXT_DAYS that the owner has not been texted about."""
    return [(o["step"], o["source"], f"{o['name']}: source down {o['days']} days, our data unchanged, still retrying")
            for o in outs(conn, now) if o["long"] and not o["texted"]]


def texted(conn, step: str, name: str) -> None:
    conn.execute("UPDATE dataset_updates SET outs = jsonb_set(outs, ARRAY[%s, 'texted'], 'true') WHERE step = %s AND outs ? %s", (name, step, name))
    conn.commit()


def down_lines(conn, now: dt.datetime | None = None) -> list[str]:
    """The outages younger than TEXT_DAYS, a note in the 8:11 report; after that each is a repeat (owner, 2026-12-30)."""
    return [f"{o['name']}: source down, data unchanged, will retry ({o['why']})" for o in outs(conn, now) if not o["long"]]


def repeats(conn, now: dt.datetime | None = None) -> list[str]:
    """Every source down for TEXT_DAYS or more, and every load that failed two or more nights in a row (tries of the same night count once)."""
    rows = conn.execute("SELECT step, fails, error FROM dataset_updates WHERE fails >= 2 ORDER BY fails DESC, step").fetchall()
    return [f"{o['name']}: source down {o['days']} days, data unchanged, still retrying ({o['why']})" for o in outs(conn, now) if o["long"]] + \
           [f"{s}: failed {n} times in a row: {e}" for s, n, e in (tuple(r.values()) if isinstance(r, dict) else r for r in rows)]


def main() -> int:
    a = sys.argv[1:]
    with db.connect() as conn:
        if a[:1] == ["record"]:
            record(conn, a[1], int(a[2]), " ".join(a[3:]), os.environ.get("NP_RETRY") == "1",
                   [s for s in os.environ.get("NP_SOURCES", "").split("; ") if s])
        elif a[:1] == ["down"]:
            print("\n".join(s for s, _, _, now in down(conn) if now and s not in NO_RETRY))
        elif a[:1] == ["overdue"]:
            print("\n".join(overdue(conn)) or "every dataset is on schedule")
        else:
            for r in state(conn):
                print(f"{r['name'][:40]:40} | {r['updates'][:20]:20} | {str(r['checked'] or '-')[:16]:16} | {str(r['newest'] or '')[:10]:10} | {r['late'] or 'ok'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
