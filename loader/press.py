"""Press-release repository (owner request 2026-12-08, joint with newsX). Pilot: green and environmental organizations.

Schema press (shared database):
  sources    where releases come from: an organization's RSS feed or press room, or a public wire feed (kind feed | room | wire | email)
  releases   one row per release (deduplicated across email, feed and wire); the CURRENT text
  versions   every version of every release, never deleted: a later edit or removal at the source keeps the earlier text here
  emails     every inbound message kept whole (sender, date, subject, text, html, links, attachment list)
  contacts, people, topics, claims, xrefs   what is extracted from each release, and what it links to in FURP

Fetching: a fixed User-Agent that names FURP, one request at a time, at least 1.5 s between requests to the same host, conditional GETs
(ETag / Last-Modified), robots.txt honored for press-room pages. Releases are published by their authors for the press; each page links the
original and says where and when it was received. Extraction is by rule (no paid model): it is a reading, labeled as such.

  python -m loader.press init                 create the tables
  python -m loader.press seed                 load the pilot list (loader/press_pilot.py) and the wire feeds
  python -m loader.press discover [--all]     find each pilot organization's RSS feed or press room (new ones only unless --all)
  python -m loader.press crawl [--limit N]    fetch every active source that is due (6 h), add and extract
  python -m loader.press xref                 (re)link releases to FURP organizations and data
  python -m loader.press nightly              crawl, extract, xref
  python -m loader.press status
"""
from __future__ import annotations

import hashlib
import html as htmllib
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import lxml.etree as ET
import lxml.html

from loader import db

UA = "FURP research (+https://furp.org)"
PAUSE = 1.5
DDL = """
CREATE SCHEMA IF NOT EXISTS press;
CREATE TABLE IF NOT EXISTS press.sources (id serial PRIMARY KEY, name text NOT NULL, domain text, kind text NOT NULL, url text, feed_url text,
    how text, topic text, ein text, active boolean DEFAULT true, etag text, last_modified text, last_fetch timestamptz, last_status text,
    discovered timestamptz, n_releases integer DEFAULT 0, UNIQUE (name, kind));
CREATE TABLE IF NOT EXISTS press.releases (id bigserial PRIMARY KEY, org_name text NOT NULL, org_norm text, ein text, source_id integer, via text NOT NULL,
    title text NOT NULL, title_norm text, url text, published timestamptz, first_seen timestamptz DEFAULT now(), body text, version integer DEFAULT 1,
    hidden boolean DEFAULT false, tsv tsvector, dedupe_key text UNIQUE, extracted boolean DEFAULT false);
CREATE INDEX IF NOT EXISTS press_rel_pub ON press.releases (published DESC NULLS LAST) WHERE NOT hidden;
CREATE INDEX IF NOT EXISTS press_rel_org ON press.releases (org_norm);
CREATE INDEX IF NOT EXISTS press_rel_tsv ON press.releases USING gin (tsv);
CREATE INDEX IF NOT EXISTS press_rel_url ON press.releases (url);
CREATE TABLE IF NOT EXISTS press.versions (id bigserial PRIMARY KEY, release_id bigint NOT NULL, version integer NOT NULL, seen timestamptz DEFAULT now(),
    title text, body text, body_hash text, via text, UNIQUE (release_id, body_hash));
CREATE TABLE IF NOT EXISTS press.emails (id bigserial PRIMARY KEY, received timestamptz DEFAULT now(), message_id text UNIQUE, from_name text, from_addr text,
    to_addr text, subject text, sent timestamptz, text_body text, html_body text, links jsonb, attachments jsonb, kind text, release_id bigint, note text);
CREATE TABLE IF NOT EXISTS press.contacts (release_id bigint NOT NULL, name text, email text, phone text, role text);
CREATE TABLE IF NOT EXISTS press.people (release_id bigint NOT NULL, name text NOT NULL, name_norm text, role text, org text);
CREATE TABLE IF NOT EXISTS press.topics (release_id bigint NOT NULL, topic text NOT NULL);
CREATE TABLE IF NOT EXISTS press.claims (release_id bigint NOT NULL, sentence text, number numeric, unit text, kind text, flag text);
CREATE TABLE IF NOT EXISTS press.xrefs (release_id bigint NOT NULL, kind text, key text, label text, url text, confidence text, note text);
CREATE INDEX IF NOT EXISTS press_contacts_rel ON press.contacts (release_id);
CREATE INDEX IF NOT EXISTS press_people_rel ON press.people (release_id);
CREATE INDEX IF NOT EXISTS press_people_norm ON press.people (name_norm);
CREATE INDEX IF NOT EXISTS press_topics_rel ON press.topics (release_id);
CREATE INDEX IF NOT EXISTS press_topics_topic ON press.topics (topic);
CREATE INDEX IF NOT EXISTS press_claims_rel ON press.claims (release_id);
CREATE INDEX IF NOT EXISTS press_xrefs_rel ON press.xrefs (release_id);
"""

