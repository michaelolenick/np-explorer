"""U.S. tariffs (owner, 2026-12-22; requested by Kevin Koym): the Harmonized Tariff Schedule, monthly imports and calculated
duties, Section 232 / 301 actions, and Section 232 exclusion requests, decisions and objections. Schema tariff.

Sources (each row's page shows its source and as-of date):
  hts        USITC annual tariff database 1997-2025 and the current schedule export. usitc.gov refuses our servers, so the
             files are USITC's own as captured by the Internet Archive.
  imports    Census Bureau monthly merchandise import files (IMDByymm.ZIP): HTS-10 x country, value and calculated duty.
  actions    Federal Register API: Section 232 and 301 notices and proclamations, with the HTS numbers named in the text.
  exclusions regulations.gov dockets BIS-2018-0006 (steel) and BIS-2018-0002 (aluminum), read from the public
             "mirrulations" copy on AWS Open Data. Company names, HTS codes and decisions come from the filing titles.
  link       companies cross-referenced with donors, committees, Form D, SEC, lobbying, federal awards, nonprofits.
CBP CROSS rulings are not loaded: rulings.cbp.gov puts a bot check in front of every request.

Usage: python -m loader.tariff hts | imports [--from 2017-01] | actions | exclusions | link | status
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import gzip
import io
import json
import re
import sys
import urllib.parse
import zipfile
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from email.utils import parsedate_to_datetime
from pathlib import Path

from app import config  # noqa: F401  (reads .env)
from loader import db, fetch, rawarchive
from loader.recalls import core
from loader.source import Problems, SourceDown

RAW = Path("/bulk/tariff")

DDL = """
CREATE SCHEMA IF NOT EXISTS tariff;
CREATE TABLE IF NOT EXISTS tariff.loads (name text PRIMARY KEY, rows bigint, source text, source_url text, as_of date, note text,
    loaded timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS tariff.rates (year int NOT NULL, hts8 text NOT NULL, description text, general text, general_pct numeric,
    special text, column2 text, column2_pct numeric, PRIMARY KEY (year, hts8));
CREATE INDEX IF NOT EXISTS tariff_rates_code ON tariff.rates (hts8 text_pattern_ops, year);
CREATE TABLE IF NOT EXISTS tariff.hts (seq int PRIMARY KEY, htsno text, code text, indent int, description text, path text, units text,
    general text, special text, column2 text, footnotes text, ch99 text[]);
CREATE INDEX IF NOT EXISTS tariff_hts_code ON tariff.hts (code text_pattern_ops);
CREATE INDEX IF NOT EXISTS tariff_hts_ch99 ON tariff.hts USING gin (ch99);
CREATE INDEX IF NOT EXISTS tariff_hts_text ON tariff.hts USING gin (to_tsvector('english', coalesce(path, '')));
CREATE TABLE IF NOT EXISTS tariff.ch99_links (ch99 text NOT NULL, code text NOT NULL, basis text NOT NULL, PRIMARY KEY (ch99, code));
CREATE INDEX IF NOT EXISTS tariff_ch99_code ON tariff.ch99_links (code);
CREATE TABLE IF NOT EXISTS tariff.imports (month date NOT NULL, hts10 text NOT NULL, cty text NOT NULL, con_val bigint, dut_val bigint,
    duty bigint, gen_val bigint);
CREATE INDEX IF NOT EXISTS tariff_imports_code ON tariff.imports (hts10 text_pattern_ops, month);
CREATE INDEX IF NOT EXISTS tariff_imports_month ON tariff.imports (month);
CREATE TABLE IF NOT EXISTS tariff.month_totals (month date NOT NULL, cty text NOT NULL, chapter text NOT NULL, con_val bigint,
    dut_val bigint, duty bigint, gen_val bigint, PRIMARY KEY (month, cty, chapter));
CREATE INDEX IF NOT EXISTS tariff_mt_chapter ON tariff.month_totals (chapter, month);
CREATE INDEX IF NOT EXISTS tariff_mt_cty ON tariff.month_totals (cty, month);
CREATE TABLE IF NOT EXISTS tariff.countries (cty text PRIMARY KEY, name text);
CREATE TABLE IF NOT EXISTS tariff.commodities (hts10 text PRIMARY KEY, description text, unit text);
CREATE TABLE IF NOT EXISTS tariff.actions (doc text PRIMARY KEY, program text, title text, type text, published date, agencies text,
    abstract text, url text, pdf text, exclusion boolean, text_read boolean);
CREATE TABLE IF NOT EXISTS tariff.action_codes (doc text NOT NULL, code text NOT NULL, PRIMARY KEY (doc, code));
CREATE INDEX IF NOT EXISTS tariff_ac_code ON tariff.action_codes (code text_pattern_ops);
CREATE TABLE IF NOT EXISTS tariff.exclusions (doc_id text PRIMARY KEY, docket text, metal text, kind text, decision text, request_no text,
    requester text, requester_key text, objector text, objector_key text, product_class text, hts10 text, posted date, title text);
CREATE INDEX IF NOT EXISTS tariff_ex_req ON tariff.exclusions (requester_key);
CREATE INDEX IF NOT EXISTS tariff_ex_obj ON tariff.exclusions (objector_key);
CREATE INDEX IF NOT EXISTS tariff_ex_code ON tariff.exclusions (hts10 text_pattern_ops);
CREATE TABLE IF NOT EXISTS tariff.companies (key text PRIMARY KEY, name text, requests int, granted int, denied int, undecided int,
    objections_filed int, objected_against int, first date, last date, pac_given numeric, employee_given numeric, employee_gifts int,
    links int);
CREATE TABLE IF NOT EXISTS tariff.company_money (key text NOT NULL, cycle int NOT NULL, kind text NOT NULL, amount numeric, gifts int,
    PRIMARY KEY (key, cycle, kind));
CREATE TABLE IF NOT EXISTS tariff.company_links (key text NOT NULL, dst_kind text NOT NULL, dst_key text NOT NULL, dst_name text,
    how text, PRIMARY KEY (key, dst_kind, dst_key));
"""


def setup(conn) -> None:
    conn.execute(DDL)
    conn.commit()


def mark(conn, name, rows, source, url, as_of, note=None) -> None:
    conn.execute("""INSERT INTO tariff.loads (name, rows, source, source_url, as_of, note, loaded) VALUES (%s,%s,%s,%s,%s,%s,now())
                    ON CONFLICT (name) DO UPDATE SET rows=excluded.rows, source=excluded.source, source_url=excluded.source_url,
                      as_of=excluded.as_of, note=excluded.note, loaded=now()""", (name, rows, source, url, as_of, note))
    conn.commit()


def copy(conn, table, cols, rows) -> int:
    n = 0
    with conn.cursor() as cur, cur.copy(f"COPY {table} ({cols}) FROM STDIN") as cp:
        for r in rows:
            cp.write_row(r)
            n += 1
    return n


def digits(s) -> str:
    return re.sub(r"\D", "", s or "")


# ------------------------------------------------------------------------------------------------ 1. HTS
ANNUAL_URL = "https://www.usitc.gov/tariff_affairs/documents/tariff_data/tariff_data_{y}.zip"
CURRENT_URL = "https://hts.usitc.gov/reststop/exportList?from=0101&to=9999&format=JSON&styles=false"
CURRENT_CAPTURE = "20261215112420"
CURRENT_AS_OF = dt.date(2026, 12, 15)
YEARS = range(1997, 2026)


def _pct(v):
    """The database's ad valorem rate (0.155 = 15.5%); None when not numeric or the 9999.999 'see note' marker."""
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return round(x * 100, 4) if 0 <= x < 50 else None


def _rate_text(row, prefix):
    ad, sp = _pct(row.get(f"{prefix}_ad_val_rate")), row.get(f"{prefix}_specific_rate")
    try:
        sp = float(sp or 0)
    except ValueError:
        sp = 0
    if ad is None:
        return None
    parts = ([f"{sp:g}/unit"] if sp else []) + ([f"{ad:g}%"] if ad else [])
    return " + ".join(parts) or "Free"


def annual_rows(year: int, text: str):
    lines = io.StringIO(text)
    first = lines.readline()
    delim = "|" if "|" in first else ","                        # pipes to 2016, quoted CSV from 2017
    header = [h.strip().strip('"').lower() for h in first.rstrip("\r\n").split(delim)]
    csv.field_size_limit(10_000_000)
    body = (line.rstrip("\r\n").split("|") for line in lines) if delim == "|" else csv.reader(lines)
    seen = set()
    for values in body:
        row = dict(zip(header, values))
        code = digits(row.get("hts8"))
        if not code:
            continue
        code = code.zfill(8)
        if code in seen:
            continue
        seen.add(code)
        general = (row.get("mfn_text_rate") or "").strip() or _rate_text(row, "mfn")
        col2 = (row.get("col2_text_rate") or "").strip() or _rate_text(row, "col2")
        special = (row.get("col1_special_text") or row.get("col1_special") or "").strip()
        if not special:
            special = " ".join(v.strip() for k, v in row.items() if k.endswith(("_indicator", "_ind")) and v and v.strip()
                               and len(v.strip()) <= 3 and v.strip() not in ("0", "N"))
        yield (year, code, (row.get("brief_description") or "").strip()[:1000], general, _pct(row.get("mfn_ad_val_rate")),
               special[:1000] or None, col2, _pct(row.get("col2_ad_val_rate")))


def _wayback(url: str, stamp: str) -> str:
    return f"https://web.archive.org/web/{stamp}id_/{url}"


def hts(status=print) -> None:
    out = RAW / "hts"
    out.mkdir(parents=True, exist_ok=True)
    with db.connect() as conn:
        setup(conn)
        have = {r[0] for r in conn.execute("SELECT DISTINCT year FROM tariff.rates")}
        failed = []
        for y in YEARS:
            if y in have:
                continue
            try:
                r = fetch.download(_wayback(ANNUAL_URL.format(y=y), "2025"), out / f"tariff_data_{y}.zip", source="tariff_hts", status=status)
                with zipfile.ZipFile(r.path) as z:
                    names = [n for n in z.namelist() if n.lower().endswith(".txt")]
                    text = z.read(names[0]).decode("latin-1") if names else None
                if text is None:
                    raise ValueError("no .txt in the zip")
                conn.execute("DELETE FROM tariff.rates WHERE year = %s", (y,))
                n = copy(conn, "tariff.rates", "year, hts8, description, general, general_pct, special, column2, column2_pct", annual_rows(y, text))
                if n < 8000:
                    raise ValueError(f"only {n} tariff lines read: the file layout may have changed")
                mark(conn, f"rates_{y}", n, f"USITC annual tariff database {y}", ANNUAL_URL.format(y=y), dt.date(y, 12, 31),
                     "copy from the Internet Archive")
                status(f"tariff: {y} {n} tariff lines")
            except Exception as e:  # noqa: BLE001 - one missing year never stops the others
                conn.rollback()
                failed.append((y, str(e)[:150]))
                status(f"tariff: {y} failed: {str(e)[:150]}")
        current(conn, status)
        if failed:
            status(f"tariff: years not loaded: {[y for y, _ in failed]}")


def is_verified(conn) -> bool:
    return bool(conn.execute("SELECT 1 FROM tariff.loads WHERE name = 'hts_current' AND note LIKE 'verified%'").fetchone())


def current(conn, status=print, verified: tuple[Path, str, dt.date] | None = None) -> None:
    """The current schedule. verified = (file downloaded from hts.usitc.gov in a browser, release name, download date); once
    one is loaded, the older Internet Archive capture never replaces it."""
    if verified:
        path, release, day = verified
        rawarchive.archive_file("tariff_hts", path, url="https://hts.usitc.gov/")
    else:
        if is_verified(conn):
            status("tariff: a verified current schedule is loaded; keeping it")
            return
        r = fetch.download(_wayback(CURRENT_URL, CURRENT_CAPTURE), RAW / "hts" / "hts_current.json", source="tariff_hts", status=status)
        path = r.path
    blob = path.read_bytes()
    if blob[:2] == b"\x1f\x8b":
        blob = gzip.decompress(blob)
    rows = json.loads(blob.decode("utf-8-sig"))
    stack: list[tuple[int, str]] = []
    out_rows = []
    for i, x in enumerate(rows):
        indent = int(x.get("indent") or 0)
        desc = re.sub(r"<[^>]+>", "", x.get("description") or "").strip()
        while stack and stack[-1][0] >= indent:
            stack.pop()
        path = " > ".join([d.rstrip(":") for _, d in stack] + [desc.rstrip(":")])
        stack.append((indent, desc))
        notes = [f.get("value", "").strip() for f in (x.get("footnotes") or []) if f]
        foot = " ".join(notes)
        ch99 = sorted(set(re.findall(r"99\d\d\.\d\d\.\d\d", foot)))
        out_rows.append((i, x.get("htsno") or None, digits(x.get("htsno")) or None, indent, desc, path[:2000], ", ".join(x.get("units") or []) or None,
                         x.get("general") or None, x.get("special") or None, x.get("other") or None, foot[:2000] or None, ch99 or None))
    if len(out_rows) < 30000:
        raise SourceDown(f"current HTS has only {len(out_rows)} lines")
    conn.execute("TRUNCATE tariff.hts")
    n = copy(conn, "tariff.hts", "seq, htsno, code, indent, description, path, units, general, special, column2, footnotes, ch99", out_rows)
    if verified:
        mark(conn, "hts_current", n, f"USITC HTS {release}, downloaded {day:%b} {day.day}, {day.year}", "https://hts.usitc.gov/", day,
             f"verified: downloaded from hts.usitc.gov in a browser; release={release}")
    else:
        mark(conn, "hts_current", n, "USITC Harmonized Tariff Schedule, current edition export", CURRENT_URL, CURRENT_AS_OF,
             "captured by the Internet Archive on December 15, 2026")
    chapter99(conn, status)
    status(f"tariff: current schedule {n} lines")


PROVIDED = re.compile(r"(?i)\b(?:sub)?headings?\s+((?:\d{4}(?:\.\d{2}){0,2}(?:\.\d{2})?(?:\s*(?:,|or|and|through)\s*)*)+)")


def chapter99(conn, status=print) -> None:
    """Which HTS lines each chapter 99 (temporary and special) duty covers, as far as the schedule itself says:
    'footnote' = the line's footnote cites the 99 heading (its statistical lines below inherit it);
    'text'     = the 99 line's own description names the subheading (temporary suspensions and many 9903 lines).
    The covered lists written in chapter 99 U.S. notes are not in the export."""
    lines = conn.execute("SELECT seq, htsno, code, path, description, ch99 FROM tariff.hts ORDER BY seq").fetchall()
    codes = [r[2] for r in lines if r[2] and not r[2].startswith("99")]
    specials = {r[1]: r[3] for r in lines if r[1] and r[2] and r[2].startswith("99") and len(r[2]) >= 8}
    under: dict[str, list[str]] = defaultdict(list)          # prefix -> statistical and rate lines below it
    for c in codes:
        for k in (4, 6, 8, 10):
            if len(c) >= k:
                under[c[:k]].append(c)
    links: dict[tuple[str, str], str] = {}
    for _seq, _htsno, code, _path, _desc, ch99 in lines:
        if not (code and ch99) or code.startswith("99"):
            continue
        for h in ch99:
            if h in specials:
                for c in under.get(code, [code]):
                    links[(h, c)] = "footnote"
    for htsno, path in specials.items():
        for m in PROVIDED.finditer(path or ""):
            for num in re.findall(r"\d{4}(?:\.\d{2}){0,2}(?:\.\d{2})?", m.group(1)):
                d = digits(num)
                if len(d) >= 6 and not d.startswith("99"):     # a bare 4-digit heading in prose is too broad to assert
                    for c in under.get(d, []):
                        links.setdefault((htsno, c), "text")
    conn.execute("TRUNCATE tariff.ch99_links")
    copy(conn, "tariff.ch99_links", "ch99, code, basis", ((h, c, b) for (h, c), b in links.items()))
    conn.commit()
    status(f"tariff: chapter 99 ties: {len(links)} (heading, line) pairs, {len({h for h, _ in links})} chapter 99 headings, "
           f"{len({c for _, c in links})} lines")


# ------------------------------------------------------------------------------------------------ chapter 99 U.S. notes (PDF)
# The product lists for Section 301, 232 and the rest are written in the chapter 99 notes, which the JSON export leaves out.
# The owner downloads the chapter 99 PDF in a browser; `pdftotext -layout` keeps each list as lines holding only numbers.
CODE_TOKEN = r"(?:\d{4}\.\d{2}(?:\.\d{2}(?:\.?\d{2})?)?|\d{4})"
CODE_LINE = re.compile(rf"^\s*{CODE_TOKEN}(?:[\s,;]+{CODE_TOKEN})*[\s,;.]*$")
PAGE_HEADER = re.compile(r"Harmonized Tariff Schedule|Annotated for Statistical|U\.S\. Notes \(con|^\s*99 - |^\s*[IVXL]+\s*$|^\s*$|Compiler's note")
HEADING = re.compile(r"9903\.\d\d\.\d\d")


def headings_in(text: str) -> list[str]:
    """The chapter 99 headings a list intro is about: those named before any 'except ...' clause; ranges are expanded."""
    t = re.sub(r"\s+", " ", text)
    t = re.sub(r"(?i)except as (?:otherwise )?provided (?:for )?in (?:sub)?headings? [\d., and–-]+?,(?= )", "", t)
    t = re.split(r"(?i),? except (?:for )?(?:products|goods|articles|those|as)\b", t)[0]
    out: list[str] = []
    for a, b in re.findall(r"(9903\.\d\d\.\d\d)\s*(?:–|—|-|through)\s*(9903\.\d\d\.\d\d)", t):
        if a[:8] == b[:8]:
            out += [f"{a[:8]}{n:02d}" for n in range(int(a[8:]), int(b[8:]) + 1)]
    return sorted(set(out + HEADING.findall(t)))


def parse_notes(text: str) -> list[tuple]:
    """(note, subdivision, headings, intro, code) for every number in a product list of subchapter III's U.S. notes."""
    rows: dict[tuple, tuple] = {}
    note, sub, block, heads, intro, started = None, "", [], [], "", False
    lines = text.replace("\f", "\n").split("\n")
    i = 0
    for i, line in enumerate(lines):
        if re.match(r"^\s*SUBCHAPTER III\s*$", line):
            started = True
        if started and re.match(r"^\s*SUBCHAPTER IV\s*$", line):
            break
        if not started or PAGE_HEADER.search(line):
            continue
        m = re.match(r"^ {0,8}(\d{1,2})\.(?:\s+(?=\S)|\s*$)", line)
        if m and not CODE_LINE.match(line):
            note, sub, block, heads, intro = m.group(1), "", [], [], ""
            line = line[m.end():]
        if note is None:
            continue
        if CODE_LINE.match(line):
            if block:                                                   # the list starts: read what introduced it
                said = " ".join(x.strip() for x in block)
                found = headings_in(said)
                heads = found or heads
                if found or re.search(r"(?i)following|articles of|:$", said):
                    intro = said[:600]
                else:
                    intro = ""                                          # a stray number inside prose, not a list
                block = []
            if intro and heads:
                for num in re.findall(CODE_TOKEN, line):
                    d = re.sub(r"\D", "", num)
                    if len(d) == 4 and not 101 <= int(d) <= 9706:
                        continue
                    if not d.startswith("99"):
                        rows.setdefault((note, sub, d), (note, sub, heads, intro, d))
            continue
        marker = re.match(r"^\s*\(([a-z]{1,4})\)\s*", line)
        if marker:
            prior = headings_in(" ".join(x.strip() for x in block))
            heads = prior or heads                                      # a list's sub-headings inherit their parent's
            sub, block = marker.group(1), []
        block.append(line)
    return list(rows.values())


def notes(path: str, status=print) -> None:
    import subprocess
    pdf = Path(path)
    text = subprocess.run(["pdftotext", "-layout", str(pdf), "-"], check=True, capture_output=True, text=True).stdout
    rows = parse_notes(text)
    if len(rows) < 3000:
        raise ValueError(f"chapter 99 notes parse looks wrong: {len(rows)} numbers")
    with db.connect() as conn:
        setup(conn)
        conn.execute("""CREATE TABLE IF NOT EXISTS tariff.ch99_notes (note text, sub text, headings text[], intro text, code text)""")
        conn.execute("CREATE INDEX IF NOT EXISTS ch99_notes_code ON tariff.ch99_notes (code)")
        conn.execute("TRUNCATE tariff.ch99_notes")
        copy(conn, "tariff.ch99_notes", "note, sub, headings, intro, code", iter(rows))
        day = dt.date(2026, 12, 22)
        mark(conn, "ch99_notes", len(rows), "USITC HTS 2026 Revision 24, chapter 99 notes",
             "https://hts.usitc.gov/", day, "verified: chapter 99 PDF downloaded from hts.usitc.gov in a browser")
    rawarchive.archive_file("tariff_hts", pdf, url="https://hts.usitc.gov/")
    status(f"tariff: chapter 99 notes: {len(rows)} listed numbers")


# ------------------------------------------------------------------------------------------------ 2. imports
IMDB = "https://www.census.gov/trade/downloads/{y}/Merch/im_m/IMDB{yy}{m:02d}.ZIP"
IMDB_PAGE = "https://www.census.gov/foreign-trade/data/IMDB.html"


def published_months() -> list[dt.date]:
    html = fetch.get(IMDB_PAGE, crawl=False).text
    found = {dt.date(2000 + int(a), int(b), 1) for a, b in re.findall(r"IMDB(\d\d)(\d\d)\.ZIP", html, re.I) if 1 <= int(b) <= 12 and int(a) < 80}
    # the page lists the older years; the newest months are probed directly
    d = max(found) if found else dt.date(2025, 12, 1)
    while True:
        nxt = (d + dt.timedelta(days=32)).replace(day=1)
        if nxt >= dt.date.today().replace(day=1) or fetch.head(imdb_url(nxt)).get("content-type", "").find("zip") < 0:
            break
        found.add(nxt)
        d = nxt
    return sorted(found)


def imdb_url(month: dt.date) -> str:
    return IMDB.format(y=month.year, yy=f"{month.year % 100:02d}", m=month.month)


def detail_rows(stream) -> dict:
    agg: dict[tuple[bytes, bytes], list[int]] = defaultdict(lambda: [0, 0, 0, 0])
    for line in stream:
        if len(line) < 193:
            continue
        v = (int(line[73:88] or 0), int(line[88:103] or 0), int(line[103:118] or 0), int(line[178:193] or 0))
        if not any(v):
            continue
        a = agg[(line[0:10], line[10:14])]
        a[0] += v[0]
        a[1] += v[1]
        a[2] += v[2]
        a[3] += v[3]
    return agg


def load_month(conn, month: dt.date, path: Path, status=print, released: str = "") -> None:
    with zipfile.ZipFile(path) as z:
        names = {n.upper().rsplit("/", 1)[-1]: n for n in z.namelist() if not n.lower().startswith(("documentation", "ref"))}
        with z.open(names["IMP_DETL.TXT"]) as f:
            agg = detail_rows(f)
        countries = [(ln[0:4], ln[11:61].strip()) for ln in z.read(names["COUNTRY.TXT"]).decode("latin-1").splitlines() if ln[0:4].isdigit()]
        comms = [(ln[0:10], ln[10:160].strip(), ln[210:213].strip() or None)
                 for ln in z.read(names["CONCORD.TXT"]).decode("latin-1").splitlines() if ln[0:10].isdigit()]
    if len(agg) < 20000:
        raise SourceDown(f"{month}: only {len(agg)} code/country rows")
    conn.execute("DELETE FROM tariff.imports WHERE month = %s", (month,))
    n = copy(conn, "tariff.imports", "month, hts10, cty, con_val, dut_val, duty, gen_val",
             ((month, k[0].decode(), k[1].decode(), *v) for k, v in agg.items()))
    conn.execute("DELETE FROM tariff.month_totals WHERE month = %s", (month,))
    conn.execute("""INSERT INTO tariff.month_totals SELECT month, cty, left(hts10, 2), sum(con_val), sum(dut_val), sum(duty), sum(gen_val)
                    FROM tariff.imports WHERE month = %s GROUP BY 1, 2, 3""", (month,))
    with conn.cursor() as cur:
        cur.executemany("INSERT INTO tariff.countries VALUES (%s,%s) ON CONFLICT (cty) DO NOTHING", countries)
        cur.executemany("INSERT INTO tariff.commodities VALUES (%s,%s,%s) ON CONFLICT (hts10) DO NOTHING", comms)
    mark(conn, f"imports_{month:%Y-%m}", n, f"U.S. Census Bureau merchandise import file, {month:%B %Y}", imdb_url(month), month,
         f"released {parsedate_to_datetime(released):%Y-%m-%d}" if released else None)
    status(f"tariff: imports {month:%Y-%m} {n} rows")


def imports(start: str = "2017-01", status=print) -> int:
    """Exit code: 0 done, 75 Census is down, 1 something failed."""
    bad = Problems("tariff imports", status)
    out = RAW / "imdb"
    out.mkdir(parents=True, exist_ok=True)
    first = dt.date.fromisoformat(start + "-01")
    with db.connect() as conn:
        setup(conn)
        have = {r[0] for r in conn.execute("SELECT as_of FROM tariff.loads WHERE name LIKE 'imports_%'")}
        conn.commit()
        for month in sorted((m for m in published_months() if m >= first and m not in have), reverse=True):   # newest first
            path = out / f"IMDB{month:%y%m}.ZIP"
            try:
                if not path.exists():
                    r = fetch.download(imdb_url(month), path, source="census_imports", heavy=True, status=status)
                    if r.deferred:
                        status(f"tariff: {month:%Y-%m} deferred to the quiet hours")
                        continue
                else:
                    rawarchive.archive_file("census_imports", path, url=imdb_url(month))
                load_month(conn, month, path, status, r.last_modified)
                path.unlink()                    # the archive keeps it
            except Exception as e:  # noqa: BLE001
                conn.rollback()
                bad.add(f"{month:%Y-%m}", e)
    return bad.code(True)


# ------------------------------------------------------------------------------------------------ 3. Section 232 / 301
FR = "https://www.federalregister.gov/api/v1/documents.json"
FIELDS = ["document_number", "title", "type", "publication_date", "html_url", "pdf_url", "raw_text_url", "abstract", "agencies"]
SEARCHES = [
    ("301", {"conditions[term]": '"section 301"', "conditions[agencies][]": "trade-representative-office-of-united-states"}),
    ("232", {"conditions[term]": '"section 232"', "conditions[type][]": "PRESDOCU"}),
    ("232", {"conditions[term]": '"section 232"', "conditions[agencies][]": "industry-and-security-bureau"}),
    ("232", {"conditions[term]": '"section 232" tariff', "conditions[agencies][]": "international-trade-administration"}),
    ("201", {"conditions[term]": '"section 201" safeguard', "conditions[type][]": "PRESDOCU"}),
]
CODE = re.compile(r"(?<![\d.])(\d{4}\.\d{2}\.\d{2}(?:\.?\d{2})?|\d{10})(?![\d.])")


def codes_in(text: str) -> set[str]:
    out = set()
    for m in CODE.findall(text or ""):
        d = digits(m)
        if 1 <= int(d[:2]) <= 97 or d.startswith("99"):
            if "." in m or re.match(r"(72|73|76|84|85|87|94)", d):     # a bare 10-digit run is only trusted in the metals and machinery chapters
                out.add(d)
    return out


def actions(status=print) -> None:
    docs: dict[str, tuple[str, dict]] = {}
    for program, q in SEARCHES:
        page = 1
        while True:
            j = fetch.get(FR, params={**q, "fields[]": FIELDS, "per_page": 1000, "page": page, "order": "newest"}, crawl=False).json()
            for d in j.get("results") or []:
                docs.setdefault(d["document_number"], (program, d))
            if page >= (j.get("total_pages") or 1) or page >= 5:
                break
            page += 1
        status(f"tariff: {program} search, {len(docs)} documents so far")
    out = RAW / "fr"
    out.mkdir(parents=True, exist_ok=True)
    with db.connect() as conn:
        setup(conn)
        done = {r[0] for r in conn.execute("SELECT doc FROM tariff.actions WHERE text_read")}
        for i, (doc, (program, d)) in enumerate(sorted(docs.items())):
            if doc in done:
                continue
            text, read = "", False
            path = out / f"{doc}.txt"
            try:
                if not path.exists():
                    resp = fetch.get(f"https://www.govinfo.gov/content/pkg/FR-{d.get('publication_date')}/html/{doc}.htm", crawl=False)
                    if resp.status_code != 200 or len(resp.text) < 200 or "<title>Federal Register :: Request Access" in resp.text:
                        raise ValueError(f"HTTP {resp.status_code}")
                    path.write_text(resp.text)
                text, read = path.read_text(), True
            except Exception as e:  # noqa: BLE001
                status(f"tariff: {doc} text not read ({str(e)[:80]})")
            title = d.get("title") or ""
            conn.execute("""INSERT INTO tariff.actions (doc, program, title, type, published, agencies, abstract, url, pdf, exclusion, text_read)
                            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (doc) DO UPDATE SET text_read = excluded.text_read""",
                         (doc, program, title, d.get("type"), d.get("publication_date"),
                          ", ".join(a.get("name") or a.get("raw_name") or "" for a in d.get("agencies") or []), d.get("abstract"),
                          d.get("html_url"), d.get("pdf_url"), "exclusion" in (title + " " + (d.get("abstract") or "")).lower(), read))
            with conn.cursor() as cur:
                cur.executemany("INSERT INTO tariff.action_codes VALUES (%s,%s) ON CONFLICT DO NOTHING", [(doc, c) for c in codes_in(text)])
            conn.commit()
            if i % 200 == 0:
                status(f"tariff: actions {i}/{len(docs)}")
        n = conn.execute("SELECT count(*) FROM tariff.actions").fetchone()[0]
        newest = conn.execute("SELECT max(published) FROM tariff.actions").fetchone()[0]
        mark(conn, "actions", n, "Federal Register: Section 232, 301 and 201 documents", "https://www.federalregister.gov/", newest)
        status(f"tariff: {n} actions, newest {newest}")
    for f in out.glob("*.txt"):
        pass
    fetch.archive_dir("tariff_fr", out)


# ------------------------------------------------------------------------------------------------ 4. Section 232 exclusions
S3 = "https://mirrulations.s3.amazonaws.com/"
DOCKETS = {"BIS-2018-0006": "steel", "BIS-2018-0002": "aluminum"}


def s3_keys(prefix: str):
    token = None
    while True:
        q = {"list-type": "2", "prefix": prefix, "max-keys": "1000"}
        if token:
            q["continuation-token"] = token
        x = fetch.get(S3 + "?" + urllib.parse.urlencode(q), crawl=False).text
        yield from re.findall(r"<Key>([^<]+\.json)</Key>", x)
        m = re.search(r"<NextContinuationToken>([^<]+)<", x)
        if not m:
            return
        token = m.group(1)


def one_doc(key: str):
    for _ in range(3):
        try:
            r = fetch.get(S3 + urllib.parse.quote(key), crawl=False, timeout=60)
            d = r.json()["data"]
            a = d["attributes"]
            return {"id": d["id"], "title": a.get("title"), "type": a.get("documentType"), "posted": (a.get("postedDate") or "")[:10] or None,
                    "org": a.get("organization"), "first": a.get("firstName"), "last": a.get("lastName"), "on": a.get("commentOnDocumentId")}
        except Exception as e:  # noqa: BLE001
            err = e
    return {"error": str(err)[:100], "key": key}


def fetch_docket(docket: str, status=print) -> Path:
    out = RAW / "regs" / f"{docket}.jsonl.gz"
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        return out
    keys = []
    for kind in ("documents", "comments"):
        keys += list(s3_keys(f"raw-data/BIS/{docket}/text-{docket}/{kind}/"))
    status(f"tariff: {docket} {len(keys)} filings to read")
    part = out.with_suffix(".part")
    bad = 0
    with gzip.open(part, "wt") as f, ThreadPoolExecutor(16) as pool:
        for i, rec in enumerate(pool.map(one_doc, keys, chunksize=1)):
            if "error" in rec:
                bad += 1
            else:
                f.write(json.dumps(rec) + "\n")
            if i and i % 20000 == 0:
                status(f"tariff: {docket} {i}/{len(keys)} ({bad} unreadable)")
    if bad > len(keys) * 0.01:
        raise ValueError(f"{docket}: {bad} of {len(keys)} filings unreadable")
    part.rename(out)
    rawarchive.archive_file("tariff_regs", out, url=f"{S3}raw-data/BIS/{docket}/")
    status(f"tariff: {docket} saved, {bad} unreadable")
    return out


CLASSES = r"(?:Carbon and Alloy (?:Flat|Long|Pipe and Tube|Semi-Finished)|Stainless Products|Aluminum[^-]*)"
BODY = re.compile(rf"^(?P<company>.+?)\s+-\s+(?P<cls>{CLASSES}[^-]*?(?:-Finished)?)\s*-\s*(?:HTS\s*)?(?P<code>\d{{10}})\b", re.I)
GENERIC = re.compile(r"^(?P<company>.+?)\s+-\s+(?P<cls>[^-]*(?:-Finished)?[^-]*?)\s*-\s*(?:HTS\s*)?(?P<code>\d{10})\b")
LEAD = re.compile(r"^(?:EXCLUSION\s+(?P<dec>GRANTED|DENIED)\s*[-–:]\s*|(?P<req>BIS-\d{4}-\d{4}-\d+)\s*[-–]\s*)", re.I)
NOT_A_COMPANY = {"anonymous", "anonymous anonymous", "na", "none", "n a", "public"}
SUFFIX = re.compile(r"\b(inc|llc|corp|corporation|company|co|ltd|lp|industries|steel|aluminum|metals?|group|usa|america|mfg|manufacturing|products|tube|works)\b", re.I)


def company(name: str | None) -> tuple[str | None, str | None]:
    if not name:
        return None, None
    n = re.sub(r"\s+", " ", name.replace("_", " ")).strip(" .,-") if "_" in name else re.sub(r"\s+", " ", name).strip(" ,-")
    if n.lower().strip(".") in NOT_A_COMPANY:
        return None, None
    k = core(n)
    return (n[:200], k[:200]) if k and len(k) >= 3 else (None, None)


def objector_of(rec: dict) -> str | None:
    """The filing organization. A person's own name is never stored."""
    if rec.get("org"):
        return rec["org"]
    joined = " ".join(x for x in (rec.get("first"), rec.get("last")) if x)
    return joined if joined and SUFFIX.search(joined) else None


def parse(docket: str, rec: dict) -> tuple | None:
    title = re.sub(r"\s+", " ", (rec.get("title") or "").replace("–", "-")).strip()
    kind = decision = request_no = None
    rest = title
    m = LEAD.match(title)
    if m:
        rest = title[m.end():]
        if m.group("dec"):
            kind, decision, request_no = "request", m.group("dec").lower(), rec["id"]
        else:
            request_no = m.group("req")
    low = title.lower()
    if re.search(r"\bsurrebuttal\b", low):
        kind = "surrebuttal"
    elif re.search(r"\brebuttal\b", low):
        kind = "rebuttal"
    elif re.search(r"\bobjection\b", low):
        kind = "objection"
    elif "decision memo" in low:
        kind = "memo"
    b = BODY.match(rest) or GENERIC.match(rest)
    if not b and not kind:
        return None
    if not kind:
        kind, request_no = "request", request_no or rec["id"]
    req, req_key = company(b.group("company")) if b and kind in ("request", "objection") else (None, None)
    obj, obj_key = company(objector_of(rec)) if kind == "objection" else (None, None)
    if not request_no:
        found = re.search(r"BIS-\d{4}-\d{4}-\d+", title)
        request_no = found.group(0) if found else rec.get("on")
    return (rec["id"], docket, DOCKETS[docket], kind, decision, request_no, req, req_key, obj, obj_key,
            b.group("cls").strip()[:80] if b else None, b.group("code") if b else None, rec.get("posted"), title[:400])


def exclusions(status=print) -> None:
    with db.connect() as conn:
        setup(conn)
        for docket in DOCKETS:
            path = fetch_docket(docket, status)
            rows, total = {}, 0
            with gzip.open(path, "rt") as f:
                for line in f:
                    rec = json.loads(line)
                    total += 1
                    row = parse(docket, rec)
                    if row:
                        rows[row[0]] = row
            conn.execute("DELETE FROM tariff.exclusions WHERE docket = %s", (docket,))
            n = copy(conn, "tariff.exclusions", "doc_id, docket, metal, kind, decision, request_no, requester, requester_key, objector, objector_key, product_class, hts10, posted, title",
                     rows.values())
            newest = max((r[12] for r in rows.values() if r[12]), default=None)
            mark(conn, f"exclusions_{docket}", n, f"regulations.gov docket {docket} ({DOCKETS[docket]} exclusions)",
                 f"https://www.regulations.gov/docket/{docket}", newest, f"{total} filings read")
            status(f"tariff: {docket} {n} of {total} filings parsed")


# ------------------------------------------------------------------------------------------------ Commerce 232 Exclusions Portal
# The portal's Public Data Extract as the Internet Archive captured it. The exclusion process was ended by the February 10, 2025
# proclamations, so this is a historical set; the copy stops in January 2022 (no later capture exists).
PORTAL_URL = "https://web.archive.org/web/20220122162222id_/https://232app.azurewebsites.net/data/BIS232Data.zip"
PORTAL_CAPTURE = dt.date(2022, 1, 22)


def portal_rows(z: zipfile.ZipFile, name: str):
    csv.field_size_limit(10_000_000)
    with z.open(name) as f:
        yield from csv.DictReader(io.TextIOWrapper(f, encoding="utf-16", newline=""))


def portal_date(v: str | None) -> dt.date | None:
    v = (v or "").strip()
    for fmt, n in (("%Y-%m-%d", 10), ("%m/%d/%Y", None), ("%m/%d/%y", None)):
        try:
            return dt.datetime.strptime(v[:n] if n else v.split(" ")[0], fmt).date()
        except ValueError:
            pass
    return None


def decision_of(status: str | None) -> str | None:
    low = (status or "").lower()
    if re.search(r"grant|approv", low):
        return "granted"
    return "denied" if re.search(r"den(y|ied)", low) else None


def portal(status=print) -> None:
    """Portal requests and objections into tariff.exclusions (docket '232-portal'). Contact names, phones and emails in the
    extract are never read into the database."""
    path = RAW / "portal" / "BIS232Data.zip"
    if not path.exists():
        r = fetch.download(PORTAL_URL, path, source="tariff_232portal", heavy=True, status=status)
        if r.deferred:
            status("tariff: portal extract deferred to the quiet hours")
            return
    metal = lambda v: "aluminum" if "alum" in (v or "").lower() else "steel"   # noqa: E731
    with db.connect() as conn, zipfile.ZipFile(path) as z:
        setup(conn)
        conn.execute("SET statement_timeout = 0")
        conn.execute("DELETE FROM tariff.exclusions WHERE docket = '232-portal'")
        dates: dict[str, dt.date] = {}
        statuses: dict[str, int] = defaultdict(int)

        def requests_():
            for row in portal_rows(z, "ExclusionRequests.txt"):
                er = (row.get("ERId") or "").strip()
                if not er:
                    continue
                name, key = company(row.get("RequestingOrg_OrgLegalName") or row.get("Company"))
                day = portal_date(row.get("PublishDate"))
                if day:
                    dates[er] = day
                st = (row.get("PublicStatus") or "").strip()
                statuses[st] += 1
                code = digits(row.get("HTSUSCode_From_JSON"))[:10] or None
                yield (f"portal-ER-{er}", "232-portal", metal(row.get("MetalClass")), "request", decision_of(st), er, name, key, None, None,
                       (row.get("MetalClass") or "")[:80] or None, code, day, st[:400] or None)

        cols = ("doc_id, docket, metal, kind, decision, request_no, requester, requester_key, objector, objector_key, product_class, "
                "hts10, posted, title")
        n = copy(conn, "tariff.exclusions", cols, requests_())
        status(f"tariff: portal {n} requests; status values: {dict(sorted(statuses.items(), key=lambda x: -x[1])[:12])}")

        def objections():
            seen = set()
            for row in portal_rows(z, "ObjectionFilings.txt"):
                of, er = (row.get("OFId") or "").strip(), (row.get("ERID") or "").strip()
                if not of or of in seen:
                    continue
                seen.add(of)
                req, rk = company(row.get("ExclusionRequestingOrg_OrgLegalName"))
                obj, ok = company(row.get("ObjectionFilingOrg_OrgLegalName"))
                code = digits(row.get("HTSUSCode_From_JSON"))[:10] or None
                yield (f"portal-OF-{of}", "232-portal", metal(row.get("MetalClass")), "objection", None, er or None, req, rk, obj, ok,
                       (row.get("MetalClass") or "")[:80] or None, code, dates.get(er), None)

        m = copy(conn, "tariff.exclusions", cols, objections())
        if n < 50000 or not any(statuses):
            raise ValueError(f"portal extract looks wrong: {n} requests")
        mark(conn, "exclusions_portal", n + m, "Commerce 232 Exclusions Portal public data extract", "https://232app.azurewebsites.net/data/BIS232Data.zip",
             max(dates.values()), f"historical; copy captured by the Internet Archive on {PORTAL_CAPTURE}; {n} requests, {m} objections")
        status(f"tariff: portal {n} requests, {m} objections, newest {max(dates.values())}")


# ------------------------------------------------------------------------------------------------ cross-references
LINK_KINDS = ["formd", "sec", "adv", "fed", "contractor", "lda_client", "org", "pat_assignee", "ipo_company", "fec_committee",
              "fara_registrant", "f5500"]
PER_KIND = 8


def link(status=print) -> None:
    with db.connect() as conn:
        setup(conn)
        conn.execute("SET statement_timeout = 0")
        conn.execute("TRUNCATE tariff.companies, tariff.company_money, tariff.company_links")
        # one row per company, named as it most often files
        conn.execute("""
            INSERT INTO tariff.companies (key, name, requests, granted, denied, undecided, objections_filed, objected_against, first, last)
            WITH r AS (SELECT requester_key k, count(*) n, count(*) FILTER (WHERE decision='granted') g, count(*) FILTER (WHERE decision='denied') d,
                              count(*) FILTER (WHERE decision IS NULL) u FROM tariff.exclusions WHERE kind='request' AND requester_key IS NOT NULL GROUP BY 1),
                 o AS (SELECT objector_key k, count(*) n FROM tariff.exclusions WHERE kind='objection' AND objector_key IS NOT NULL GROUP BY 1),
                 a AS (SELECT requester_key k, count(*) n FROM tariff.exclusions WHERE kind='objection' AND requester_key IS NOT NULL GROUP BY 1),
                 names AS (SELECT k, mode() WITHIN GROUP (ORDER BY nm) nm, min(posted) f, max(posted) l FROM (
                              SELECT requester_key k, requester nm, posted FROM tariff.exclusions WHERE requester_key IS NOT NULL
                              UNION ALL SELECT objector_key, objector, posted FROM tariff.exclusions WHERE objector_key IS NOT NULL) x GROUP BY k)
            SELECT names.k, nm, coalesce(r.n,0), coalesce(r.g,0), coalesce(r.d,0), coalesce(r.u,0), coalesce(o.n,0), coalesce(a.n,0), f, l
            FROM names LEFT JOIN r USING (k) LEFT JOIN o USING (k) LEFT JOIN a USING (k)""")
        conn.commit()
        keys = {r[0]: r[1] for r in conn.execute("SELECT key, name FROM tariff.companies")}
        status(f"tariff: {len(keys)} companies")
        # other records with the same name core. A one-word name under 6 letters is too common to link.
        usable = [k for k in keys if len(k) >= 6 or " " in k]
        found: dict[tuple[str, str], list] = defaultdict(list)
        for kind, key, name, c, state in conn.execute(
                "SELECT kind, key, name, core, state FROM xref_names WHERE core = ANY(%s) AND kind = ANY(%s)", (usable, LINK_KINDS)):
            found[(c, kind)].append((key, name, state))
        rows = []
        for (c, kind), hits in found.items():
            if len(hits) > 40:          # a name this common cannot be pinned to one company
                continue
            for key, name, state in hits[:PER_KIND]:
                rows.append((c, kind, key, name, "FUZZY: same company name" + (f" ({state})" if state else "")))
        copy(conn, "tariff.company_links", "key, dst_kind, dst_key, dst_name, how", rows)
        conn.execute("UPDATE tariff.companies c SET links = x.n FROM (SELECT key, count(*) n FROM tariff.company_links GROUP BY key) x WHERE x.key = c.key")
        conn.commit()
        status(f"tariff: {len(rows)} links")
        money(conn, keys, status)
        xlinks(conn, status)
        mark(conn, "companies", len(keys), "Companies named in the exclusion filings, matched by name", "/tariffs/exclusions", dt.date.today())


def money(conn, keys: dict, status=print) -> None:
    """Campaign money, 2018 cycle on: gifts by people who listed the company as employer, and what committees sponsored
    by the company (connected organization) gave to other committees. Exact name-core match only."""
    usable = {k for k in keys if len(k) >= 6 or " " in k}
    employers: dict[str, str] = {}
    totals: dict[tuple[str, int], list] = defaultdict(lambda: [0, 0])
    for cycle in (2018, 2020, 2022, 2024, 2026):
        with conn.cursor(name=f"emp{cycle}") as cur:
            cur.execute("""SELECT employer, sum(amount), count(*) FROM fec_contributions
                           WHERE cycle = %s AND employer IS NOT NULL AND entity_type = 'IND' AND amount > 0 AND coalesce(memo_cd,'') <> 'X'
                           GROUP BY employer""", (cycle,))
            for emp, amt, n in cur:
                c = employers.get(emp)
                if c is None:
                    c = employers[emp] = core(emp) or ""
                if c in usable:
                    t = totals[(c, cycle)]
                    t[0] += amt
                    t[1] += n
        conn.commit()
        status(f"tariff: employee gifts matched through {cycle}")
    with conn.cursor() as cur:
        cur.executemany("INSERT INTO tariff.company_money VALUES (%s,%s,'employees',%s,%s)", [(k, c, v[0], v[1]) for (k, c), v in totals.items()])
    pacs: dict[tuple[str, int, str], str] = {}
    for cycle, cid, org in conn.execute("""SELECT cycle, cmte_id, connected_org FROM fec_committees
                                           WHERE cycle >= 2018 AND connected_org IS NOT NULL AND connected_org <> 'NONE'"""):
        c = core(org)
        if c in usable:
            pacs[(c, cycle, cid)] = org
    for (c, cycle, cid), org in pacs.items():
        r = conn.execute("""SELECT sum(amount), count(*) FROM fec_contributions WHERE cycle=%s AND other_id <> '' AND cmte_id <> %s
                            AND other_id = %s AND amount > 0 AND coalesce(memo_cd,'') <> 'X'""", (cycle, cid, cid)).fetchone()
        if r[0]:
            conn.execute("""INSERT INTO tariff.company_money VALUES (%s,%s,'pac',%s,%s) ON CONFLICT (key, cycle, kind)
                            DO UPDATE SET amount = tariff.company_money.amount + excluded.amount, gifts = tariff.company_money.gifts + excluded.gifts""",
                         (c, cycle, r[0], r[1]))
        conn.execute("""INSERT INTO tariff.company_links VALUES (%s,'fec_committee',%s,%s,'EXACT: FEC committee lists the company as its connected organization')
                        ON CONFLICT DO NOTHING""", (c, cid, org))
    conn.execute("""UPDATE tariff.companies c SET pac_given = x.p, employee_given = x.e, employee_gifts = x.n FROM (
                      SELECT key, sum(amount) FILTER (WHERE kind='pac') p, sum(amount) FILTER (WHERE kind='employees') e,
                             sum(gifts) FILTER (WHERE kind='employees') n FROM tariff.company_money GROUP BY key) x WHERE x.key = c.key""")
    conn.commit()
    status(f"tariff: campaign money for {len({k for k, _ in totals})} companies, {len(pacs)} committee-cycles")


def xlinks(conn, status=print) -> None:
    """Both directions, so the other record's page links back here (linker 'tariff': kept by the nightly xlinks rebuild)."""
    conn.execute("DELETE FROM xlinks WHERE linker = 'tariff'")
    conn.execute("""INSERT INTO xlinks (src_kind, src_key, src_name, dst_kind, dst_key, dst_name, how, linker)
        SELECT 'tariff_company', l.key, c.name, l.dst_kind, l.dst_key, l.dst_name, l.how, 'tariff'
        FROM tariff.company_links l JOIN tariff.companies c USING (key) ON CONFLICT DO NOTHING""")
    conn.execute("""INSERT INTO xlinks (src_kind, src_key, src_name, dst_kind, dst_key, dst_name, how, linker)
        SELECT l.dst_kind, l.dst_key, l.dst_name, 'tariff_company', l.key, c.name, l.how, 'tariff'
        FROM tariff.company_links l JOIN tariff.companies c USING (key) ON CONFLICT DO NOTHING""")
    conn.execute("""INSERT INTO xref_names (kind, key, name, core) SELECT 'tariff_company', key, name, key FROM tariff.companies
        ON CONFLICT (kind, key) DO UPDATE SET name = excluded.name""")
    conn.commit()
    status("tariff: cross-links written")


def status_cmd() -> None:
    with db.connect() as conn:
        for r in conn.execute("SELECT name, rows, as_of FROM tariff.loads ORDER BY name"):
            print(*r)


def hts_file(path: str, release: str, day: str, status=print) -> None:
    with db.connect() as conn:
        setup(conn)
        current(conn, status, verified=(Path(path), release, dt.date.fromisoformat(day)))


def main(argv=None) -> None:
    fetch.cli_init(argv)
    p = argparse.ArgumentParser()
    p.add_argument("cmd", nargs="+", choices=["hts", "hts-file", "imports", "actions", "exclusions", "portal", "notes", "link", "status"])
    p.add_argument("--file")
    p.add_argument("--release")
    p.add_argument("--downloaded")
    p.add_argument("--from", dest="start", default="2017-01")
    a = p.parse_args(argv)
    say = lambda *x: print(f"{dt.datetime.now():%H:%M:%S}", *x, flush=True)  # noqa: E731
    for c in a.cmd:
        rc = {"hts": lambda: hts(say), "imports": lambda: imports(a.start, say), "actions": lambda: actions(say),
         "exclusions": lambda: exclusions(say), "link": lambda: link(say), "status": status_cmd, "portal": lambda: portal(say), "notes": lambda: notes(a.file, say),
         "hts-file": lambda: hts_file(a.file, a.release, a.downloaded, say)}[c]()
        if c == "imports" and rc:
            raise SystemExit(rc)


if __name__ == "__main__":
    main()
