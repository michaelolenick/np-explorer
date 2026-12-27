"""People and entities named in SEC resale registration statements (owner, 2026-12-11).

Every "Selling Stockholders / Securityholders / Shareholders" table in S-1, S-3, F-1, F-3 (and /A), POSASR, POS AM and
424B filings is read by deterministic code (lxml + regular expressions) into sellers.holders: the name as written, shares owned
before, shares offered, shares after, percent, footnote text, issuer, CIK, form, filing date, accession and the sec.gov URL.
People named in the footnotes (managing member, general partner, voting and dispositive power ...) go to sellers.footnote_people.
No AI. SEC fair access: filing documents come through loader.fetch (one request at a time per host, paced to the SEC's 10 a second, shared User-Agent); index and submissions files still use loader.sec.

  python -m loader.sellers cik 1946573            one issuer (submissions API), all resale forms
  python -m loader.sellers index [--from 2026Q4] [--to 2001Q1] [--workers 2]   quarterly form indexes, newest first, resumable
  python -m loader.sellers url URL [--cik N]       parse one filing document (prints rows, writes nothing with --dry)
  python -m loader.sellers update                  NIGHTLY: only filings in EDGAR's daily indexes since the last good check (exit 9: nothing new)
  python -m loader.sellers status
"""
from __future__ import annotations

import argparse
import datetime as dt
import gzip
import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from loader import db, fetch, sec
from loader.property_common import norm

FORMS = {"S-1", "S-1/A", "S-3", "S-3/A", "S-3ASR", "POSASR", "POS AM", "424B1", "424B3", "424B4", "424B7",
         "F-1", "F-1/A", "F-3", "F-3/A", "F-3ASR", "SB-2", "SB-2/A", "S-11", "S-11/A", "S-4", "S-4/A", "POS EX"}
RAW = Path(os.environ.get("SELLERS_RAW", "/bulk/sellers/raw"))
MAX_BYTES = 40_000_000

DDL = """
CREATE SCHEMA IF NOT EXISTS sellers;
CREATE TABLE IF NOT EXISTS sellers.filings (
  accession text PRIMARY KEY, cik bigint, issuer text, form text, filed date, url text,
  status text NOT NULL, n_rows int NOT NULL DEFAULT 0, parsed_at timestamptz NOT NULL DEFAULT now());
CREATE INDEX IF NOT EXISTS filings_cik ON sellers.filings (cik);
CREATE TABLE IF NOT EXISTS sellers.holders (
  id bigserial PRIMARY KEY, accession text NOT NULL, row_no int NOT NULL, cik bigint, issuer text, form text, filed date,
  name_raw text NOT NULL, name_norm text NOT NULL, kind text NOT NULL,
  shares_before numeric, shares_offered numeric, shares_after numeric, pct_before numeric, pct_after numeric,
  footnote_refs text, footnote_text text, cells jsonb, url text NOT NULL,
  UNIQUE (accession, row_no));
CREATE INDEX IF NOT EXISTS holders_name ON sellers.holders (name_norm);
CREATE INDEX IF NOT EXISTS holders_cik ON sellers.holders (cik, filed DESC);
CREATE INDEX IF NOT EXISTS holders_acc ON sellers.holders (accession);
CREATE TABLE IF NOT EXISTS sellers.footnote_people (
  id bigserial PRIMARY KEY, holder_id bigint NOT NULL REFERENCES sellers.holders(id) ON DELETE CASCADE,
  person text NOT NULL, person_norm text NOT NULL, role text, snippet text,
  UNIQUE (holder_id, person_norm));
CREATE INDEX IF NOT EXISTS fp_name ON sellers.footnote_people (person_norm);
CREATE TABLE IF NOT EXISTS sellers.progress (quarter text PRIMARY KEY, listed int, done boolean NOT NULL DEFAULT false, updated timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS sellers.checks (checked_at timestamptz PRIMARY KEY DEFAULT now(), ok boolean NOT NULL, through date, filings int NOT NULL DEFAULT 0,
  holders int NOT NULL DEFAULT 0, links_added int NOT NULL DEFAULT 0, links_removed int NOT NULL DEFAULT 0, linked_to timestamptz);
"""