_last_hit: dict[str, float] = {}
_robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}


def norm(s: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def http(url: str, etag: str | None = None, modified: str | None = None, timeout: int = 40) -> tuple[int, bytes, dict]:
    """(status, body, headers). 304 and errors come back as a status with an empty body; never raises."""
    host = urllib.parse.urlparse(url).netloc
    wait = PAUSE - (time.time() - _last_hit.get(host, 0))
    if wait > 0:
        time.sleep(wait)
    _last_hit[host] = time.time()
    h = {"User-Agent": UA, "Accept": "application/rss+xml, application/atom+xml, application/xml, text/html;q=0.9, */*;q=0.5", "Accept-Encoding": "identity"}
    if etag:
        h["If-None-Match"] = etag
    if modified:
        h["If-Modified-Since"] = modified
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout) as r:
            return r.status, r.read(6_000_000), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, b"", dict(e.headers or {})
    except Exception:  # noqa: BLE001
        return 0, b"", {}


def allowed(url: str) -> bool:
    p = urllib.parse.urlparse(url)
    base = f"{p.scheme}://{p.netloc}"
    if base not in _robots:
        rp = urllib.robotparser.RobotFileParser()
        st, body, _ = http(base + "/robots.txt", timeout=15)
        if st == 200:
            rp.parse(body.decode("utf-8", "replace").splitlines())
            _robots[base] = rp
        else:
            _robots[base] = None                      # no robots.txt: allowed
    rp = _robots[base]
    return True if rp is None else rp.can_fetch(UA, url) or rp.can_fetch("*", url)


# --- text -------------------------------------------------------------------------------------------------------------

_DROP = ("script", "style", "nav", "header", "footer", "aside", "form", "noscript", "svg", "iframe", "button")


def html_text(raw: str | bytes) -> str:
    """The readable text of an HTML page or fragment: the article body if there is one, paragraphs separated by blank lines."""
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    try:
        doc = lxml.html.fromstring(raw)
    except Exception:  # noqa: BLE001
        return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", raw)).strip()
    for bad in doc.xpath("|".join(f"//{t}" for t in _DROP)):
        bad.getparent().remove(bad) if bad.getparent() is not None else None
    node = None
    for xp in ("//article", "//*[@itemprop='articleBody']", "//main", "//*[contains(@class,'release') or contains(@class,'article') or contains(@class,'entry-content') or contains(@class,'post-content') or contains(@class,'node-content')]"):
        found = doc.xpath(xp)
        if found:
            node = max(found, key=lambda n: len(n.text_content()))
            if len(node.text_content()) > 300:
                break
    node = node if node is not None else doc
    parts = []
    for el in node.iter("h1", "h2", "h3", "h4", "p", "li", "blockquote", "div"):
        if el.tag == "div" and any(c.tag in ("p", "div", "li", "h1", "h2", "h3") for c in el):
            continue
        t = re.sub(r"\s+", " ", el.text_content().replace("\xa0", " ")).strip()
        if t and (not parts or t != parts[-1]):
            parts.append(t)
    text = "\n\n".join(parts)
    return text if len(text) > 40 else re.sub(r"\s+", " ", node.text_content()).strip()


# --- feeds ------------------------------------------------------------------------------------------------------------

