"""State public utility commission dockets (owner request 2026-12-07): docket metadata only.

No national source exists. Researched 2026-12-07 (see SOURCES below and /energy/puc): what each commission publishes, how it is
read here, and what was left out. Only public docket metadata is stored (number, title, utility, dates, filing counts, party
organization names); contact details (emails, phones, addresses) of parties are never read into the database.

  TX  Public Utility Commission of Texas, Interchange: server-rendered docket search with an Excel export, one request per filing year
  FL  Florida Public Service Commission, Clerk's Office: the JSON service behind the Clerk's Office docket pages (dockets, parties of record)
  NY  New York Department of Public Service, Document and Matter Management: the JSON feed behind the matter search (newest 6,500 matters)
  CA  California PUC: the official Statistics on Open Proceedings Excel file on cpuc.ca.gov (open proceedings only; the proceedings
      search at apps.cpuc.ca.gov disallows robots and is not touched)
  IN  Indiana IURC: every search sits behind a reCAPTCHA, so nothing is loaded (an export has to be requested from the IURC)

  python -m loader.puc run [tx fl ny ca]      load the named states (default all four), replacing each state's rows
  python -m loader.puc status
  python -m loader.puc nightly                run all four; Texas's and Florida's this year and last only, except Sundays (owner, 2026-12-27: short daily
                                              checks; every Florida docket since 1990 and its parties took hours each night)
"""
from __future__ import annotations

import io
import json
import re
import sys
import urllib.parse
from datetime import date, datetime, timedelta
from pathlib import Path

import openpyxl

from loader import db, fetch

RAW = Path("/bulk/puc")   # the California workbook is kept here (and in the raw archive)
# state -> (commission, home page, docket search page, how it is read, status, note)
SOURCES = [
    ("TX", "Public Utility Commission of Texas", "https://www.puc.texas.gov", "https://interchange.puc.texas.gov/search/dockets/",
     "Interchange docket search, Excel export per filing year", "loaded",
     "Every docket with a filing in the year, with its filing count and case style; party names are on each filing, not on the docket."),
    ("FL", "Florida Public Service Commission", "https://www.floridapsc.com", "https://www.floridapsc.com/clerks-office-dockets-level2",
     "Clerk's Office JSON service (dockets by date, parties of record)", "loaded",
     "Every docket since 1990 with title, industry, docketed and closed dates; parties of record (organization or person name and who they represent) for dockets since 2015."),
    ("NY", "New York Department of Public Service", "https://dps.ny.gov", "https://documents.dps.ny.gov/public/MatterManagement/CaseMaster.aspx",
     "Matter search JSON feed (newest 6,500 of about 76,000 matters)", "partial",
     "Case and matter number, type, title, companies and submit date for the most recent matters; the feed has no date filter, so older matters are not reachable without a case number."),
    ("CA", "California Public Utilities Commission", "https://www.cpuc.ca.gov", "https://www.cpuc.ca.gov/openproceedings/",
     "Official Statistics on Open Proceedings Excel file", "partial",
     "Open proceedings only (about 400): number, title, filed and closed dates, status, utility, commissioner and judge. The full proceedings search (apps.cpuc.ca.gov) disallows robots, so closed proceedings and filings are not loaded."),
    ("IN", "Indiana Utility Regulatory Commission", "https://www.in.gov/iurc/", "https://iurc.portal.in.gov/advanced-search/",
     "none: every search requires a reCAPTCHA", "blocked",
     "Cases from 2001 are searchable only through a captcha-protected portal, which FURP does not bypass. Needs a bulk export from the IURC (decision for the owner)."),
]
DDL = """
CREATE SCHEMA IF NOT EXISTS puc;
CREATE TABLE IF NOT EXISTS puc.sources (state text PRIMARY KEY, commission text, home text, search_url text, method text, status text, note text,
    loaded timestamptz);
CREATE TABLE IF NOT EXISTS puc.dockets (
    state text NOT NULL, docket text NOT NULL, title text, utility text, industry text, status text, filed date, closed date, year integer,
    n_filings integer, company text, url text, fetched timestamptz DEFAULT now(), PRIMARY KEY (state, docket));
CREATE TABLE IF NOT EXISTS puc.parties (state text NOT NULL, docket text NOT NULL, name text NOT NULL, norm text, represents text, role text);
CREATE INDEX IF NOT EXISTS puc_dockets_filed ON puc.dockets (state, filed DESC NULLS LAST);
CREATE INDEX IF NOT EXISTS puc_dockets_title ON puc.dockets USING gin (lower(title) gin_trgm_ops);
CREATE INDEX IF NOT EXISTS puc_parties_docket ON puc.parties (state, docket);
CREATE INDEX IF NOT EXISTS puc_parties_norm ON puc.parties (norm);
"""
TAG = re.compile(r"<[^>]+>")


def norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def get(url: str, *, headers=None, cookies=None) -> bytes:
    """One polite request through loader.fetch (host pacing, retries, shared User-Agent, robots.txt check)."""
    if fetch.FROM_ARCHIVE:
        raise RuntimeError(f"{url}: --from-archive replays only the California workbook; TX/FL/NY are live API queries")
    try:
        r = fetch.get(url, headers=headers, cookies=cookies, timeout=180)
        r.raise_for_status()
        return r.content
    except Exception as e:  # noqa: BLE001 - FetchError (retries exhausted), RobotsDisallowed, HTTP errors
        raise RuntimeError(f"{url}: {e}")


def pdate(s):
    if not s:
        return None
    s = str(s)[:10]
    for f in ("%Y-%m-%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(s, f).date()
        except ValueError:
            pass
    return None


def put(conn, state: str, dockets: list[tuple], parties: list[tuple] | None = None, parties_read: list[str] | None = None,
        full: bool = True) -> None:
    """Replace the state's dockets in one transaction (full=False: add or update these, keep the rest). Parties are replaced only for the dockets
    whose parties were read (parties_read), so a request that failed never empties one."""
    with conn.transaction():
        if full:
            conn.execute("DELETE FROM puc.dockets WHERE state = %s", (state,))
        with conn.cursor() as cur:
            cur.executemany("""INSERT INTO puc.dockets (state, docket, title, utility, industry, status, filed, closed, year, n_filings, company, url)
                               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (state, docket) DO UPDATE SET title=EXCLUDED.title,
                               utility=EXCLUDED.utility, industry=EXCLUDED.industry, status=EXCLUDED.status, filed=EXCLUDED.filed,
                               closed=EXCLUDED.closed, year=EXCLUDED.year, n_filings=EXCLUDED.n_filings, company=EXCLUDED.company,
                               url=EXCLUDED.url, fetched=now()
                               WHERE puc.dockets.year IS NULL OR EXCLUDED.year IS NULL OR puc.dockets.year >= EXCLUDED.year""", dockets)
        if parties is not None:
            conn.execute("DELETE FROM puc.parties WHERE state = %s AND docket = ANY(%s)", (state, parties_read or []))
            with conn.cursor() as cur:
                cur.executemany("INSERT INTO puc.parties (state, docket, name, norm, represents, role) VALUES (%s,%s,%s,%s,%s,%s)", parties)
        conn.execute("UPDATE puc.sources SET loaded = now() WHERE state = %s", (state,))


# --- Texas ---------------------------------------------------------------------------------------------------------

def load_tx(conn, full: bool = True) -> int:
    """full: every filing year since 1996. Otherwise this year and last."""
    base = "https://interchange.puc.texas.gov"
    found: dict[str, tuple] = {}
    for year in range(date.today().year, 1995 if full else date.today().year - 2, -1):
        q = urllib.parse.urlencode({"UtilityType": "A", "ItemMatch": "Equal", "DocumentType": "ALL",
                                    "DateFiledFrom": f"01/01/{year} 00:00:00", "DateFiledTo": f"12/31/{year} 00:00:00",
                                    "SortBy": "ControlNumber", "SortOrder": "Ascending"})
        raw = get(f"{base}/search/exportdockets/?{q}")
        fetch.archive_bytes("puc_tx", f"exportdockets-{year}.xlsx", raw, url=f"{base}/search/exportdockets/")
        try:
            ws = openpyxl.load_workbook(io.BytesIO(raw), read_only=True).active
        except Exception:  # noqa: BLE001 - a year with no rows may come back as HTML
            continue
        for i, row in enumerate(ws.iter_rows(values_only=True)):
            if i == 0 or not row or row[0] in (None, ""):
                continue
            ctl = str(row[0]).strip().split(".")[0]
            if not ctl.isdigit():
                continue
            cur = found.get(ctl)
            title = (str(row[3]).strip() if len(row) > 3 and row[3] else None)
            util = (str(row[2]).strip() if len(row) > 2 and row[2] else None)
            nf = int(row[1]) if len(row) > 1 and str(row[1]).isdigit() else None
            first = year if not cur else min(cur[8], year)
            found[ctl] = ("TX", ctl, title, util, None, None, None, None, first, nf, None,
                          f"{base}/search/filings/?UtilityType=A&ControlNumber={ctl}&ItemMatch=Equal&DocumentType=ALL")
        print("TX", year, len(found), flush=True)
    put(conn, "TX", list(found.values()), full=full)
    return len(found)


# --- Florida -------------------------------------------------------------------------------------------------------

FL = "https://pscweb.floridapsc.com/api/ClerkOffice/"


RECENT_CLOSED = 90          # days: a case closed longer ago than this gets no new parties


def load_fl(conn, full: bool = True) -> int:
    """full: every docket since 1990, parties since 2015. Otherwise this year's and last year's, and parties of those open or just closed."""
    dockets, seen = [], set()
    raw_years, raw_parties = {}, {}
    this = date.today().year
    for year in range(this, 1989 if full else this - 2, -1):
        q = urllib.parse.urlencode({"pageNumber": 1, "pageSize": 1000, "sortFieldName": "", "sortingOrder": "",
                                    "FromDate": f"{year}-01-01", "EndDate": f"{year}-12-31"})
        raw = get(FL + "DocketDetailsByDate?" + q)
        d = json.loads(raw)
        raw_years[str(year)] = d
        rows = ((d.get("result") or {}).get("result") or []) if isinstance(d, dict) else []
        for r in rows:
            num = str(r.get("docketnum") or "").strip()
            if not num or num in seen:
                continue
            seen.add(num)
            dockets.append(("FL", num, (r.get("docketTitle") or "").strip() or None, None, {"E": "Electric", "G": "Gas", "W": "Water and wastewater",
                            "T": "Telecommunications", "X": "Other"}.get(r.get("industryCode"), r.get("industryCode")),
                            None, pdate(r.get("docketedDate")), pdate(r.get("docketCloseDate")), year, None, None,
                            f"https://www.floridapsc.com/clerks-office-dockets-level2?DocketNo={num}"))
        print("FL", year, len(dockets), flush=True)
    fetch.archive_bytes("puc_fl", "dockets-by-year.json", json.dumps(raw_years).encode(), url=FL + "DocketDetailsByDate")
    parties = []
    for dk in dockets:
        if dk[8] < 2015 or (not full and dk[7] and dk[7] < date.today() - timedelta(days=RECENT_CLOSED)):
            continue
        q = urllib.parse.urlencode({"pageNumber": 1, "pageSize": 200, "sortFieldName": "", "sortingOrder": "", "docketNo": dk[1],
                                    "searchKey": "partiesofrecord"})
        try:
            d = json.loads(get(FL + "DocketDetailsByDocketsNo?" + q))
            raw_parties[dk[1]] = d
        except RuntimeError:
            continue
        res = ((d.get("result") or {}).get("result") or {}) if isinstance(d, dict) else {}
        for p in (res.get("partiesOfRecord") or []) if isinstance(res, dict) else []:
            name = re.sub(r"\s*\(\d+\)\s*$", "", (p.get("name") or "").strip()).strip()
            if name:
                parties.append(("FL", dk[1], name[:300], norm(name), (p.get("represents") or p.get("representedBy") or "")[:300] or None, "party of record"))
    fetch.archive_bytes("puc_fl", "parties-of-record.json", json.dumps(raw_parties).encode(), url=FL + "DocketDetailsByDocketsNo")
    put(conn, "FL", dockets, parties, list(raw_parties), full)
    return len(dockets)


# --- New York ------------------------------------------------------------------------------------------------------

def load_ny(conn) -> int:
    page = "https://documents.dps.ny.gov/public/MatterManagement/CaseMaster.aspx?MatterCaseNo=24-E-0165"
    if fetch.FROM_ARCHIVE:
        raise RuntimeError("--from-archive replays only the California workbook; NY is a live feed")
    try:   # the page sets the session cookie the JSON feed needs
        first = fetch.get(page, timeout=180)
        first.raise_for_status()
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"{page}: {e}")
    feed = "https://documents.dps.ny.gov/public/CaseMaster/MatterExternal/17-02256?MC=1&MNO=&DFF=01/01/2000&DFT=12/31/2099"
    raw = get(feed, cookies=first.cookies, headers={"Referer": page, "Accept": "application/json"})
    fetch.archive_bytes("puc_ny", "matters.json", raw, url=feed)
    d = json.loads(raw)
    rows = d if isinstance(d, list) else d.get("data") or d.get("Data") or []
    dockets, seen = [], set()
    for r in rows:
        num = TAG.sub("", str(r.get("CaseOrMatterNumber") or "")).strip()
        if not num or num in seen:
            continue
        seen.add(num)
        filed = pdate(r.get("strSubmitDate"))
        dockets.append(("NY", num, (r.get("MatterTitle") or "").strip() or None, (r.get("MatterType") or None), (r.get("MatterSubType") or None), None,
                        filed, None, filed.year if filed else None, None, (r.get("MatterCompanies") or "")[:500] or None,
                        f"https://documents.dps.ny.gov/public/MatterManagement/CaseMaster.aspx?MatterCaseNo={urllib.parse.quote(num)}"))
    # keep rows from earlier runs: the feed only reaches back about 6,500 matters
    with conn.transaction():
        for dk in dockets:
            conn.execute("""INSERT INTO puc.dockets (state, docket, title, utility, industry, status, filed, closed, year, n_filings, company, url)
                            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (state, docket) DO UPDATE SET title=EXCLUDED.title,
                            utility=EXCLUDED.utility, industry=EXCLUDED.industry, filed=EXCLUDED.filed, year=EXCLUDED.year,
                            company=EXCLUDED.company, url=EXCLUDED.url, fetched=now()""", dk)
        conn.execute("UPDATE puc.sources SET loaded = now() WHERE state = 'NY'")
    return len(dockets)