# ---------- parsing ----------
SELL = re.compile(r"selling\s+(?:stock|share|security|unit|note|warrant)\s*holders?|selling\s+(?:stock|share|security)holders?|selling\s+holders?|resale\s+(?:stock|share|security)holders?", re.I)
ENTITY_WORDS = {"LLC", "L", "LP", "LLP", "LLLP", "INC", "CORP", "CORPORATION", "CO", "COMPANY", "LTD", "LIMITED", "FUND", "FUNDS", "TRUST", "PARTNERS", "PARTNERSHIP",
                "CAPITAL", "HOLDINGS", "MANAGEMENT", "ADVISORS", "ADVISERS", "GROUP", "VENTURES", "INVESTMENTS", "INVESTMENT", "FOUNDATION", "PLC", "SA", "AG", "GMBH",
                "BANK", "ASSOCIATES", "ASSOCIATION", "OFFSHORE", "MASTER", "OPPORTUNITIES", "EQUITY", "SECURITIES", "FINANCIAL", "TECHNOLOGIES", "LABS", "PARTNER", "SERIES",
                "ACCOUNT", "FBO", "IRA", "ETF", "NOMINEES", "NOMINEE", "UNIVERSITY", "ENTERPRISES", "STRATEGIES", "STRATEGY", "RETIREMENT", "PENSION", "ASSET", "ASSETS",
                "AND", "ET", "AL", "THE", "OF", "FAMILY", "ESTATE", "PROPERTIES", "SYSTEMS", "SERVICES", "INTERNATIONAL", "GLOBAL", "ADVISORY", "LENDING", "CREDIT", "BIOTECH", "TECH"}
NUMTOK = re.compile(r"^\(?\$?\s*\d[\d,]*(?:\.\d+)?\)?$")
DASH = {"—", "–", "-", "--", "nil", "none", "n/a", "*", "—%"}


def _txt(el) -> str:
    if not isinstance(el.tag, str):
        return ""
    s = "".join(el.itertext())
    return re.sub(r"\s+", " ", s.replace("\xa0", " ").replace("​", "")).strip()


def _rows(tbl):
    out = []
    for tr in tbl.iter("tr"):
        cells = []
        for td in tr:
            if td.tag not in ("td", "th"):
                continue
            t = _txt(td)
            sup = [re.sub(r"\W", "", _txt(s)) for s in td.iter("sup")]
            cells.append((t, [x for x in sup if x]))
        out.append(cells)
    return out


def _clean_cells(cells):
    """Drop empty cells, glue stand-alone %, $, ) and (1) cells to the neighbour."""
    out = []
    for t, sup in cells:
        t = t.strip()
        if not t:
            continue
        if t in ("%", ")", "%)") and out:
            out[-1] = (out[-1][0] + t, out[-1][1]); continue
        if t == "$" or t == "($":
            out.append((t, sup)); continue
        if out and out[-1][0] in ("$", "($"):
            out[-1] = (out[-1][0] + t, out[-1][1] + sup); continue
        out.append((t, sup))
    return out


def _num(s):
    s = s.strip().replace("$", "").replace(",", "").replace("(", "").replace(")", "").strip()
    if s.endswith("%"):
        s = s[:-1].strip()
    try:
        return float(s)
    except ValueError:
        return None


def _is_numeric(t):
    t = t.strip()
    if t.lower() in DASH:
        return True
    return bool(re.match(r"^\(?\$?\s*(?:less than |<\s*)?\d[\d,]*(?:\.\d+)?\s*%?\)?$", t, re.I)) or bool(re.match(r"^(?:less than|<)\s*1(?:\.0)?\s*%?$", t, re.I))


REF = re.compile(r"\s*(?:\(\s*(?:\d{1,2}|[a-z]{1,2}|\*+)\s*\)\s*)+$|\s*[\*†‡§]+$")
REF_ALL = re.compile(r"\(\s*(\d{1,2}|[a-z]{1,2}|\*+)\s*\)")


def split_name(raw, sup):
    refs = [r for r in REF_ALL.findall(raw[len(REF.sub("", raw)):])] if REF.search(raw) else []
    name = REF.sub("", raw).strip(" ,;:")
    # inline footnote digits glued to the name: "Smith, John1" (superscript text)
    for s in sup:
        if s and name.endswith(s) and len(name) > len(s) + 2:
            name = name[: -len(s)].rstrip(" ,;:"); refs.append(s)
        elif s and s not in refs and re.fullmatch(r"\d{1,2}|[a-z]|\*+", s):
            refs.append(s)
    return name, refs


def kind_of_holder(name):
    toks = re.findall(r"[A-Za-z]+", name)
    up = {t.upper() for t in toks}
    if up & ENTITY_WORDS:
        return "entity"
    if re.search(r"[0-9&]", name) and not re.search(r"\b[A-Z]\.", name):
        return "entity"
    if 2 <= len(toks) <= 5 and all(t[:1].isupper() for t in toks):
        return "person"
    if re.match(r"^[A-Z][A-Za-z'’\-]+,\s+[A-Z]", name):
        return "person"
    return "entity" if len(toks) > 5 else "person" if len(toks) >= 2 else "entity"