def _date(s: str | None) -> datetime | None:
    if not s:
        return None
    s = s.strip()
    try:
        d = parsedate_to_datetime(s)
    except Exception:  # noqa: BLE001
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except Exception:  # noqa: BLE001
            return None
    if d is None:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def parse_feed(raw: bytes) -> list[dict]:
    """RSS 2.0 and Atom entries: title, link, published, summary (html), content (html)."""
    try:
        root = ET.fromstring(raw, ET.XMLParser(recover=True, resolve_entities=False, huge_tree=False))
    except Exception:  # noqa: BLE001
        return []
    if root is None:
        return []
    out = []

    def tx(el, *names):
        for n in names:
            for e in el.iter():
                if isinstance(e.tag, str) and ET.QName(e).localname == n and (e.text or "").strip():
                    return e.text.strip()
        return None
    for el in root.iter():
        if not isinstance(el.tag, str):
            continue
        ln = ET.QName(el).localname
        if ln not in ("item", "entry"):
            continue
        link = None
        for c in el:
            if isinstance(c.tag, str) and ET.QName(c).localname == "link":
                link = c.get("href") or (c.text or "").strip() or link
                if c.get("rel") in (None, "alternate") and link:
                    break
        out.append({"title": htmllib.unescape(tx(el, "title") or "").strip(), "link": link, "published": _date(tx(el, "pubDate", "published", "updated", "date")),
                    "summary": tx(el, "description", "summary"), "content": tx(el, "encoded", "content"), "guid": tx(el, "guid", "id")})
    return [i for i in out if i["title"]]


# --- the repository ---------------------------------------------------------------------------------------------------

