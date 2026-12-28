"""FERC eLibrary: federal energy dockets and filings (owner request 2026-12-07).

Source: https://elibrary.ferc.gov (public record of the Federal Energy Regulatory Commission; US government work, no licence
restriction). eLibrary has no bulk download. This loader uses the same JSON search service the eLibrary web page calls
(POST /eLibrarywebapi/api/Search/AdvancedSearch), one request per filing day, throttled to one request per 1.5 s with a fixed
User-Agent. Metadata only (docket number, filing dates, document title, class, parties, file names and links); the files
themselves stay at FERC.

Schema ferc:
  documents   one row per filing/issuance (accession number)
  doc_dockets accession -> docket (sub-dockets kept, base docket in column base)
  doc_parties filer / author / recipient / agent affiliations on each document
  dockets     one row per base docket (derived by summarize)
  parties     one row per distinct party name (derived by summarize)
  load_days   which filing days are loaded

  python -m loader.ferc run [--from YYYY-MM-DD] [--to YYYY-MM-DD]   newest day first, resumes (skips loaded days)
  python -m loader.ferc nightly                                     last 21 days again (late postings) then summarize
  python -m loader.ferc summarize
  python -m loader.ferc status
"""
from __future__ import annotations

import json
import re
import sys
from datetime import date, datetime, timedelta

from loader import db, fetch
from loader.source import SourceDown

URL = "https://elibrary.ferc.gov/eLibrarywebapi/api/Search/AdvancedSearch"
START = date(2012, 1, 1)
DDL = """
CREATE SCHEMA IF NOT EXISTS ferc;
CREATE TABLE IF NOT EXISTS ferc.documents (
    accession text PRIMARY KEY, doc_id text, filed date, issued date, posted date, category text, description text,
    doc_class text, doc_type text, libraries text[], docket_numbers text[], files jsonb, fetched timestamptz DEFAULT now());
CREATE TABLE IF NOT EXISTS ferc.doc_dockets (
    accession text NOT NULL, docket text NOT NULL, base text NOT NULL, PRIMARY KEY (accession, docket));
CREATE TABLE IF NOT EXISTS ferc.doc_parties (
    accession text NOT NULL, role text, affiliation text, norm text, person text);
CREATE TABLE IF NOT EXISTS ferc.dockets (
    base text PRIMARY KEY, prefix text, first_filed date, last_filed date, n_docs integer, library text, title text,
    n_parties integer, slug text);
CREATE TABLE IF NOT EXISTS ferc.load_days (day date PRIMARY KEY, n integer, done timestamptz DEFAULT now());
CREATE INDEX IF NOT EXISTS ferc_doc_filed ON ferc.documents (filed);
CREATE INDEX IF NOT EXISTS ferc_dd_base ON ferc.doc_dockets (base);
CREATE INDEX IF NOT EXISTS ferc_dp_acc ON ferc.doc_parties (accession);
CREATE INDEX IF NOT EXISTS ferc_dp_norm ON ferc.doc_parties (norm);
CREATE INDEX IF NOT EXISTS ferc_dockets_last ON ferc.dockets (last_filed DESC);
CREATE INDEX IF NOT EXISTS ferc_dockets_base_pat ON ferc.dockets (base text_pattern_ops);
CREATE INDEX IF NOT EXISTS ferc_dockets_title_trgm ON ferc.dockets USING gin (lower(title) gin_trgm_ops);
"""
_SUB = re.compile(r"^([A-Z]{1,4}\d{2}-\d+|P-\d+)(?:-\d+)?$")


def norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def base_docket(d: str) -> str:
    d = (d or "").strip().upper()
    m = _SUB.match(d)
    return m.group(1) if m else d


def pdate(s):
    try:
        return datetime.strptime(s, "%m/%d/%Y").date() if s else None
    except ValueError:
        return None


def call(start: str, end: str, per: int, page: int) -> dict:
    body = {"searchText": "", "searchFullText": True, "searchDescription": True,
            "dateSearches": [{"dateType": "filed_date", "startDate": start, "endDate": end}], "availability": None,
            "affiliations": [], "categories": [], "libraries": [], "accessionNumber": None, "eFiling": False,
            "docketSearches": [], "resultsPerPage": per, "curPage": page, "classTypes": [], "documentClass": [],
            "sortBy": "", "groupBy": "NONE", "idolResultID": "", "allDates": False}
    try:   # fetch.post paces to the host (elibrary.ferc.gov, HOSTS), retries 429/5xx with backoff and sends the shared User-Agent
        r = fetch.post(URL, json=body, headers={"Accept": "application/json"}, timeout=120, crawl=False)   # documented JSON search API
        r.raise_for_status()
        return r.json()
    except Exception as e:  # network or 5xx after the retries
        raise SourceDown(f"FERC request failed for {start}: {e}")