def header_info(hdr):
    h = hdr.lower()
    has_before = bool(re.search(r"benefic|owned|owns|prior|before|held", h))
    has_after = bool(re.search(r"after|following|post|upon completion|assuming", h))
    has_pct = "%" in h or "percent" in h or "percentage" in h
    return has_before, has_after, has_pct


def map_row(toks, has_before, has_after):
    """toks: [(value, is_pct)] in cell order. A percent cell belongs to the number before it. Map groups to before / offered / after."""
    groups = []
    for v, isp in toks:
        if isp and groups and groups[-1][1] is None:
            groups[-1] = (groups[-1][0], v if v is not None else 0.0)
        elif isp:
            groups.append((None, v if v is not None else 0.0))
        else:
            groups.append((v, None))
    r = {"before": None, "offered": None, "after": None, "pb": None, "pa": None}
    g = groups
    if has_before and has_after:
        if len(g) >= 3: (r["before"], r["pb"]), (r["offered"], _), (r["after"], r["pa"]) = g[0], g[1], g[2]
        elif len(g) == 2: (r["before"], r["pb"]), (r["offered"], _) = g
        elif len(g) == 1: r["offered"] = g[0][0]
    elif has_before:
        if len(g) >= 2: (r["before"], r["pb"]), (r["offered"], _) = g[0], g[1]
        elif len(g) == 1: r["offered"] = g[0][0]
    else:
        if len(g) >= 2: (r["offered"], _), (r["after"], r["pa"]) = g[0], g[1]
        elif len(g) == 1: r["offered"] = g[0][0]
    return r


def parse_tables(root):
    """Yield (header_text, [row dicts], footnotes dict) for every selling-holder table."""
    from lxml import html as lh
    for tbl in root.iter("table"):
        rows = _rows(tbl)
        if len(rows) < 3:
            continue
        # header = leading rows until the first row with a numeric cell after a name
        hdr, body = [], []
        for cells in rows:
            cc = _clean_cells(cells)
            if not cc:
                continue
            if not body and not any(_is_numeric(t) and _num(t) is not None and "," in t or (_num(t) or 0) > 99 for t, _ in cc[1:]):
                hdr.append(" ".join(t for t, _ in cc)); continue
            body.append(cc)
        htxt = " ".join(hdr)
        if not htxt or len(htxt) > 1500:
            continue
        low = htxt.lower()
        if not re.search(r"offered|being sold|to be sold|registered for resale|may be sold|resale|sold in|sell", low):
            continue
        if not re.search(r"name|selling|holder|beneficial", low):
            continue
        if re.search(r"underwriter|principal amount of notes|exercise price|compensation|fees", low) and not SELL.search(htxt):
            continue
        # context: a heading containing "selling ... holders" shortly before, or in the header
        prev = ""
        p = tbl.getprevious()
        hops = 0
        while p is not None and len(prev) < 2500 and hops < 12:
            prev = _txt(p) + " " + prev; p = p.getprevious(); hops += 1
        if not SELL.search(htxt) and not SELL.search(prev[-2500:]):
            par = tbl.getparent()
            if par is not None and par.tag != "body":
                p2 = par.getprevious(); k = 0
                while p2 is not None and k < 6 and len(prev) < 3500:
                    prev = _txt(p2) + " " + prev; p2 = p2.getprevious(); k += 1
            if not SELL.search(prev[-3500:]):
                continue
        hb, ha, hp = header_info(htxt)
        got, notes = [], {}
        for cc in body:
            name_raw, sup = cc[0]
            rest = cc[1:]
            if not rest:
                # a footnote line inside the table
                m = re.match(r"^\(?(\d{1,2}|[a-z]|\*+)[\).]\s+(.{20,})$", name_raw)
                if m: notes[m.group(1)] = m.group(2)
                continue
            if re.match(r"^(total|totals|all other|other selling|subtotal)", name_raw, re.I):
                continue
            toks, ok = [], True
            for t, _ in rest:
                if not _is_numeric(t):
                    if re.search(r"[A-Za-z]{4,}", t):
                        ok = False
                    continue
                tl = t.lower()
                if tl == "*" or re.match(r"^(less than|<)", tl) or "%" in t:
                    toks.append((0.0 if (tl == "*" or re.match(r"^(less than|<)", tl)) else _num(t), True))
                else:
                    toks.append((None if tl in DASH else _num(t), False))
            if not ok or not toks:
                continue
            name, refs = split_name(name_raw, sup)
            if not name or len(name) < 3 or _is_numeric(name):
                continue
            m = map_row(toks, hb, ha)
            got.append({"name_raw": name, "refs": refs, "cells": [t for t, _ in cc], **m})
        if got:
            yield htxt, got, notes, tbl