def add_release(conn, *, org_name: str, title: str, body: str, via: str, url: str | None = None, published: datetime | None = None,
                source_id: int | None = None, ein: str | None = None) -> tuple[int, str]:
    """Insert or update one release. Dedupe on (organization, title): the same release arriving by email and by feed is one row; a changed
    text becomes a new version (older ones are kept). Returns (id, 'new' | 'version' | 'same')."""
    cur = conn.cursor(row_factory=__import__("psycopg").rows.tuple_row)
    body = (body or "").strip()
    tn = norm(title)[:300]
    on = norm(org_name)
    key = hashlib.sha1(f"{on}|{tn}".encode()).hexdigest()
    bh = hashlib.sha1(re.sub(r"\s+", " ", body).encode()).hexdigest()
    row = cur.execute("SELECT id, version, body FROM press.releases WHERE dedupe_key = %s", (key,)).fetchone()
    if row is None and url:
        row = cur.execute("SELECT id, version, body FROM press.releases WHERE url = %s LIMIT 1", (url,)).fetchone()
    if row:
        rid, ver, old = row[0], row[1], row[2] or ""
        have = cur.execute("SELECT 1 FROM press.versions WHERE release_id = %s AND body_hash = %s", (rid, bh)).fetchone()
        if have or re.sub(r"\s+", " ", old).strip() == re.sub(r"\s+", " ", body):
            return rid, "same"
        if len(body) < 0.5 * len(old):               # a shorter body (a summary, a stub) never replaces the full text
            cur.execute("INSERT INTO press.versions (release_id, version, title, body, body_hash, via) VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                         (rid, ver + 1, title, body, bh, via))
            return rid, "version"
        cur.execute("""UPDATE press.releases SET body = %s, version = %s, title = %s, tsv = to_tsvector('english', %s || ' ' || %s), extracted = false
                        WHERE id = %s""", (body, ver + 1, title, title, body, rid))
        cur.execute("INSERT INTO press.versions (release_id, version, title, body, body_hash, via) VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                     (rid, ver + 1, title, body, bh, via))
        return rid, "version"
    rid = cur.execute("""INSERT INTO press.releases (org_name, org_norm, ein, source_id, via, title, title_norm, url, published, body, tsv, dedupe_key)
                          VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s, to_tsvector('english', %s || ' ' || %s), %s) RETURNING id""",
                       (org_name[:300], on, ein, source_id, via, title[:500], tn, url, published, body, title, body, key)).fetchone()[0]
    cur.execute("INSERT INTO press.versions (release_id, version, title, body, body_hash, via) VALUES (%s,1,%s,%s,%s,%s)", (rid, title, body, bh, via))
    return rid, "new"


WIRE_KEYWORDS = re.compile(r"\b(environment\w*|climate|sustainab\w*|renewable\w*|clean (?:energy|power|air|water)|solar|wind (?:power|farm|energy|turbine)|"
                           r"carbon|emission\w*|conservation|wildlife|biodiversity|pollution|greenhouse|decarboni\w*|net[- ]zero|esg|electric vehicle\w*|"
                           r"energy (?:transition|storage|efficiency)|recycl\w*|water quality|forest\w*|ocean\w*)\b", re.I)


def crawl_source(conn, s: dict) -> int:
    """Fetch one source and add its new releases. Returns the number added or updated."""
    url = s["feed_url"] or s["url"]
    if not url:
        return 0
    st, body, hdr = http(url, s["etag"], s["last_modified"])
    conn.execute("UPDATE press.sources SET last_fetch = now(), last_status = %s, etag = coalesce(%s, etag), last_modified = coalesce(%s, last_modified) WHERE id = %s",
                 (str(st), hdr.get("ETag"), hdr.get("Last-Modified"), s["id"]))
    conn.commit()
    if st != 200 or not body:
        return 0
    items = parse_feed(body) if s["feed_url"] else room_items(url, body)
    n = 0
    for it in items[:40]:
        text = ""
        if it.get("content"):
            text = html_text(it["content"])
        if len(text) < 500 and it.get("link"):
            known = conn.execute("SELECT 1 FROM press.releases WHERE url = %s", (it["link"],)).fetchone()
            if not known and allowed(it["link"]):
                st2, page, _ = http(it["link"])
                if st2 == 200:
                    t2 = html_text(page)
                    if len(t2) > len(text):
                        text = t2
        if len(text) < 200 and it.get("summary"):
            text = max(text, html_text(it["summary"]), key=len)
        if s["kind"] == "wire" and not WIRE_KEYWORDS.search(it["title"] + " " + (text[:1500] or "")):
            continue
        if not text:
            continue
        org = s["name"] if s["kind"] != "wire" else (_wire_org(text) or "Wire release")
        rid, res = add_release(conn, org_name=org, title=it["title"], body=text, via=("wire" if s["kind"] == "wire" else "feed"), url=it.get("link"),
                               published=it.get("published"), source_id=s["id"], ein=s.get("ein") if s["kind"] != "wire" else None)
        n += res != "same"
        conn.commit()
    conn.execute("UPDATE press.sources SET n_releases = (SELECT count(*) FROM press.releases WHERE source_id = %s) WHERE id = %s", (s["id"], s["id"]))
    conn.commit()
    return n


def _wire_org(text: str) -> str | None:
    """Wire releases open with a dateline: 'CITY, ST, Date /PRNewswire/ -- Organization ...' or '(GLOBE NEWSWIRE) -- Organization ...'."""
    m = re.search(r"(?:/PRNewswire/|/BUSINESS WIRE/|\(GLOBE NEWSWIRE\)|\(BUSINESS WIRE\)|PRNewswire)\s*[-—–:]+\s*([A-Z][^,.\n]{2,80}?)(?:,|\s+\(|\s+today|\s+announced|\s+is\b|\s+has\b)", text[:800])
    return m.group(1).strip() if m else None


def room_items(page_url: str, raw: bytes) -> list[dict]:
    """A press room with no feed: the page's links that look like releases (a dated path, or 'press'/'news'/'release' in it), newest first as listed."""
    try:
        doc = lxml.html.fromstring(raw)
        doc.make_links_absolute(page_url)
    except Exception:  # noqa: BLE001
        return []
    base = urllib.parse.urlparse(page_url)
    out, seen = [], set()
    for a in doc.xpath("//a[@href]"):
        href = a.get("href").split("#")[0]
        t = re.sub(r"\s+", " ", a.text_content()).strip()
        p = urllib.parse.urlparse(href)
        if p.netloc != base.netloc or href == page_url or href in seen or len(t) < 25 or len(t) > 220:
            continue
        if re.search(r"/(press|news|release|media|statement|story|stories|2\d{3})", p.path, re.I) and p.path.rstrip("/") != base.path.rstrip("/") and not p.path.endswith((".pdf", ".jpg", ".png")):
            seen.add(href)
            out.append({"title": t, "link": href, "published": None, "summary": None, "content": None})
    return out[:25]


# --- discovery of each pilot organization's feed or press room ----------------------------------------------------------

FEED_PATHS = ["/feed", "/rss", "/rss.xml", "/feed.xml", "/news/feed", "/press/feed", "/press-releases/feed", "/newsroom/feed", "/news/rss", "/press-releases/rss.xml",
              "/media/feed", "/blog/feed", "/about/news/feed", "/newsroom/press-releases/feed", "/press-room/feed", "/news-and-stories/feed"]
ROOM_PATHS = ["/press", "/press-releases", "/newsroom", "/news", "/media", "/press-room", "/media-center", "/about/press", "/about/news", "/news-and-events",
              "/newsroom/press-releases", "/media/press-releases", "/about-us/press", "/press-center", "/newsroom/news-releases", "/news/press-releases"]


def discover(domain: str) -> dict:
    """{'feed_url', 'url', 'how'}: the best RSS/Atom feed (by how press-like its items look) and the press-room page, if any."""
    out = {"feed_url": None, "url": None, "how": "none found"}
    base = f"https://{domain}"
    cands: list[str] = []
    st, home, _ = http(base + "/")
    if st != 200:
        st, home, _ = http(f"https://www.{domain}/")
        base = f"https://www.{domain}"
        if st != 200:
            out["how"] = f"site not reachable ({st})"
            return out
    try:
        doc = lxml.html.fromstring(home)
        doc.make_links_absolute(base + "/")
        for l in doc.xpath("//link[@rel='alternate'][contains(@type,'rss') or contains(@type,'atom')]"):
            cands.append(l.get("href"))
        press_links = [a.get("href") for a in doc.xpath("//a[@href]") if re.search(r"press|newsroom|media|news", (a.text_content() or "") + " " + (a.get("href") or ""), re.I)]
    except Exception:  # noqa: BLE001
        press_links = []
    cands += [base + p for p in FEED_PATHS]
    best, best_score = None, 0
    for c in dict.fromkeys(x for x in cands if x):
        st, raw, _ = http(c, timeout=25)
        if st != 200 or not raw[:300].lstrip().startswith((b"<?xml", b"<rss", b"<feed", b"<rdf", b"<RSS")) and b"<item" not in raw[:5000] and b"<entry" not in raw[:5000]:
            continue
        items = parse_feed(raw)
        if len(items) < 2:
            continue
        score = len(items) + sum(3 for i in items[:10] if re.search(r"press|release|announce|statement|new report|today", (i["title"] or "") + " " + (i["link"] or ""), re.I))
        score += 10 if re.search(r"press|news|release", c, re.I) else 0
        if score > best_score:
            best, best_score = c, score
    if best:
        out["feed_url"] = best
        out["how"] = "RSS feed"
    for p in dict.fromkeys([urllib.parse.urljoin(base + "/", h) for h in press_links[:12]] + [base + p for p in ROOM_PATHS]):
        if urllib.parse.urlparse(p).netloc.split(".")[-2:] != urllib.parse.urlparse(base).netloc.split(".")[-2:]:
            continue
        st, raw, _ = http(p, timeout=25)
        if st == 200 and len(room_items(p, raw)) >= 3:
            out["url"] = p
            if not out["feed_url"]:
                out["how"] = "press room page (no feed found)"
            else:
                out["how"] = "RSS feed and press room page"
            break
    if out["how"] == "none found":
        out["how"] = "no feed or press room found: email list or manual"
    return out


# --- driver -----------------------------------------------------------------------------------------------------------

def init() -> None:
    conn = db.connect()
    conn.execute(DDL)
    conn.commit()
    print("press schema ready")


def seed() -> None:
    from loader.press_pilot import PILOT, WIRES
    conn = db.connect()
    conn.execute(DDL)
    for name, domain, topic in PILOT:
        conn.execute("""INSERT INTO press.sources (name, domain, kind, topic, how) VALUES (%s,%s,'feed',%s,'not yet discovered')
                        ON CONFLICT (name, kind) DO UPDATE SET domain = EXCLUDED.domain, topic = EXCLUDED.topic""", (name, domain, topic))
    for name, url in WIRES:
        conn.execute("""INSERT INTO press.sources (name, domain, kind, url, feed_url, how, topic) VALUES (%s,%s,'wire',%s,%s,'public wire RSS feed','environment, energy, sustainability')
                      ON CONFLICT (name, kind) DO UPDATE SET feed_url = EXCLUDED.feed_url""", (name, urllib.parse.urlparse(url).netloc, url, url))
    conn.commit()
    print("seeded", conn.execute("SELECT kind, count(*) FROM press.sources GROUP BY 1").fetchall())


def run_discover(everything: bool = False) -> None:
    from concurrent.futures import ThreadPoolExecutor
    conn = db.connect()
    rows = conn.execute("""SELECT id, name, domain FROM press.sources WHERE kind = 'feed' AND domain IS NOT NULL
                           AND (%s OR discovered IS NULL) ORDER BY id""", (everything,)).fetchall()

    def one(row):
        sid, name, domain = row
        try:
            r = discover(domain)
        except Exception as e:  # noqa: BLE001
            r = {"feed_url": None, "url": None, "how": "discovery error " + type(e).__name__}
        c = db.connect(autocommit=True)
        c.execute("UPDATE press.sources SET feed_url = %s, url = %s, how = %s, discovered = now(), active = (%s OR %s) WHERE id = %s",
                  (r["feed_url"], r["url"], r["how"], bool(r["feed_url"]), bool(r["url"]), sid))
        c.close()
        print(f"{name}: {r['how']} {r['feed_url'] or r['url'] or ''}", flush=True)
    with ThreadPoolExecutor(8) as ex:
        list(ex.map(one, rows))


def run_crawl(limit: int = 0, hours: int = 6) -> None:
    conn = db.connect()
    conn.row_factory = __import__("psycopg").rows.dict_row
    rows = conn.execute("""SELECT * FROM press.sources WHERE active AND (feed_url IS NOT NULL OR url IS NOT NULL)
                           AND (last_fetch IS NULL OR last_fetch < now() - make_interval(hours => %s)) ORDER BY last_fetch NULLS FIRST""", (hours,)).fetchall()
    if limit:
        rows = rows[:limit]
    tot = 0
    for s in rows:
        try:
            n = crawl_source(conn, s)
        except Exception as e:  # noqa: BLE001
            conn.rollback()
            conn.execute("UPDATE press.sources SET last_status = %s WHERE id = %s", ("error " + type(e).__name__, s["id"]))
            conn.commit()
            n = 0
        tot += n
        print(f"{s['name']}: {n}", flush=True)
    print("releases added or updated:", tot)


def status() -> None:
    conn = db.connect()
    try:
        print(conn.execute("SELECT kind, count(*), count(*) FILTER (WHERE active) FROM press.sources GROUP BY 1").fetchall())
        print(conn.execute("SELECT via, count(*), min(published)::date, max(published)::date FROM press.releases GROUP BY 1").fetchall())
        print(conn.execute("SELECT (SELECT count(*) FROM press.versions), (SELECT count(*) FROM press.emails)").fetchone())
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        print("not loaded", str(e)[:80])


def nightly() -> None:
    from loader import press_extract
    run_crawl()
    press_extract.run()


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "init":
        init()
    elif cmd == "seed":
        seed()
    elif cmd == "discover":
        run_discover("--all" in sys.argv)
    elif cmd == "crawl":
        run_crawl(int(sys.argv[sys.argv.index("--limit") + 1]) if "--limit" in sys.argv else 0)
    elif cmd == "xref":
        from loader import press_extract
        press_extract.run(force_xref=True)
    elif cmd == "nightly":
        nightly()
    else:
        status()