def day_hits(day: date) -> list[dict]:
    s = f"{day.year}-{day.month}-{day.day}"
    d = call(s, s, 3000, 0)          # one request returns every hit when the page size is at least the total
    hits = list(d.get("searchHits") or [])
    total = d.get("totalHits") or 0
    if len(hits) < total:  # a page cap applied: walk pages of 100
        hits, seen = [], set()
        for page in range(0, total // 100 + 2):
            for h in (call(s, s, 100, page).get("searchHits") or []):
                if h["acesssionNumber"] + h["documentId"] not in seen:
                    seen.add(h["acesssionNumber"] + h["documentId"])
                    hits.append(h)
    if hits:   # the day's response is the source file: keep it in the raw archive
        fetch.archive_bytes("ferc", f"filed-{day.isoformat()}.json", json.dumps(hits).encode(), url=URL)
    return hits


def store(conn, day: date, hits: list[dict]) -> int:
    docs, dkts, parts, accs = {}, [], [], []
    for h in hits:
        acc = h.get("acesssionNumber")
        if not acc:
            continue
        ct = (h.get("classTypes") or [{}])[0]
        files = [{"id": f.get("fileId"), "name": f.get("fileName"), "type": f.get("fileType"), "size": f.get("fileSize")}
                 for f in (h.get("transmittals") or [])]
        dockets = sorted({d.strip() for d in (h.get("docketNumbers") or []) if d and d.strip()})
        docs[acc] = (acc, h.get("documentId"), pdate(h.get("filedDate")), pdate(h.get("issuedDate")), pdate(h.get("postedDate")),
                     h.get("category"), (h.get("description") or "")[:4000], ct.get("documentClass"), ct.get("documentType"),
                     h.get("libraries") or [], dockets, json.dumps(files))
        dkts += [(acc, d, base_docket(d)) for d in dockets]
        seen = set()
        for a in h.get("affiliations") or []:
            aff = (a.get("affiliation") or "").strip()
            if not aff or aff == "*":
                continue
            person = " ".join(x for x in [a.get("firstInitial"), a.get("middleInitial"), a.get("lastName")]
                              if x and x != "*").strip() or None
            key = (acc, a.get("afType"), aff)
            if key in seen:
                continue
            seen.add(key)
            parts.append((acc, a.get("afType"), aff[:300], norm(aff), person))
    accs = list(docs)
    with conn.cursor() as cur:
        if accs:
            cur.execute("DELETE FROM ferc.doc_dockets WHERE accession = ANY(%s)", (accs,))
            cur.execute("DELETE FROM ferc.doc_parties WHERE accession = ANY(%s)", (accs,))
            cur.executemany(
                """INSERT INTO ferc.documents (accession, doc_id, filed, issued, posted, category, description, doc_class, doc_type,
                       libraries, docket_numbers, files) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (accession) DO UPDATE SET doc_id=EXCLUDED.doc_id, filed=EXCLUDED.filed, issued=EXCLUDED.issued,
                       posted=EXCLUDED.posted, category=EXCLUDED.category, description=EXCLUDED.description,
                       doc_class=EXCLUDED.doc_class, doc_type=EXCLUDED.doc_type, libraries=EXCLUDED.libraries,
                       docket_numbers=EXCLUDED.docket_numbers, files=EXCLUDED.files, fetched=now()""", list(docs.values()))
            cur.executemany("INSERT INTO ferc.doc_dockets VALUES (%s,%s,%s) ON CONFLICT DO NOTHING", dkts)
            cur.executemany("INSERT INTO ferc.doc_parties VALUES (%s,%s,%s,%s,%s)", parts)
        cur.execute("INSERT INTO ferc.load_days (day, n) VALUES (%s,%s) ON CONFLICT (day) DO UPDATE SET n=EXCLUDED.n, done=now()",
                    (day, len(docs)))
    conn.commit()
    return len(docs)


def run(frm: date, to: date, force_days: int = 0, max_days: int = 0) -> None:
    conn = db.connect()
    conn.execute(DDL)
    conn.commit()
    done = {r[0] for r in conn.execute("SELECT day FROM ferc.load_days")}
    redo_from = date.today() - timedelta(days=force_days)
    day, total, fetched = to, 0, 0
    while day >= frm:
        if day in done and day < redo_from:
            day -= timedelta(days=1)
            continue
        if day.weekday() >= 5 and day < redo_from:  # weekends carry almost nothing; the nightly pass rechecks recent ones
            conn.execute("INSERT INTO ferc.load_days (day, n) VALUES (%s,0) ON CONFLICT DO NOTHING", (day,))
            conn.commit()
            day -= timedelta(days=1)
            continue
        n = store(conn, day, day_hits(day))
        total += n
        fetched += 1
        if max_days and fetched >= max_days:
            break
        print(day, n, flush=True)
        day -= timedelta(days=1)
    print("loaded", total, "documents", flush=True)
    conn.close()


def summarize() -> None:
    conn = db.connect()
    conn.execute(DDL)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS ferc.dockets_new (LIKE ferc.dockets INCLUDING ALL);
        TRUNCATE ferc.dockets_new;
        INSERT INTO ferc.dockets_new (base, prefix, first_filed, last_filed, n_docs, library, title, n_parties, slug)
        SELECT dd.base, regexp_replace(dd.base, '[0-9-].*$', ''), min(d.filed), max(d.filed), count(DISTINCT d.accession),
               (array_agg(d.libraries[1] ORDER BY d.filed))[1],
               (array_agg(d.description ORDER BY d.filed) FILTER (WHERE d.description <> ''))[1], 0,
               lower(dd.base)
        FROM ferc.doc_dockets dd JOIN ferc.documents d USING (accession) GROUP BY dd.base;
        UPDATE ferc.dockets_new t SET n_parties = p.n FROM (
            SELECT dd.base, count(DISTINCT pt.norm) n FROM ferc.doc_dockets dd JOIN ferc.doc_parties pt USING (accession)
            GROUP BY dd.base) p WHERE p.base = t.base;
        BEGIN;
        TRUNCATE ferc.dockets;
        INSERT INTO ferc.dockets SELECT * FROM ferc.dockets_new;
        COMMIT;
        DROP TABLE ferc.dockets_new;
    """)
    conn.commit()
    conn.execute("""
        DROP TABLE IF EXISTS ferc.parties_new;
        CREATE TABLE ferc.parties_new AS
        SELECT p.norm, (array_agg(p.affiliation ORDER BY length(p.affiliation)))[1] AS name, count(DISTINCT p.accession) AS n_docs,
               count(DISTINCT dd.base) AS n_dockets, min(d.filed) AS first_filed, max(d.filed) AS last_filed
        FROM ferc.doc_parties p JOIN ferc.documents d USING (accession) LEFT JOIN ferc.doc_dockets dd USING (accession)
        WHERE p.norm <> '' GROUP BY p.norm;
        CREATE INDEX ON ferc.parties_new (norm);
        CREATE INDEX ON ferc.parties_new (n_docs DESC);
        CREATE INDEX ON ferc.parties_new USING gin (norm gin_trgm_ops);
        BEGIN;
        DROP TABLE IF EXISTS ferc.parties;
        ALTER TABLE ferc.parties_new RENAME TO parties;
        COMMIT;
    """)
    conn.commit()
    print("dockets", conn.execute("SELECT count(*) FROM ferc.dockets").fetchone()[0],
          "parties", conn.execute("SELECT count(*) FROM ferc.parties").fetchone()[0])


def status() -> None:
    conn = db.connect()
    for q in ["SELECT count(*), min(filed), max(filed) FROM ferc.documents", "SELECT count(*) FROM ferc.dockets",
              "SELECT count(*) FROM ferc.doc_parties", "SELECT count(*), min(day), max(day) FROM ferc.load_days"]:
        print(conn.execute(q).fetchone())


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    args = sys.argv[2:]

    def opt(name, default):
        return date.fromisoformat(args[args.index(name) + 1]) if name in args else default

    if cmd == "run":
        run(opt("--from", START), opt("--to", date.today()))
    elif cmd == "nightly":
        run(date.today() - timedelta(days=21), date.today(), force_days=21)
        run(START, date.today() - timedelta(days=22), max_days=400)       # finish the backfill a few hundred days a night
        summarize()
    elif cmd == "summarize":
        summarize()
    else:
        status()