# --- California (open proceedings file) ------------------------------------------------------------------------------

def _excel_date(v):
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    if isinstance(v, (int, float)) and 20000 < v < 80000:
        return date(1899, 12, 30) + timedelta(days=int(v))
    return None


def load_ca(conn) -> int:
    if fetch.FROM_ARCHIVE:   # restore the archived workbook; the page is not fetched
        url = "https://www.cpuc.ca.gov/openproceedings/"
    else:
        html = get("https://www.cpuc.ca.gov/openproceedings/").decode("utf-8", "replace")
        links = re.findall(r'href="([^"]*proceedingstatus[^"]*\.xlsx)"', html, flags=re.I)
        if not links:
            raise RuntimeError("no open proceedings workbook linked")
        url = urllib.parse.urljoin("https://www.cpuc.ca.gov/", links[0])
    r = fetch.download(url, RAW / "ca_proceedings.xlsx", source="puc_ca")   # a named public file; the dest name is the archive key
    if r.deferred or r.path is None:
        print("CA: nothing new this run (download deferred)", flush=True)
        return 0
    wb = openpyxl.load_workbook(r.path, read_only=True, data_only=True)
    ws = wb["Master"] if "Master" in wb.sheetnames else wb.worksheets[0]
    rows = list(ws.iter_rows(values_only=True))
    head = None
    for i, r in enumerate(rows):
        if r and r[0] and str(r[0]).strip().lower() == "proceeding":
            head, rows = [str(c or "").strip().lower() for c in r], rows[i + 1:]
            break
    if not head:
        raise RuntimeError("header row not found")
    col = {h: i for i, h in enumerate(head)}
    dockets, seen = [], set()
    for r in rows:
        num = str(r[col["proceeding"]] or "").strip()
        if not num or num in seen:
            continue
        seen.add(num)
        filed, closed = _excel_date(r[col.get("filed date", 99)] if "filed date" in col else None), _excel_date(r[col["closed date"]] if "closed date" in col else None)
        who = " / ".join(x for x in [(str(r[col["commissioner"]]).strip() if "commissioner" in col and r[col["commissioner"]] else ""),
                                     (str(r[col["alj"]]).strip() if "alj" in col and r[col["alj"]] else "")] if x)
        dockets.append(("CA", num, (str(r[col["short title"]]).strip() if "short title" in col and r[col["short title"]] else None),
                        (str(r[col["utility"]]).strip() if "utility" in col and r[col["utility"]] else None), None,
                        (str(r[col["status"]]).strip() if "status" in col and r[col["status"]] else None), filed, closed,
                        filed.year if filed else None, None, who or None, url))
    put(conn, "CA", dockets)
    return len(dockets)


