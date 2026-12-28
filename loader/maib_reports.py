"""Everything the MAIB publishes on GOV.UK: investigation reports, safety digests, news, research (owner, 2026-12-03:
"pull it ALL in and cross ref to everything including and especially people and businesses").

Source: GOV.UK search and content APIs (organisation marine-accident-investigation-branch), Open Government Licence v3.0.
Tables (schema maib): documents (one row per GOV.UK page), document_files (each attachment, with the local copy), document_text
(plain text of each PDF or page), entities (vessels, companies, people and places named in each report, read by Claude Haiku).
Files go to /bulk/maib/reports/<slug>/. Polite: every request goes through loader.fetch (one at a time per host, paced, retried, archived).

  python -m loader.maib_reports list        every MAIB document on GOV.UK -> maib.documents (+ attachments list)
  python -m loader.maib_reports download    the PDFs (and only PDFs) -> /bulk/maib/reports
  python -m loader.maib_reports text        pdftotext of each PDF and the HTML body of each page -> maib.document_text
  python -m loader.maib_reports extract [N]    Claude Haiku reads each document: vessels, companies, people -> maib.entities
  python -m loader.maib_reports match          companies -> xlinks (every FURP record kind by name); run after extract
  python -m loader.maib_reports status
update() (run by `python -m loader.maib update`) does the above, without the paid step, for new or changed pages only.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

from loader import db, fetch

ORG = "marine-accident-investigation-branch"
API = "https://www.gov.uk/api/"
DIR = Path("/bulk/maib/reports")
API_DIR = DIR / "_api"        # the GOV.UK API responses as served (bundled into the raw archive after `list`)
DDL = [
    "CREATE SCHEMA IF NOT EXISTS maib",
    """CREATE TABLE IF NOT EXISTS maib.documents (
        link text PRIMARY KEY, title text, format text, description text, published timestamptz, date_of_occurrence date,
        report_type text, vessel_types text[], body_html text, fetched timestamptz)""",
    """CREATE TABLE IF NOT EXISTS maib.document_files (
        link text NOT NULL, url text NOT NULL, title text, content_type text, bytes bigint, path text, PRIMARY KEY (link, url))""",
    """CREATE TABLE IF NOT EXISTS maib.document_text (
        link text NOT NULL, source text NOT NULL, chars int, pages int, text text, PRIMARY KEY (link, source))""",
    """CREATE TABLE IF NOT EXISTS maib.entities (
        id bigserial PRIMARY KEY, link text NOT NULL, kind text NOT NULL, name text NOT NULL, name_key text, role text,
        detail text, model text, matched jsonb)""",
    "CREATE INDEX IF NOT EXISTS maib_ent_link ON maib.entities (link)",
    "CREATE INDEX IF NOT EXISTS maib_ent_key ON maib.entities (kind, name_key)",
]


def get_json(url: str, save_as: str | None = None) -> dict:
    """One GOV.UK Search/Content API request (an official documented API, so no robots check). save_as: keep the response as served."""
    for attempt in range(4):
        try:
            r = fetch.get(url, crawl=False, timeout=90)
            r.raise_for_status()
            if save_as:
                API_DIR.mkdir(parents=True, exist_ok=True)
                (API_DIR / save_as).write_bytes(r.content)
            return r.json()
        except Exception:  # noqa: BLE001
            time.sleep(3 * (attempt + 1))
    return {}


def slug_of(link: str) -> str:
    return re.sub(r"[^a-z0-9-]+", "-", link.strip("/").split("/")[-1].lower())[:120]


def list_docs() -> None:
    with db.connect() as conn:
        for q in DDL:
            conn.execute(q)
        conn.commit()
        found, start = [], 0
        while True:
            d = get_json(f"{API}search.json?filter_organisations={ORG}&count=100&start={start}&order=-public_timestamp", f"search-{start}.json")
            rs = d.get("results") or []
            found += rs
            start += 100
            if not rs or start >= (d.get("total") or 0):
                break
        print(f"maib_reports: {len(found)} documents listed", flush=True)
        for i, r in enumerate(found, 1):
            link = r["link"]
            if not link.startswith("/"):
                continue
            store_doc(conn, r, get_json(API + "content" + link, "content-" + slug_of(link) + ".json"))
            conn.commit()
            if i % 100 == 0:
                print(f"  {i}/{len(found)}", flush=True)
    fetch.archive_dir("maib_reports_api", API_DIR)
    slugs()


def store_doc(conn, r: dict, c: dict) -> None:
    """One search result plus its content API response -> maib.documents and its attachments."""
    det = c.get("details") or {}
    meta = det.get("metadata") or {}
    body = det.get("body")
    if isinstance(body, list):
        body = "".join(b.get("content", "") if isinstance(b, dict) else str(b) for b in body)
    conn.execute("""INSERT INTO maib.documents (link, title, format, description, published, date_of_occurrence, report_type,
                    vessel_types, body_html, fetched) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,now())
                    ON CONFLICT (link) DO UPDATE SET title = EXCLUDED.title, format = EXCLUDED.format,
                    description = EXCLUDED.description, published = EXCLUDED.published, body_html = EXCLUDED.body_html,
                    date_of_occurrence = EXCLUDED.date_of_occurrence, report_type = EXCLUDED.report_type,
                    vessel_types = EXCLUDED.vessel_types, fetched = now()""",
                 (r["link"], r.get("title"), r.get("format"), r.get("description"), r.get("public_timestamp"),
                  (meta.get("date_of_occurrence") or None), meta.get("report_type"), meta.get("vessel_type"), body))
    for a in det.get("attachments") or []:
        if a.get("url"):
            conn.execute("INSERT INTO maib.document_files (link, url, title, content_type) VALUES (%s,%s,%s,%s) "
                         "ON CONFLICT (link, url) DO NOTHING", (r["link"], a["url"], a.get("title"), a.get("content_type")))


OVERLAP_DAYS = 30


def changed_docs(held: dict, get=None) -> list[dict]:
    """Search results (newest first) that are new or carry a newer public_timestamp than we hold. held: link -> datetime.
    Stops at the first page entirely older than our newest page minus OVERLAP_DAYS."""
    get = get or get_json
    newest = max((v for v in held.values() if v), default=None)
    floor = newest - dt.timedelta(days=OVERLAP_DAYS) if newest else None
    out, start = [], 0
    while True:
        d = get(f"{API}search.json?filter_organisations={ORG}&count=100&start={start}&order=-public_timestamp")
        if "results" not in d:
            raise SourceDown("GOV.UK search did not answer")
        rs = d["results"]
        older = True
        for r in rs:
            ts = dt.datetime.fromisoformat(r["public_timestamp"].replace("Z", "+00:00")) if r.get("public_timestamp") else None
            if not (floor and ts and ts < floor):
                older = False
            if r["link"].startswith("/") and (r["link"] not in held or (ts and ts != held[r["link"]])):
                out.append(r)
        start += 100
        if not rs or older or start >= (d.get("total") or 0):
            return out


def update() -> int:
    """New or changed MAIB pages only: page, PDFs, text, reasons, vessel/company rows and links. Returns the number of documents."""
    from loader import maib_reasons, maib_rules
    from loader.maib import CHECKS
    with db.connect() as conn:
        for q in DDL:
            conn.execute(q)
        conn.execute(CHECKS)
        held = dict(conn.execute("SELECT link, published FROM maib.documents").fetchall())
        # a PDF that failed lately is tried again
        links = {r[0] for r in conn.execute("""SELECT DISTINCT f.link FROM maib.document_files f JOIN maib.documents d USING (link)
                 WHERE f.content_type = 'application/pdf' AND f.path IS NULL AND d.fetched > now() - interval '14 days'""").fetchall()}
        conn.commit()
        todo = changed_docs(held)
        print(f"maib_reports: {len(todo)} new or changed documents", flush=True)
        failed, changed = 0, 0
        for r in todo:
            c = get_json(API + "content" + r["link"])
            if not c:
                failed += 1             # not stored, so it is asked for again next run
                continue
            fetch.archive_bytes("maib_reports_api", "content-" + slug_of(r["link"]) + ".json", json.dumps(c).encode(), url=API + "content" + r["link"])
            store_doc(conn, r, c)
            conn.commit()
            links.add(r["link"])
            changed += 1
    if links:
        links = sorted(links)
        slugs()
        download(links)
        text(links)
        maib_reasons.run(links)
        maib_rules.run(links)
        match(links)
        maib_rules.ukmatch(links)
    with db.connect() as conn:
        conn.execute("INSERT INTO maib.checks (source, ok, changed, data_date) VALUES ('govuk', %s, %s, "
                     "(SELECT max(published) FROM maib.documents)::date)", (not failed, changed))
        conn.commit()
    if failed:
        raise RuntimeError(f"maib_reports: {failed} pages did not load")
    return changed


def download(links: list[str] | None = None) -> None:
    DIR.mkdir(parents=True, exist_ok=True)
    with db.connect() as conn:
        rows = conn.execute("SELECT link, url FROM maib.document_files WHERE content_type = 'application/pdf' AND path IS NULL "
                            "AND (%s::text[] IS NULL OR link = ANY(%s)) ORDER BY link", (links, links)).fetchall()
        conn.commit()
        print(f"maib_reports: {len(rows)} PDFs to download", flush=True)
        total = 0
        for i, (link, url) in enumerate(rows, 1):
            d = DIR / slug_of(link)
            d.mkdir(exist_ok=True)
            dest = d / re.sub(r"[^A-Za-z0-9._-]+", "_", urllib.parse.unquote(url.rsplit("/", 1)[-1]))[:150]
            try:
                # one source per report folder: PDFs in different reports can share a file name
                r = fetch.download(url, dest, source=f"maib_reports/{slug_of(link)}", timeout=180)
                if r.deferred:
                    print(f"  deferred {url}; nothing new this run", flush=True)
                    continue
                if r.path is None or not r.path.exists():
                    print(f"  skip {url}: not available", flush=True)
                    continue
                size = r.path.stat().st_size
            except Exception as e:  # noqa: BLE001
                print(f"  skip {url}: {type(e).__name__}", flush=True)
                continue
            total += size
            conn.execute("UPDATE maib.document_files SET bytes = %s, path = %s WHERE link = %s AND url = %s",
                         (size, str(dest), link, url))
            conn.commit()
            if i % 50 == 0:
                print(f"  {i}/{len(rows)} {total / 1e9:.2f} GB", flush=True)
        print(f"maib_reports: downloaded {total / 1e9:.2f} GB", flush=True)


def text(links: list[str] | None = None) -> None:
    from html import unescape
    with db.connect() as conn:
        for link, html in conn.execute("SELECT link, body_html FROM maib.documents WHERE body_html IS NOT NULL "
                                       "AND (%s::text[] IS NULL OR link = ANY(%s))", (links, links)).fetchall():
            t = unescape(re.sub(r"<[^>]+>", " ", html))
            t = re.sub(r"\s+", " ", t).strip()
            conn.execute("INSERT INTO maib.document_text (link, source, chars, text) VALUES (%s,'page',%s,%s) "
                         "ON CONFLICT (link, source) DO UPDATE SET chars = EXCLUDED.chars, text = EXCLUDED.text", (link, len(t), t))
        conn.commit()
        rows = conn.execute("""SELECT f.link, f.path FROM maib.document_files f WHERE f.path IS NOT NULL AND NOT EXISTS
                               (SELECT 1 FROM maib.document_text t WHERE t.link = f.link AND t.source = f.path)
                               AND (%s::text[] IS NULL OR f.link = ANY(%s))""", (links, links)).fetchall()
        conn.commit()
        print(f"maib_reports: {len(rows)} PDFs to read", flush=True)
        for i, (link, path) in enumerate(rows, 1):
            try:
                out = subprocess.run(["pdftotext", "-layout", path, "-"], capture_output=True, timeout=120).stdout.decode("utf-8", "replace")
            except Exception:  # noqa: BLE001
                continue
            out = out.replace("\x00", "")
            conn.execute("INSERT INTO maib.document_text (link, source, chars, pages, text) VALUES (%s,%s,%s,%s,%s) "
                         "ON CONFLICT (link, source) DO NOTHING", (link, path, len(out), out.count("\x0c"), out))
            conn.commit()
            if i % 100 == 0:
                print(f"  {i}/{len(rows)}", flush=True)


def status() -> None:
    with db.connect() as conn:
        print(conn.execute("SELECT format, count(*) FROM maib.documents GROUP BY 1 ORDER BY 2 DESC").fetchall())
        print(conn.execute("SELECT count(*), count(path), coalesce(sum(bytes),0)/1e9 FROM maib.document_files WHERE content_type = 'application/pdf'").fetchone())
        print(conn.execute("SELECT count(*), coalesce(sum(chars),0)/1e6 FROM maib.document_text").fetchone())
        print(conn.execute("SELECT kind, count(*) FROM maib.entities GROUP BY 1").fetchall())


# --- entities: Claude Haiku reads each document for the vessels, companies and people it names -------------------------
import hashlib                                             # noqa: E402
import os                                                  # noqa: E402
import threading                                           # noqa: E402
from concurrent.futures import ThreadPoolExecutor, as_completed   # noqa: E402

from loader import ntee                                    # noqa: E402
from loader.source import SourceDown

MODEL = os.environ.get("MAIB_MODEL", "claude-haiku-5-5")
HARD_STOP = float(os.environ.get("MAIB_HARD_STOP", "30"))
READ_CHARS = 60000
SYSTEM = """You read a marine accident investigation report (or a news item or study) from the UK Marine Accident Investigation
Branch. List what it names, using only the text:
- vessels: every vessel by name, with its IMO number (digits only, or ""), flag state (or "") and type (or "").
- companies: every company, authority or organisation, with its role: owner, manager, operator, charterer, employer, builder,
  designer, manufacturer, classification society, harbour authority, port, pilotage authority, coastguard, insurer, club, regulator,
  or other. Include shipyards, ports and harbour authorities. Do not list the MAIB itself.
