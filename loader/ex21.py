"""SEC Exhibit 21: subsidiaries of public companies (owner request 2026-12-07: corporate subsidiaries and ownership).

For every SEC filer whose latest 10-K was filed since 2020 (sec_fin_subs), fetch that filing's index page, find the EX-21 exhibit,
and read its list of subsidiaries (name and, where listed, state or country of organization). Source: SEC EDGAR, public domain.
SEC fair access: the User-Agent the other SEC loaders send (loader/sec.py), one request at a time, at most 4 requests a second.
Exhibit 21 is free text: names are read by rule (table rows, or lines split on runs of spaces), so each list is a best reading of the
exhibit, labeled as such on the page; the filing link is always shown.

Schema ex21:  filings (one row per 10-K tried), subs (one row per subsidiary line).

  python -m loader.ex21 run [--limit N]    fetch what is not yet fetched (resumable), newest filers first
  python -m loader.ex21 refresh            re-check filers whose latest 10-K is newer than the one stored, then run
  python -m loader.ex21 status
"""
from __future__ import annotations

import re
import sys
import time
import urllib.error
import urllib.request

import lxml.html

from loader import db
from loader.recalls import core
from loader.sec import USER_AGENT

BASE = "https://www.sec.gov/Archives/edgar/data/"
PAUSE = 0.28
DDL = """
CREATE SCHEMA IF NOT EXISTS ex21;
CREATE TABLE IF NOT EXISTS ex21.filings (cik text NOT NULL, adsh text NOT NULL, filed date, exhibit text, url text, n integer, status text,
    fetched timestamptz DEFAULT now(), PRIMARY KEY (cik, adsh));
CREATE TABLE IF NOT EXISTS ex21.subs (cik text NOT NULL, adsh text NOT NULL, name text NOT NULL, jurisdiction text, core text, line integer);
CREATE INDEX IF NOT EXISTS ex21_subs_cik ON ex21.subs (cik);
CREATE INDEX IF NOT EXISTS ex21_subs_core ON ex21.subs (core);
CREATE INDEX IF NOT EXISTS ex21_subs_trgm ON ex21.subs USING gin (lower(name) gin_trgm_ops);
"""
HEADER = re.compile(r"\b(subsidiar|jurisdiction|name of|state or other|percent|owned|exhibit|organized|incorporat|registrant|as of|pursuant|"
                    r"the following|omitted|significant|list of|direct|indirect|ownership|domicile|country)\b", re.I)
SPLIT = re.compile(r"\s{2,}|\t|\.{3,}|\s-{2,}\s")


def get(url: str) -> bytes | None:
    for i in range(3):
        try:
            time.sleep(PAUSE)
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity"})
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code in (403, 404):
                return None
            time.sleep(5 * (i + 1))
        except Exception:  # noqa: BLE001
            time.sleep(5 * (i + 1))
    return None


def exhibit_url(cik: str, adsh: str) -> tuple[str | None, str | None]:
    raw = get(f"{BASE}{int(cik)}/{adsh.replace('-', '')}/{adsh}-index.htm")
    if not raw:
        return None, None
    doc = lxml.html.fromstring(raw)
    best = None
    for tr in doc.xpath("//table[contains(@class,'tableFile')]//tr"):
        tds = tr.xpath("./td")
        if len(tds) < 4:
            continue
        typ = tds[3].text_content().strip().upper()
        if typ.startswith("EX-21"):
            href = tds[2].xpath(".//a/@href")
            if href:
                u = href[0]
                u = re.sub(r"^/ix\?doc=", "", u)          # inline XBRL viewer links
                cand = ("https://www.sec.gov" + u if u.startswith("/") else u, typ)
                if best is None or typ == "EX-21" or typ == "EX-21.1":
                    best = cand
    return best if best else (None, None)


def clean(s: str) -> str:
    s = re.sub(r"\s+", " ", (s or "").replace("\xa0", " ")).strip(" \t,;:*-•·")
    return re.sub(r"^\.+\s*", "", s)