def footnotes_after(tbl, limit=120000):
    """Footnote text following the table: '(1) text' blocks. Walks the following elements in document order, skipping comments and empties."""
    parts, size = [], 0
    el = tbl
    hops = 0
    while el is not None and size < limit and hops < 3000:
        nxt = el.getnext()
        if nxt is None:
            el = el.getparent()
            if el is None or el.tag in ("html",):
                break
            continue
        el = nxt; hops += 1
        if not isinstance(el.tag, str):
            continue
        if el.tag == "table":
            t = _txt(el)
            if len(t) > 300 and not re.search(r"^\(?\d{1,2}\)", t):
                if SELL.search(t) or re.search(r"\d[\d,]{3,}", t):
                    break
        t = _txt(el)
        if t:
            parts.append(t); size += len(t)
    text = "\n".join(parts)
    notes = {}
    for m in re.finditer(r"(?:^|\n|\s)\(?(\d{1,2}|[a-z]|\*+)\)\s*([A-Z].+?)(?=(?:\n|\s)\((?:\d{1,2}|[a-z]|\*+)\)\s+[A-Z]|\Z)", text, re.S):
        k, v = m.group(1), re.sub(r"\s+", " ", m.group(2)).strip()
        if len(v) > 15 and k not in notes:
            notes[k] = v[:3000]
    return notes


NAME = r"(?:[A-Z][a-z]+(?:[’'\-][A-Z]?[a-z]+)?\.?|[A-Z]\.)(?:\s+(?:[A-Z]\.|[A-Z][a-z]+(?:[’'\-][A-Z]?[a-z]+)?|Mc[A-Z][a-z]+|(?:de|van|von|der|la|del|di|da)(?=\s+[A-Z])|Jr\.?|Sr\.?|II|III|IV)){1,3}"
ROLES = r"managing member|managing director|managing partner|general partner|manager|sole member|member|trustee|co-trustee|president|chief executive officer|ceo|chief investment officer|portfolio manager|chairman|director|principal|founder|beneficial owner|sole officer|investment manager|authorized signatory|control person|sole stockholder|sole shareholder|settlor|owner"
BAD = {"The", "This", "Each", "Such", "Company", "Fund", "Trust", "Partners", "Capital", "Management", "Advisors", "Holdings", "Group", "Inc", "LLC", "Securities", "Investment", "Investments",
       "Address", "Common", "Stock", "Shares", "Selling", "Securityholder", "Stockholder", "Warrant", "Warrants", "Class", "Series", "Preferred", "Offering", "Prospectus", "Exchange", "Commission",
       "United", "States", "New", "York", "Delaware", "Nevada", "Cayman", "Islands", "Master", "Offshore", "Limited", "Corporation", "General", "Managing", "Chief", "Executive", "Officer", "Voting",
       "Investment", "Dispositive", "Power", "Beneficial", "Ownership", "Rule", "Act", "Section", "Under", "Pursuant", "Private", "Placement", "Registration", "Rights", "Agreement"}
CAPS = r"(?:[A-Z]{2,}(?:[’'\-][A-Z]+)?\s+){1,2}(?:[A-Z][a-z]+(?:[’'\-][A-Z]?[a-z]+)?\s?){1,3}"
PERSON_PATTERNS = [
    re.compile(rf"\b((?:{NAME}|{CAPS.rstrip()}))\s*,\s*(?:the |its |our |a |an |through |acting )[^.;]{{0,200}}?(?:has|have|exercises?|shares?|may be deemed to (?:have|be|beneficially))\s+(?:sole |shared |the sole |the shared )?(?:voting|investment|dispositive|beneficial|power|control)"),
    re.compile(rf"(?:^|[.;]\s+)\(?\d{{0,2}}\)?\s*((?:{NAME}|{CAPS.rstrip()}))\s*,\s*[^.;]{{0,160}}?\s(?:as|is the|is a|is its)\s+(?:the )?(?:{ROLES})\b", re.I),
    re.compile(rf"(?:voting|investment|dispositive|voting and (?:investment|dispositive))[^.;]{{0,160}}?\b(?:held|exercised|controlled|made|vested|retained|shared) (?:by|in|among) ((?:{NAME})(?:\s*(?:,|and|&)\s*(?:and\s+)?(?:{NAME}))*)"),
    re.compile(rf"\b((?:{NAME})(?:\s*(?:,|and|&)\s*(?:and\s+)?(?:{NAME}))*)\s*,?\s+(?:is|are|serves as|serve as|acts as|as)\s+(?:the |its |a |an |our )?(?:sole )?({ROLES})\b", re.I),
    re.compile(rf"\b((?:{NAME})(?:\s*(?:,|and|&)\s*(?:and\s+)?(?:{NAME}))*)\s*(?:has|have|may be deemed to (?:have|be)|shares?|exercises?|holds?|controls?)\s+(?:sole |shared )?(?:voting|investment|dispositive|beneficial)"),
    re.compile(rf"\b(?:{ROLES})\s+(?:of [^.;,]{{3,90}}?\s+)?(?:is|are|being)\s+((?:{NAME})(?:\s*(?:,|and|&)\s*(?:and\s+)?(?:{NAME}))*)", re.I),
    re.compile(rf"\b(?:Mr|Ms|Mrs|Dr)\.?\s+({NAME})"),
]