LOADERS = {"tx": load_tx, "fl": load_fl, "ny": load_ny, "ca": load_ca}


def ensure(conn) -> None:
    db.setup(conn, DDL)
    for s in SOURCES:
        conn.execute("""INSERT INTO puc.sources (state, commission, home, search_url, method, status, note) VALUES (%s,%s,%s,%s,%s,%s,%s)
                        ON CONFLICT (state) DO UPDATE SET commission=EXCLUDED.commission, home=EXCLUDED.home, search_url=EXCLUDED.search_url,
                        method=EXCLUDED.method, status=EXCLUDED.status, note=EXCLUDED.note""", s)
    conn.commit()


def run(states: list[str], full: bool = True) -> list[str]:
    """The states that failed: any makes the command exit 1, so the nightly log and the owner's text say so."""
    conn, bad = db.connect(), []
    ensure(conn)
    for st in states:
        try:
            n = LOADERS[st](conn, full) if st in ("fl", "tx") else LOADERS[st](conn)
            conn.commit()
            print(st.upper(), "dockets", n, flush=True)
        except Exception as e:  # noqa: BLE001 - one state failing must not stop the others
            conn.rollback()
            bad.append(st.upper())
            print(f"{st.upper()} error: {type(e).__name__}: {str(e)[:300]}", file=sys.stderr, flush=True)
    return bad


def status() -> None:
    conn = db.connect()
    for r in conn.execute("""SELECT state, count(*), min(coalesce(filed, make_date(year,1,1))), max(coalesce(filed, make_date(year,12,31)))
                             FROM puc.dockets GROUP BY 1 ORDER BY 1""").fetchall():
        print(r)
    print(conn.execute("SELECT count(*) FROM puc.parties").fetchone())


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd in ("run", "nightly"):
        sys.exit(1 if run([s.lower() for s in sys.argv[2:]] or list(LOADERS), cmd == "run" or date.today().weekday() == 6) else 0)
    else:
        status()