def parse(raw: bytes) -> list[tuple[str, str | None]]:
    try:
        doc = lxml.html.fromstring(raw)
    except Exception:  # noqa: BLE001
        return []
    out, seen = [], set()

    def add(name: str, juris: str | None) -> None:
        name = clean(name)
        if not (3 <= len(name) <= 150) or not re.search(r"[A-Za-z]{3}", name) or HEADER.search(name) and len(name) < 60 and " " in name and name.lower().split()[0] in ("name", "subsidiaries", "subsidiary", "jurisdiction"):
            return
        if HEADER.search(name) and not re.search(r"\b(inc|llc|ltd|corp|co|lp|plc|gmbh|sa|bv|ag|limited|company|holdings|partners)\b", name, re.I):
            return
        legal = re.search(r"\b(inc|llc|l\.l\.c|ltd|limited|corp|corporation|co|company|lp|l\.p|llp|plc|gmbh|s\.?a|b\.?v|ag|n\.?v|s\.?r\.?l|sarl|pte|holdings|partners|"
                          r"partnership|trust|fund|bank|kg|oy|ab|as|a/s|spa|s\.p\.a|kft|sp\. z o\.o|pty|sdn bhd|k\.k|kk|gk|s\.a\.s|sas|ehf|ou)\b", name, re.I)
        if re.match(r"(list of |the )?subsidiar|exhibit|^name\b|^jurisdiction|^state or |^country of|^place of", name, re.I) or name[0].islower() or re.search(r"\.(htm|html|txt)$", name, re.I) or (not legal and (name.count(" ") < 1 or name.isupper() and name.count(" ") < 2)):
            return
        key = name.lower()
        if key in seen:
            return
        seen.add(key)
        j = clean(juris) if juris else None
        out.append((name, j[:60] if j and len(j) <= 60 and not re.search(r"\d{3}", j) else None))

    rows = doc.xpath("//tr")
    if rows:
        for tr in rows:
            cells = [clean(td.text_content()) for td in tr.xpath("./td|./th")]
            cells = [c for c in cells if c]
            if cells:
                add(cells[0], cells[1] if len(cells) > 1 else None)
    if len(out) < 3:  # a plain text exhibit (or one built of paragraphs)
        out, seen = [], set()
        text = doc.text_content()
        for line in re.split(r"[\r\n]+", text):
            parts = [p for p in SPLIT.split(line.strip()) if p.strip()]
            if parts:
                add(parts[0], parts[-1] if len(parts) > 1 else None)
    return out[:1500]


def run(limit: int = 0, part: tuple[int, int] = (0, 1)) -> None:
    conn = db.connect()
    conn.execute(DDL)
    conn.commit()
    todo = conn.execute("""
        SELECT DISTINCT ON (s.cik) s.cik, s.adsh, s.filed FROM sec_fin_subs s
        WHERE s.form IN ('10-K', '10-K/A', '10-KT') AND s.filed >= '2020-01-01'
          AND NOT EXISTS (SELECT 1 FROM ex21.filings f WHERE f.cik = s.cik AND f.adsh = s.adsh)
        ORDER BY s.cik, s.filed DESC""").fetchall()
    todo = [r for r in todo if int(r[0]) % part[1] == part[0]]      # --part i/n: workers share the list by CIK
    todo.sort(key=lambda r: r[2], reverse=True)
    if limit:
        todo = todo[:limit]
    print(len(todo), "filings to read", flush=True)
    for i, (cik, adsh, filed) in enumerate(todo):
        url, typ = exhibit_url(cik, adsh)
        subs, status = [], "no exhibit 21"
        if url:
            raw = get(url)
            if raw:
                subs = parse(raw)
                status = "ok" if subs else "unreadable"
            else:
                status = "exhibit not fetched"
        with conn.transaction():
            conn.execute("""INSERT INTO ex21.filings (cik, adsh, filed, exhibit, url, n, status) VALUES (%s,%s,%s,%s,%s,%s,%s)
                            ON CONFLICT (cik, adsh) DO UPDATE SET exhibit=EXCLUDED.exhibit, url=EXCLUDED.url, n=EXCLUDED.n, status=EXCLUDED.status, fetched=now()""",
                         (cik, adsh, filed, typ, url, len(subs), status))
            conn.execute("DELETE FROM ex21.subs WHERE cik = %s", (cik,))
            if subs:
                with conn.cursor() as cur:
                    cur.executemany("INSERT INTO ex21.subs (cik, adsh, name, jurisdiction, core, line) VALUES (%s,%s,%s,%s,%s,%s)",
                                    [(cik, adsh, n, j, (core(n) or "")[:200] or None, k) for k, (n, j) in enumerate(subs)])
        conn.commit()
        if i % 200 == 0:
            print(i, cik, status, len(subs), flush=True)
    print("done", flush=True)


def status() -> None:
    conn = db.connect()
    try:
        print(conn.execute("SELECT status, count(*), sum(n) FROM ex21.filings GROUP BY 1 ORDER BY 2 DESC").fetchall())
        print(conn.execute("SELECT count(*), count(DISTINCT cik) FROM ex21.subs").fetchone())
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        print("not loaded", str(e)[:80])


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd in ("run", "refresh"):
        i, _, n = (sys.argv[sys.argv.index("--part") + 1] if "--part" in sys.argv else "0/1").partition("/")
        run(int(sys.argv[sys.argv.index("--limit") + 1]) if "--limit" in sys.argv else 0, (int(i), int(n)))
    else:
        status()