- people: every individual named by name (not just by title like "the master"), with their role (master, owner, skipper, victim,
  surveyor, pilot, inspector, other). Many reports name no one: return an empty list then.
Spell names as written. One entry per entity."""
SCHEMA = {"type": "object", "additionalProperties": False, "required": ["vessels", "companies", "people"], "properties": {
    "vessels": {"type": "array", "items": {"type": "object", "additionalProperties": False, "required": ["name", "imo", "flag", "type"],
                "properties": {"name": {"type": "string"}, "imo": {"type": "string"}, "flag": {"type": "string"}, "type": {"type": "string"}}}},
    "companies": {"type": "array", "items": {"type": "object", "additionalProperties": False, "required": ["name", "role"],
                  "properties": {"name": {"type": "string"}, "role": {"type": "string"}}}},
    "people": {"type": "array", "items": {"type": "object", "additionalProperties": False, "required": ["name", "role"],
               "properties": {"name": {"type": "string"}, "role": {"type": "string"}}}}}}
_lock = threading.Lock()
_spent = 0.0


def _read(conn, link: str) -> str:
    row = conn.execute("SELECT title, description FROM maib.documents WHERE link = %s", (link,)).fetchone()
    t = conn.execute("SELECT text FROM maib.document_text WHERE link = %s ORDER BY chars DESC LIMIT 1", (link,)).fetchone()
    body = (t[0] if t else "") or ""
    return f"TITLE: {row[0]}\nSUMMARY: {row[1] or ''}\n\n{re.sub(r'[ \t]+', ' ', body)[:READ_CHARS]}"


def slugs() -> None:
    """A page slug per document: the last part of its GOV.UK path; when two documents share one, the later gets a short hash."""
    with db.connect() as conn:
        conn.execute("ALTER TABLE maib.documents ADD COLUMN IF NOT EXISTS slug text")
        used = {r[0] for r in conn.execute("SELECT slug FROM maib.documents WHERE slug IS NOT NULL").fetchall()}
        for link, in conn.execute("SELECT link FROM maib.documents WHERE slug IS NULL ORDER BY link").fetchall():
            base = re.sub(r"[^a-z0-9-]+", "-", link.rstrip("/").split("/")[-1].lower()) or "document"
            slug = base
            if slug in used:
                slug = f"{base}-{hashlib.md5(link.encode()).hexdigest()[:6]}"
            used.add(slug)
            conn.execute("UPDATE maib.documents SET slug = %s WHERE link = %s", (slug, link))
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS maib_doc_slug ON maib.documents (slug)")
        conn.commit()


def extract(limit=None, workers=4) -> None:
    global _spent
    from loader.recalls import core
    from loader.s1_people import person_key
    slugs()
    with db.connect() as conn:
        _spent = float(conn.execute("SELECT coalesce(sum(cost),0) FROM maib.extract_done").fetchone()[0]) \
            if conn.execute("SELECT to_regclass('maib.extract_done')").fetchone()[0] else 0.0
        conn.execute("""CREATE TABLE IF NOT EXISTS maib.extract_done (link text PRIMARY KEY, status text, cost numeric(10,5) DEFAULT 0,
                        at timestamptz DEFAULT now())""")
        links = [r[0] for r in conn.execute("""SELECT d.link FROM maib.documents d WHERE EXISTS (SELECT 1 FROM maib.document_text t WHERE t.link = d.link)
                        AND NOT EXISTS (SELECT 1 FROM maib.extract_done x WHERE x.link = d.link) ORDER BY d.published DESC""").fetchall()]
    links = links[:limit] if limit else links
    print(f"maib_reports: {len(links)} documents to read; spent ${_spent:.2f}, stop at ${HARD_STOP:.0f}", flush=True)

    def one(link):
        global _spent
        with _lock:
            if _spent >= HARD_STOP:
                return link, None, 0.0, "stopped"
        with db.connect() as c:
            user = _read(c, link)
        out, usage, err = ntee._post_anthropic(SYSTEM, user, 8000, SCHEMA, MODEL)
        cost = float(usage.get("cost") or 0)
        with _lock:
            _spent += cost
        return link, out, cost, err

    done = 0
    with db.connect() as conn, ThreadPoolExecutor(workers) as ex:
        for f in as_completed([ex.submit(one, l) for l in links]):
            link, out, cost, err = f.result()
            if err == "stopped":
                break
            if out is not None:
                conn.execute("DELETE FROM maib.entities WHERE link = %s", (link,))
                for v in out["vessels"]:
                    if v["name"].strip():
                        imo = re.sub(r"\D", "", v["imo"])[:7]
                        conn.execute("INSERT INTO maib.entities (link, kind, name, name_key, role, detail, model) VALUES (%s,'vessel',%s,%s,%s,%s,%s)",
                                     (link, v["name"][:120], ("imo" + imo) if len(imo) == 7 else v["name"].strip().upper()[:80],
                                      (v["type"] or "")[:80], " ".join(x for x in (f"IMO {imo}" if imo else "", v["flag"]) if x)[:80], MODEL))
                for c_ in out["companies"]:
                    if c_["name"].strip():
                        conn.execute("INSERT INTO maib.entities (link, kind, name, name_key, role, model) VALUES (%s,'company',%s,%s,%s,%s)",
                                     (link, c_["name"][:160], core(c_["name"]), (c_["role"] or "")[:60], MODEL))
                for p in out["people"]:
                    if p["name"].strip():
                        conn.execute("INSERT INTO maib.entities (link, kind, name, name_key, role, model) VALUES (%s,'person',%s,%s,%s,%s)",
                                     (link, p["name"][:120], person_key(p["name"]), (p["role"] or "")[:60], MODEL))
            conn.execute("INSERT INTO maib.extract_done (link, status, cost) VALUES (%s,%s,%s) ON CONFLICT (link) DO UPDATE SET status = EXCLUDED.status, cost = EXCLUDED.cost, at = now()",
                         (link, "ok" if out is not None else f"error {err}", cost))
            conn.commit()
            done += 1
            if done % 50 == 0:
                print(f"  {done}/{len(links)} spent ${_spent:.2f}", flush=True)


# --- cross-reference: companies to every FURP record kind (xref_names), people counted in the people index -----------
def match(links: list[str] | None = None) -> None:
    """Company entities -> xlinks rows (src maib_report, dst listed public-company and lobbying kinds) by name core. Name-only matches to US
    nonprofits, trademarks and plan sponsors are NOT made: "Guiding Light Limited" (UK) is not "Guiding Light Inc" (US). UK companies are
    matched by loader.maib_rules ukmatch against Companies House."""
    with db.connect() as conn:
        slugs()
        conn.execute("DELETE FROM xlinks WHERE linker = 'maib' AND (%s::text[] IS NULL OR src_key IN "
                     "(SELECT slug FROM maib.documents WHERE link = ANY(%s)))", (links, links))
        conn.execute("""INSERT INTO xlinks (src_kind, src_key, src_name, src_state, dst_kind, dst_key, dst_name, how, linker)
            SELECT DISTINCT ON (d.slug, x.kind, x.key) 'maib_report', d.slug, left(d.title, 160), NULL, x.kind, x.key, x.name,
                   'company named in the report as ' || coalesce(nullif(e.role, ''), 'a party') || ' (' || e.name || '; name match)', 'maib'
            FROM maib.entities e JOIN maib.documents d USING (link)
            JOIN xref_names x ON x.core = e.name_key
            WHERE e.kind = 'company' AND length(e.name_key) >= 6 AND x.kind IN ('sec','ipo_company','lda_client','lda_registrant','fara_registrant','fara_principal')
              AND (SELECT count(*) FROM xref_names y WHERE y.core = e.name_key) <= 12
              AND (%s::text[] IS NULL OR d.link = ANY(%s))
            ON CONFLICT DO NOTHING""", (links, links))
        n = conn.execute("SELECT count(*) FROM xlinks WHERE linker = 'maib'").fetchone()[0]
        conn.commit()
        print(f"maib_reports: {n} company links written to xlinks", flush=True)


if __name__ == "__main__":
    cmd = sys.argv[1]
    if cmd == "extract":
        extract(int(sys.argv[2]) if len(sys.argv) > 2 else None)
    elif cmd == "match":
        match()
    else:
        {"list": list_docs, "download": download, "text": text, "status": status, "slugs": slugs}[cmd]()