def _split_people(s):
    out = []
    for part in re.split(r"\s*(?:,|&|\band\b)\s*", s):
        part = part.strip(" .")
        m = re.fullmatch(NAME, part) or re.fullmatch(CAPS.rstrip(), part + " ")
        if not m:
            continue
        toks = part.split()
        if any(t.strip(".,") in BAD or t.upper().strip(".,") in ENTITY_WORDS for t in toks):
            continue
        if len(toks) < 2:
            continue
        out.append(part)
    return out


def people_in(text):
    found, seen = [], set()
    for rx in PERSON_PATTERNS:
        for m in rx.finditer(text):
            role = None
            if rx.groups >= 2 and m.lastindex and m.lastindex >= 2:
                role = m.group(2).lower()
            for p in _split_people(m.group(1)):
                k = norm(p)
                if k in seen:
                    continue
                seen.add(k)
                found.append((p, role, text[max(0, m.start() - 60): m.end() + 80]))
    return found


def parse_doc(raw: bytes):
    from lxml import html as lh
    txt = raw.decode("utf-8", "replace")
    if not SELL.search(txt):
        return []
    try:
        root = lh.fromstring(txt)
    except Exception:
        return []
    seen, rows, notes = set(), [], {}
    tables = list(parse_tables(root))
    for htxt, got, intable, tbl in tables:
        for k, v in footnotes_after(tbl).items():
            notes.setdefault(k, v)
        for k, v in intable.items():
            notes.setdefault(k, v)
    for htxt, got, intable, tbl in tables:
        for g in got:
            key = (norm(g["name_raw"]), g["offered"], g["before"])
            if key in seen:
                continue
            seen.add(key)
            g["footnote_text"] = " ".join(f"({r}) {notes[r]}" for r in g["refs"] if r in notes)[:6000] or None
            g["header"] = htxt[:300]
            rows.append(g)
    return rows


# ---------- storage ----------
def store(conn, meta, rows, status):
    acc = meta["accession"]
    conn.execute("DELETE FROM sellers.holders WHERE accession = %s", (acc,))
    n = 0
    for i, g in enumerate(rows):
        hid = conn.execute(
            """INSERT INTO sellers.holders (accession,row_no,cik,issuer,form,filed,name_raw,name_norm,kind,shares_before,shares_offered,shares_after,pct_before,pct_after,
               footnote_refs,footnote_text,cells,url) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s) RETURNING id""",
            (acc, i, meta["cik"], meta["issuer"], meta["form"], meta["filed"], g["name_raw"], norm(g["name_raw"]), kind_of_holder(g["name_raw"]),
             g["before"], g["offered"], g["after"], g["pb"], g["pa"], ",".join(g["refs"]) or None, g.get("footnote_text"),
             json.dumps(g["cells"]), meta["url"])).fetchone()[0]
        n += 1
        if g.get("footnote_text"):
            for person, role, snip in people_in(g["footnote_text"]):
                conn.execute("INSERT INTO sellers.footnote_people (holder_id,person,person_norm,role,snippet) VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                             (hid, person, norm(person), role, snip))
    conn.execute("""INSERT INTO sellers.filings (accession,cik,issuer,form,filed,url,status,n_rows,parsed_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,now())
                    ON CONFLICT (accession) DO UPDATE SET status=EXCLUDED.status, n_rows=EXCLUDED.n_rows, parsed_at=now(), url=EXCLUDED.url""",
                 (acc, meta["cik"], meta["issuer"], meta["form"], meta["filed"], meta["url"], status, n))
    conn.commit()
    return n


def get_main(cik, acc_nodash, primary=None):
    """Main document of a filing: (url, bytes). primary known (submissions API) or read from the submission text header."""
    base = f"{sec.WWW}/Archives/edgar/data/{int(cik)}/{acc_nodash}"
    if primary:
        url = f"{base}/{primary}"
        return url, _get(url)
    acc = f"{acc_nodash[:10]}-{acc_nodash[10:12]}-{acc_nodash[12:]}"
    url = f"{base}/{acc}.txt"
    body = _get(url, first_doc=True)
    m = re.search(rb"<FILENAME>\s*([^\s<]+)", body[:4000])
    fn = m.group(1).decode() if m else None
    t = re.search(rb"<TEXT>(.*)", body, re.S)
    return (f"{base}/{fn}" if fn else url), (t.group(1) if t else body)


def _get(url, first_doc=False):
    p = RAW / (re.sub(r"[^A-Za-z0-9._-]", "_", url.split("/Archives/")[-1]) + ".gz")
    if p.exists():
        return gzip.decompress(p.read_bytes())
    for attempt in range(4):
        r = None
        try:
            r = fetch.get(url, stream=True, timeout=120, crawl=False)   # a named filing document under /Archives, not a crawl
            if r.status_code == 404:
                raise sec.NotFound(url)
            if r.status_code in (403, 429, 503):
                time.sleep(10 * (attempt + 1)); continue
            r.raise_for_status()
            buf = bytearray()
            for chunk in r.iter_content(1 << 16):
                buf += chunk
                if len(buf) > MAX_BYTES:
                    break
                if first_doc and b"</DOCUMENT>" in buf:
                    break
        except sec.NotFound:
            raise
        except Exception:  # noqa: BLE001 - FetchError (retries exhausted) or a network/HTTP error
            time.sleep(2 ** attempt * 2); continue
        finally:
            if r is not None:
                r.close()
        data = bytes(buf)
        if first_doc:
            data = data.split(b"</DOCUMENT>")[0]
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(gzip.compress(data, 3))
        return data
    raise RuntimeError(f"gave up on {url}")


def do_filing(meta, primary=None):
    conn = db.connect()
    try:
        url, raw = get_main(meta["cik"], meta["accession"].replace("-", ""), primary)
    except sec.NotFound:
        store(conn, {**meta, "url": meta.get("url") or ""}, [], "missing"); conn.close(); return 0
    meta = {**meta, "url": url}
    rows = parse_doc(raw)
    n = store(conn, meta, rows, "parsed" if rows else "no_table")
    conn.close()
    return n


# ---------- discovery ----------
def run_cik(cik):
    cik = int(cik)
    js = json.loads(sec.fetch(f"{sec.DATA}/submissions/CIK{cik:010d}.json", refresh=True))
    name = js.get("name")
    recent = js["filings"]["recent"]
    files = [f["name"] for f in js["filings"].get("files", [])]
    sets = [recent] + [json.loads(sec.fetch(f"{sec.DATA}/submissions/{f}")) for f in files]
    total = 0
    for s in sets:
        for form, acc, filed, prim in zip(s["form"], s["accessionNumber"], s["filingDate"], s["primaryDocument"]):
            if form not in FORMS:
                continue
            n = do_filing({"accession": acc, "cik": cik, "issuer": name, "form": form, "filed": filed}, prim)
            total += n
            print(f"{filed} {form:8} {acc} rows={n}", flush=True)
    print(f"{name}: {total} holder rows")


def quarters(start, end):
    y, q = int(start[:4]), int(start[-1])
    ey, eq = int(end[:4]), int(end[-1])
    while (y, q) >= (ey, eq):
        yield f"{y}Q{q}"
        q -= 1
        if q == 0: y, q = y - 1, 4


def list_quarter(qtr):
    y, q = qtr.split("Q")
    raw = sec.fetch(f"{sec.WWW}/Archives/edgar/full-index/{y}/QTR{q}/form.idx").decode("latin-1")
    out = []
    for ln in raw.splitlines():
        if len(ln) < 100:
            continue
        form = ln[:12].strip()
        if form not in FORMS:
            continue
        m = re.search(r"(\d{4}-\d\d-\d\d)\s+(edgar/data/(\d+)/(\d{10}-\d\d-\d{6})\.txt)\s*$", ln)
        if not m:
            continue
        out.append({"form": form, "issuer": ln[12:74].strip(), "cik": int(m.group(3)), "filed": m.group(1), "accession": m.group(4)})
    out.sort(key=lambda d: d["filed"], reverse=True)
    seen, uniq = set(), []
    for d in out:                       # one filing can list several co-registrant CIKs: read it once
        if d["accession"] not in seen:
            seen.add(d["accession"]); uniq.append(d)
    return uniq


def run_index(start, end, workers):
    conn = db.connect()
    conn.execute(DDL); conn.commit()
    for qtr in quarters(start, end):
        pr = conn.execute("SELECT done FROM sellers.progress WHERE quarter=%s", (qtr,)).fetchone()
        if pr and pr[0]:
            continue
        try:
            items = list_quarter(qtr)
        except sec.NotFound:
            continue
        have = {r[0] for r in conn.execute("SELECT accession FROM sellers.filings WHERE accession = ANY(%s)", ([d["accession"] for d in items],))}
        todo = [d for d in items if d["accession"] not in have]
        conn.execute("INSERT INTO sellers.progress (quarter, listed) VALUES (%s,%s) ON CONFLICT (quarter) DO UPDATE SET listed=EXCLUDED.listed, updated=now()", (qtr, len(items)))
        conn.commit()
        print(f"{qtr}: {len(items)} filings listed, {len(todo)} to read", flush=True)
        done = [0]; rows = [0]; lock = threading.Lock(); fresh = set()

        def one(d):
            try:
                n = do_filing(d)
            except Exception as e:
                print(f"  ! {d['accession']} {type(e).__name__}: {e}", flush=True); return
            with lock:
                done[0] += 1; rows[0] += n
                if n:
                    fresh.add(d["cik"])
                if done[0] % 100 == 0:
                    print(f"  {qtr} {done[0]}/{len(todo)} filings, {rows[0]} holder rows", flush=True)
        with ThreadPoolExecutor(workers) as ex:
            list(ex.map(one, todo))
        conn.execute("UPDATE sellers.progress SET done=true, updated=now() WHERE quarter=%s", (qtr,)); conn.commit()
        _indexnow(fresh)
        print(f"{qtr} done: {done[0]} filings, {rows[0]} holder rows", flush=True)


# ---------- nightly update (EDGAR daily index) ----------
OVERLAP_DAYS = 4          # re-list a few days back: late postings; filings already read are skipped


def parse_daily(text):
    """Rows of a daily form index (form.YYYYMMDD.idx) in the forms we read."""
    out = []
    for ln in text.splitlines():
        m = re.match(r"^(.*?)\s+(\d+)\s+(\d{8})\s+edgar/data/\d+/(\d{10}-\d\d-\d{6})\.txt\s*$", ln)
        if not m:
            continue
        head = re.split(r"\s{2,}", m.group(1).strip(), maxsplit=1)
        if head[0] not in FORMS:
            continue
        d = m.group(3)
        out.append({"form": head[0], "issuer": head[1] if len(head) > 1 else "", "cik": int(m.group(2)),
                    "filed": f"{d[:4]}-{d[4:6]}-{d[6:]}", "accession": m.group(4)})
    return out


def daily_items(since, today):
    """Resale-form filings listed in the daily indexes dated since..today (one entry per accession)."""
    seen, out = set(), []
    for y, q in sorted({(d.year, (d.month - 1) // 3 + 1) for d in (since + dt.timedelta(n) for n in range((today - since).days + 1))}):
        base = f"{sec.WWW}/Archives/edgar/daily-index/{y}/QTR{q}"
        r = fetch.get(f"{base}/index.json", crawl=False)
        if r.status_code in (403, 404) and (today - dt.date(y, 3 * q - 2, 1)).days < 5:
            continue                                  # new quarter, no index folder yet
        r.raise_for_status()
        for it in r.json()["directory"]["item"]:
            m = re.match(r"^form\.(\d{8})\.idx$", it["name"])
            if not m or dt.datetime.strptime(m.group(1), "%Y%m%d").date() < since:
                continue
            f = fetch.get(f"{base}/{it['name']}", crawl=False)
            f.raise_for_status()
            fetch.archive_bytes("sellers", it["name"], f.content, url=f"{base}/{it['name']}")
            for d in parse_daily(f.content.decode("latin-1")):
                if d["accession"] not in seen:        # co-registrants: read once
                    seen.add(d["accession"]); out.append(d)
    return out


def run_update(workers=2, today=None):
    """Read only filings not yet in sellers.filings. Returns the exit code: 0 loaded, 9 nothing new, 1 something failed."""
    from loader import sellers_link
    today = today or dt.date.today()
    lock_conn = db.only_one("sellers")
    if lock_conn is None:
        print("sellers: an update is already running", flush=True)
        return 3
    conn = db.connect()
    conn.execute("SET lock_timeout = '10s'")
    conn.execute(DDL); conn.commit()
    conn.execute("SET lock_timeout = 0"); conn.commit()
    last = conn.execute("SELECT max(through) FROM sellers.checks").fetchone()[0] or conn.execute("SELECT max(filed) FROM sellers.filings").fetchone()[0]
    since = (last or today) - dt.timedelta(days=OVERLAP_DAYS)
    conn.commit()
    items = daily_items(since, today)
    have = {r[0] for r in conn.execute("SELECT accession FROM sellers.filings WHERE accession = ANY(%s)", ([d["accession"] for d in items],))}
    conn.commit()
    todo = [d for d in items if d["accession"] not in have]
    print(f"daily indexes since {since}: {len(items)} resale filings listed, {len(todo)} new", flush=True)
    failed, fresh, done, n_rows = [], set(), [], [0]
    lock = threading.Lock()

    def one(d):
        try:
            n = do_filing(d)
        except Exception as e:  # noqa: BLE001
            print(f"  ! {d['accession']} {type(e).__name__}: {e}", flush=True)
            failed.append(d); return
        with lock:
            done.append(d["accession"]); n_rows[0] += n
            if n:
                fresh.add(d["cik"])
            if len(done) % 100 == 0:
                print(f"  {len(done)}/{len(todo)} filings, {n_rows[0]} holder rows", flush=True)
    with ThreadPoolExecutor(workers) as ex:
        list(ex.map(one, todo))
    # link only what changed: the new holders, and records other loaders touched since the last link
    added, removed, linked_to = sellers_link.update(conn, done)
    newest = max((dt.date.fromisoformat(d["filed"]) for d in items), default=last)
    through = min(dt.date.fromisoformat(d["filed"]) for d in failed) - dt.timedelta(days=1) if failed else max(newest, last or newest)
    conn.execute("INSERT INTO sellers.checks (ok, through, filings, holders, links_added, links_removed, linked_to) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                 (not failed, through, len(done), n_rows[0], added, removed, linked_to))
    conn.commit(); conn.close(); lock_conn.close()
    if fresh:
        _indexnow(fresh)
    print(f"update: {len(done)} filings, {n_rows[0]} holder rows, links +{added} -{removed}, {len(failed)} failed", flush=True)
    return 1 if failed else (0 if done or added or removed else 9)


class _Say:
    def emit(self, m):
        print("  " + m, flush=True)


def _indexnow(ciks):
    """Tell IndexNow about the issuer pages this quarter created or changed (owner, 2026-12-11). Never raises."""
    try:
        from app.config import SITE_URL
        from loader import indexnow
        indexnow.submit(_Say(), [f"{SITE_URL}/sellers/issuer/{c}" for c in sorted(ciks)])
    except Exception as e:  # noqa: BLE001
        print(f"  indexnow skipped: {e}", flush=True)


def status():
    conn = db.connect()
    for q in ("SELECT status, count(*) FROM sellers.filings GROUP BY 1 ORDER BY 2 DESC",
              "SELECT count(*), count(DISTINCT name_norm), count(DISTINCT cik) FROM sellers.holders",
              "SELECT count(*), count(DISTINCT person_norm) FROM sellers.footnote_people",
              "SELECT quarter, listed, done FROM sellers.progress ORDER BY quarter DESC LIMIT 6"):
        print(conn.execute(q).fetchall())


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("cik"); c.add_argument("cik")
    i = sub.add_parser("index"); i.add_argument("--from", dest="start", default=None); i.add_argument("--to", dest="end", default="2001Q1"); i.add_argument("--workers", type=int, default=2)
    u = sub.add_parser("url"); u.add_argument("url"); u.add_argument("--dry", action="store_true")
    sub.add_parser("status")
    sub.add_parser("update").add_argument("--workers", type=int, default=2)
    a = ap.parse_args()
    conn = db.connect(); conn.execute(DDL); conn.commit(); conn.close()
    if a.cmd == "cik": run_cik(a.cik)
    elif a.cmd == "index":
        start = a.start
        if not start:
            t = time.gmtime(); start = f"{t.tm_year}Q{(t.tm_mon - 1) // 3 + 1}"
        run_index(start, a.end, a.workers)
    elif a.cmd == "update": sys.exit(run_update(a.workers))
    elif a.cmd == "url":
        raw = _get(a.url)
        for g in parse_doc(raw):
            print(g["name_raw"], g["before"], g["offered"], g["after"], g["pb"], g["pa"], g["refs"], (g.get("footnote_text") or "")[:150])
    else: status()


if __name__ == "__main__":
    main()
