"""Court docket intake (owner request 2026-12-09): files the Windows docket VM drops in /data/dockets/incoming/ become rows.

No AI anywhere in this module: parsing is rules, mapping is by header and key synonyms, and anything it cannot place is kept whole.

Folder convention (the VM pushes with scp to /incoming, which is /data/dockets/incoming/ here):
    incoming/<source>/...            <source> = the court or county, e.g. harris-tx, marion-in (any label; it keys the cases)
    incoming/<source>/<case_number>/<file>   a document (PDF, HTML, image, ...) in a case folder is linked to that case
    incoming/<source>/<case_number>__<anything>.pdf   or a file whose name starts with the case number and "__"
    incoming/<anything>.json|.csv    a file directly in incoming has source "unlabeled"
What is read:
    .json / .jsonl / .ndjson   a list of cases, {"cases": [...]}, or one case; nested parties, events (docket entries / register of
                               actions), charges and documents are understood under their usual names
    .csv / .tsv                a cases file, a parties file, an events file or a charges file (told apart by the header); rows join on case number
    .zip                       unpacked, and each member handled as above
    anything else              kept and registered as a document (linked to a case when the folder or file name gives its number)
Originals are never deleted: a loaded file moves to /data/dockets/archive/<date>/, a file that fails to /data/dockets/failed/
with the error in dockets.files. The same bytes (sha256) are loaded once. Rows that are not a case, party, event or charge are kept in
dockets.raw_rows, so nothing is lost. Nothing here is public: there are no pages on dockets yet.

    python -m loader.dockets init      create the tables
    python -m loader.dockets run       load every file in incoming/ that has stopped changing (cron every 10 minutes)
    python -m loader.dockets status    counts by source, files waiting, failures
    python -m loader.dockets retry     put failed files back in incoming/ for another try
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import shutil
import sys
import time
import zipfile
from datetime import date, datetime
from pathlib import Path

from loader import db

ROOT = Path(os.environ.get("DOCKETS_ROOT", "/data/dockets"))
SETTLE = int(os.environ.get("DOCKETS_SETTLE_SECONDS", "60"))        # a file changed within this many seconds is still arriving

DDL = """
CREATE SCHEMA IF NOT EXISTS dockets;
CREATE TABLE IF NOT EXISTS dockets.files (id bigserial PRIMARY KEY, sha256 text UNIQUE NOT NULL, source text, name text, orig_path text,
    stored_path text, size bigint, kind text, status text NOT NULL DEFAULT 'new', rows_seen integer DEFAULT 0, rows_loaded integer DEFAULT 0,
    error text, received timestamptz DEFAULT now(), loaded timestamptz);
CREATE TABLE IF NOT EXISTS dockets.cases (id bigserial PRIMARY KEY, source text NOT NULL, court text NOT NULL DEFAULT '', case_number text NOT NULL,
    case_type text, title text, status text, filed_date date, disposition_date date, judge text, jurisdiction text,
    raw jsonb, first_file_id bigint, last_file_id bigint, first_seen timestamptz DEFAULT now(), updated timestamptz DEFAULT now(),
    UNIQUE (source, court, case_number));
CREATE INDEX IF NOT EXISTS dockets_cases_num ON dockets.cases (case_number);
CREATE INDEX IF NOT EXISTS dockets_cases_filed ON dockets.cases (filed_date);
CREATE TABLE IF NOT EXISTS dockets.parties (id bigserial PRIMARY KEY, case_id bigint NOT NULL REFERENCES dockets.cases(id) ON DELETE CASCADE,
    role text NOT NULL DEFAULT '', name text NOT NULL, name_norm text NOT NULL, kind text, address text, attorney text, raw jsonb, file_id bigint,
    UNIQUE (case_id, role, name_norm));
CREATE INDEX IF NOT EXISTS dockets_parties_name ON dockets.parties (name_norm);
CREATE TABLE IF NOT EXISTS dockets.events (id bigserial PRIMARY KEY, case_id bigint NOT NULL REFERENCES dockets.cases(id) ON DELETE CASCADE,
    event_date date, event_type text, description text, amount numeric, raw jsonb, file_id bigint, dedupe text NOT NULL, UNIQUE (case_id, dedupe));
CREATE INDEX IF NOT EXISTS dockets_events_date ON dockets.events (event_date);
CREATE TABLE IF NOT EXISTS dockets.charges (id bigserial PRIMARY KEY, case_id bigint NOT NULL REFERENCES dockets.cases(id) ON DELETE CASCADE,
    count_no text, statute text, description text, level text, disposition text, disposition_date date, party text, raw jsonb, file_id bigint,
    dedupe text NOT NULL, UNIQUE (case_id, dedupe));
CREATE TABLE IF NOT EXISTS dockets.documents (id bigserial PRIMARY KEY, file_id bigint NOT NULL, case_id bigint REFERENCES dockets.cases(id) ON DELETE SET NULL,
    source text, case_hint text, name text, doc_type text, doc_date date, UNIQUE (file_id));
CREATE INDEX IF NOT EXISTS dockets_docs_case ON dockets.documents (case_id);
CREATE TABLE IF NOT EXISTS dockets.raw_rows (id bigserial PRIMARY KEY, file_id bigint NOT NULL, row_no integer, data jsonb, why text);
"""

# --- reading keys and values -------------------------------------------------------------------------------------------------

def k(s) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(s).lower())


CASE_KEYS = {
    "case_number": "casenumber caseno caseid casenum causenumber cause docketnumber docketno docket number cn casenbr casenumberformatted",
    "court": "court courtname courtlocation division courtid courtcode",
    "jurisdiction": "jurisdiction county venue district",
    "case_type": "casetype type category casecategory caseclass casesubtype",
    "title": "style casestyle title caption casename casetitle styleofcase",
    "status": "status casestatus currentstatus",
    "filed_date": "filed filedate fileddate datefiled filingdate dateopened opened casefiled casefileddate",
    "disposition_date": "dispositiondate disposeddate closeddate dateclosed disposed closed datedisposed",
    "judge": "judge judicialofficer presidingjudge assignedjudge officer",
}
PARTY_KEYS = {
    "name": "name partyname fullname party defendant plaintiff respondent petitioner entity",
    "role": "role partytype type partyrole connection",
    "address": "address partyaddress",
    "attorney": "attorney counsel attorneyname lawyer",
}
EVENT_KEYS = {
    "event_date": "date eventdate entrydate filedate fileddate filingdate datefiled hearingdate actiondate postdate",
    "event_type": "type eventtype entrytype action event code docketcode",
    "description": "description text entry docketentry eventdescription comment note details proceeding",
    "amount": "amount fee fees costs fine fineamount balance judgmentamount",
}
CHARGE_KEYS = {
    "count_no": "count countno chargenumber chargeno number seq",
    "statute": "statute statutecode code section offensecode chargecode",
    "description": "description offense offensedescription charge chargedescription",
    "level": "level degree severity class offenselevel",
    "disposition": "disposition dispositiontype result outcome",
    "disposition_date": "dispositiondate dateofdisposition",
    "party": "defendant party name",
}
NEST = {"parties": "parties party litigants defendants participants",
        "events": "events docketentries docket entries registerofactions roa proceedings actions history filings",
        "charges": "charges counts offenses offences",
        "documents": "documents files attachments images"}
_idx = {name: {syn: field for field, syns in m.items() for syn in syns.split()} for name, m in
        (("case", CASE_KEYS), ("party", PARTY_KEYS), ("event", EVENT_KEYS), ("charge", CHARGE_KEYS))}
_nest = {syn: field for field, syns in NEST.items() for syn in syns.split()}


def pick(row: dict, kind: str) -> dict:
    """The row's values under our field names. The first key that maps to a field wins; exact field names always win."""
    out, taken = {}, set()
    table = _idx[kind]
    for key, val in row.items():
        f = table.get(k(key))
        if f and f not in out and val not in (None, ""):
            out[f] = val
            taken.add(key)
    return out


DATE_FORMATS = ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%Y/%m/%d", "%m-%d-%Y", "%B %d, %Y", "%b %d, %Y", "%d-%b-%Y", "%Y%m%d", "%m/%d/%Y %I:%M %p")


def to_date(v) -> date | None:
    if v in (None, ""):
        return None
    if isinstance(v, (date, datetime)):
        return v.date() if isinstance(v, datetime) else v
    s = str(v).strip()
    s = re.sub(r"[T ]\d{1,2}:\d{2}(:\d{2})?(\.\d+)?(Z|[+-]\d{2}:?\d{2})?$", "", s) if re.match(r"^\d{4}-\d{2}-\d{2}[T ]", s) else s
    for f in DATE_FORMATS:
        try:
            d = datetime.strptime(s, f).date()
            return d if 1800 <= d.year <= 2100 else None
        except ValueError:
            pass
    return None


def to_money(v) -> float | None:
    if v in (None, ""):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = re.sub(r"[^0-9.\-()]", "", str(v))
    neg = s.startswith("(") and s.endswith(")")
    s = s.strip("()")
    try:
        x = float(s)
    except ValueError:
        return None
    return -x if neg else x


def norm_name(s: str) -> str:
    s = re.sub(r"\s+", " ", str(s)).strip()
    if "," in s and s.count(",") == 1 and not re.search(r"\b(inc|llc|llp|ltd|corp|co|company|county|city|state|of)\b", s, re.I):
        last, first = [x.strip() for x in s.split(",")]
        s = f"{first} {last}"
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


ORG_WORDS = re.compile(r"\b(inc|llc|l\.l\.c|llp|ltd|corp|corporation|co|company|bank|county|city|state|people|united states|department|dept|"
                       r"university|hospital|trust|association|partnership|foundation|authority|district|board)\b", re.I)


def party_kind(name: str) -> str:
    return "org" if ORG_WORDS.search(name) else "person"


def md5(*parts) -> str:
    return hashlib.md5("|".join("" if p is None else str(p) for p in parts).encode()).hexdigest()


def js(o) -> str:
    return json.dumps(o, default=str, ensure_ascii=False)


# --- turning one file into rows ---------------------------------------------------------------------------------------------

class Loader:
    def __init__(self, conn, file_id: int, source: str):
        self.conn, self.fid, self.source = conn, file_id, source
        self.seen = self.loaded = 0
        self._case_ids: dict[tuple, int] = {}

    def raw(self, row_no: int, data, why: str) -> None:
        self.conn.execute("INSERT INTO dockets.raw_rows (file_id, row_no, data, why) VALUES (%s,%s,%s::jsonb,%s)", (self.fid, row_no, js(data), why))

    def case_id(self, number: str, court: str = "", fields: dict | None = None, raw=None) -> int:
        number, court = str(number).strip(), str(court or "").strip()
        key = (court, number)
        f = fields or {}
        vals = (f.get("case_type"), f.get("title"), f.get("status"), to_date(f.get("filed_date")), to_date(f.get("disposition_date")),
                f.get("judge"), f.get("jurisdiction"))
        if key in self._case_ids and not fields:
            return self._case_ids[key]
        row = self.conn.execute("""INSERT INTO dockets.cases (source, court, case_number, case_type, title, status, filed_date, disposition_date, judge,
                                       jurisdiction, raw, first_file_id, last_file_id)
                                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s)
                                   ON CONFLICT (source, court, case_number) DO UPDATE SET
                                     case_type = coalesce(excluded.case_type, dockets.cases.case_type), title = coalesce(excluded.title, dockets.cases.title),
                                     status = coalesce(excluded.status, dockets.cases.status), filed_date = coalesce(excluded.filed_date, dockets.cases.filed_date),
                                     disposition_date = coalesce(excluded.disposition_date, dockets.cases.disposition_date),
                                     judge = coalesce(excluded.judge, dockets.cases.judge), jurisdiction = coalesce(excluded.jurisdiction, dockets.cases.jurisdiction),
                                     raw = coalesce(excluded.raw, dockets.cases.raw), last_file_id = excluded.last_file_id, updated = now()
                                   RETURNING id""",
                                (self.source, court, number, *[str(v) if isinstance(v, str) and False else v for v in vals],
                                 js(raw) if raw is not None else None, self.fid, self.fid)).fetchone()
        self._case_ids[key] = row[0]
        return row[0]

    def add_party(self, cid: int, p: dict, raw=None) -> bool:
        name = str(p.get("name") or "").strip()
        if not name:
            return False
        role = str(p.get("role") or "").strip().lower()
        self.conn.execute("""INSERT INTO dockets.parties (case_id, role, name, name_norm, kind, address, attorney, raw, file_id)
                             VALUES (%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s) ON CONFLICT (case_id, role, name_norm) DO UPDATE SET
                             address = coalesce(excluded.address, dockets.parties.address), attorney = coalesce(excluded.attorney, dockets.parties.attorney)""",
                          (cid, role, name[:400], norm_name(name), party_kind(name), p.get("address"), p.get("attorney"), js(raw) if raw else None, self.fid))
        return True

    def add_event(self, cid: int, e: dict, raw=None) -> bool:
        d, desc = to_date(e.get("event_date")), (str(e.get("description") or "").strip() or None)
        typ = str(e.get("event_type") or "").strip() or None
        if not (d or desc or typ):
            return False
        self.conn.execute("""INSERT INTO dockets.events (case_id, event_date, event_type, description, amount, raw, file_id, dedupe)
                             VALUES (%s,%s,%s,%s,%s,%s::jsonb,%s,%s) ON CONFLICT (case_id, dedupe) DO NOTHING""",
                          (cid, d, typ, desc, to_money(e.get("amount")), js(raw) if raw else None, self.fid, md5(d, typ, desc)))
        return True

    def add_charge(self, cid: int, c: dict, raw=None) -> bool:
        if not (c.get("statute") or c.get("description")):
            return False
        self.conn.execute("""INSERT INTO dockets.charges (case_id, count_no, statute, description, level, disposition, disposition_date, party, raw, file_id, dedupe)
                             VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s) ON CONFLICT (case_id, dedupe) DO NOTHING""",
                          (cid, c.get("count_no"), c.get("statute"), c.get("description"), c.get("level"), c.get("disposition"),
                           to_date(c.get("disposition_date")), c.get("party"), js(raw) if raw else None, self.fid,
                           md5(c.get("count_no"), c.get("statute"), c.get("description"), c.get("party"))))
        return True

    # -- JSON: one case object, with its nested lists
    def case_object(self, obj: dict, row_no: int) -> None:
        self.seen += 1
        f = pick(obj, "case")
        number = f.get("case_number")
        if number is None or isinstance(number, (dict, list)):
            self.raw(row_no, obj, "no case number")
            return
        nested = {}
        for key, val in obj.items():
            n = _nest.get(k(key))
            if n and isinstance(val, list):
                nested[n] = val
        flat = {a: b for a, b in obj.items() if not (_nest.get(k(a)) and isinstance(b, list))}
        if isinstance(f.get("court"), dict):
            f["court"] = f["court"].get("name") or js(f["court"])
        cid = self.case_id(number, f.get("court", ""), f, flat)
        self.loaded += 1
        for p in nested.get("parties", []):
            p = {"name": p} if isinstance(p, str) else p
            self.add_party(cid, pick(p, "party"), p)
        for e in nested.get("events", []):
            e = {"description": e} if isinstance(e, str) else e
            self.add_event(cid, pick(e, "event"), e)
        for c in nested.get("charges", []):
            c = {"description": c} if isinstance(c, str) else c
            self.add_charge(cid, pick(c, "charge"), c)
        # a case with a defendant/plaintiff string at the top level is a party too
        for role in ("defendant", "plaintiff", "petitioner", "respondent"):
            for key, val in obj.items():
                if k(key) == role and isinstance(val, str) and val.strip():
                    self.add_party(cid, {"name": val, "role": role}, None)

    def json_data(self, data) -> None:
        if isinstance(data, dict):
            cases = next((v for key, v in data.items() if k(key) in ("cases", "results", "records", "data", "items", "dockets") and isinstance(v, list)), None)
            data = cases if cases is not None else [data]
        for i, obj in enumerate(data if isinstance(data, list) else [data], 1):
            if isinstance(obj, dict):
                self.case_object(obj, i)
            else:
                self.seen += 1
                self.raw(i, obj, "not an object")

    # -- CSV: told apart by the header
    def csv_rows(self, rows: list[dict]) -> str:
        if not rows:
            return "empty"
        head = {k(h) for h in rows[0].keys()}
        has = lambda kind: sum(1 for h in head if h in _idx[kind])                     # noqa: E731
        num_col = next((h for h in rows[0].keys() if _idx["case"].get(k(h)) == "case_number"), None)
        if num_col is None:
            for i, r in enumerate(rows, 1):
                self.seen += 1
                self.raw(i, r, "no case number column")
            return "raw"
        is_party = ("name" in {_idx["party"].get(h) for h in head} and ("role" in {_idx["party"].get(h) for h in head}) and
                    not ({_idx["case"].get(h) for h in head} & {"title", "filed_date", "case_type"}))
        is_event = ("description" in {_idx["event"].get(h) for h in head} and ({_idx["event"].get(h) for h in head} & {"event_date", "event_type"}) and
                    not ({_idx["case"].get(h) for h in head} & {"title", "case_type"}))
        is_charge = bool({_idx["charge"].get(h) for h in head} & {"statute", "level", "disposition"}) and "filed_date" not in {_idx["case"].get(h) for h in head}
        kind = "parties" if is_party else "events" if is_event else "charges" if is_charge else "cases"
        court_col = next((h for h in rows[0].keys() if _idx["case"].get(k(h)) == "court"), None)
        for i, r in enumerate(rows, 1):
            self.seen += 1
            number = str(r.get(num_col) or "").strip()
            if not number:
                self.raw(i, r, "empty case number")
                continue
            court = str(r.get(court_col) or "") if court_col else ""
            if kind == "cases":
                self.case_id(number, court, pick(r, "case"), r)
                self.loaded += 1
                # party columns on a cases row (Defendant, Plaintiff, ...) are parties
                for key, val in r.items():
                    if k(key) in ("defendant", "plaintiff", "petitioner", "respondent") and str(val or "").strip():
                        self.add_party(self.case_id(number, court), {"name": val, "role": k(key)})
            else:
                cid = self.case_id(number, court, {"": None} and None)
                ok = (self.add_party(cid, pick(r, "party"), r) if kind == "parties" else
                      self.add_event(cid, pick(r, "event"), r) if kind == "events" else self.add_charge(cid, pick(r, "charge"), r))
                if ok:
                    self.loaded += 1
                else:
                    self.raw(i, r, f"empty {kind} row")
        return kind


CASE_NO = re.compile(r"^[A-Za-z0-9][A-Za-z0-9\-_.:/ ]{2,40}$")


def case_hint(rel: Path) -> str | None:
    """A case number from the folder or file name: <source>/<case>/<file>, or <case>__<rest>.<ext>."""
    parts = rel.parts
    if len(parts) >= 3 and re.search(r"\d", parts[1]) and CASE_NO.match(parts[1]):
        return parts[1]
    stem = rel.name.rsplit(".", 1)[0]
    if "__" in stem:
        head = stem.split("__", 1)[0]
        if re.search(r"\d", head) and CASE_NO.match(head):
            return head
    return None


# --- the run -----------------------------------------------------------------------------------------------------------------

def ensure(conn) -> None:
    conn.execute(DDL)
    conn.commit()


def sha(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load_bytes(conn, fid: int, source: str, name: str, data: bytes, rel: Path) -> tuple[str, int, int]:
    """(kind, rows seen, rows loaded) for one data file's bytes."""
    ld = Loader(conn, fid, source)
    low = name.lower()
    if low.endswith((".json", ".jsonl", ".ndjson")):
        text = data.decode("utf-8-sig", "replace")
        try:
            ld.json_data(json.loads(text))
        except ValueError:
            for i, line in enumerate((l for l in text.splitlines() if l.strip()), 1):          # JSON lines
                try:
                    obj = json.loads(line)
                except ValueError:
                    ld.seen += 1
                    ld.raw(i, {"line": line[:2000]}, "not JSON")
                    continue
                ld.json_data([obj]) if isinstance(obj, dict) else ld.raw(i, obj, "not an object")
        return "json", ld.seen, ld.loaded
    if low.endswith((".csv", ".tsv")):
        text = data.decode("utf-8-sig", "replace")
        dialect = csv.excel_tab if low.endswith(".tsv") else csv.excel
        try:
            dialect = csv.Sniffer().sniff(text[:4000], delimiters=",\t;|") if not low.endswith(".tsv") else dialect
        except csv.Error:
            pass
        rows = [{(h or "").strip(): (v or "").strip() for h, v in r.items() if h is not None} for r in csv.DictReader(io.StringIO(text), dialect=dialect)]
        kind = ld.csv_rows(rows)
        return f"csv-{kind}", ld.seen, ld.loaded
    return "document", 0, 0


def register_document(conn, fid: int, source: str, name: str, rel: Path) -> None:
    hint = case_hint(rel)
    cid = None
    if hint:
        r = conn.execute("SELECT id FROM dockets.cases WHERE source = %s AND case_number = %s ORDER BY id LIMIT 1", (source, hint)).fetchone()
        cid = r[0] if r else None
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    conn.execute("""INSERT INTO dockets.documents (file_id, case_id, source, case_hint, name, doc_type) VALUES (%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (file_id) DO UPDATE SET case_id = coalesce(excluded.case_id, dockets.documents.case_id)""",
                 (fid, cid, source, hint, name, ext))


def process(conn, path: Path, rel: Path, today: str) -> str:
    """Load one file from incoming/. Returns its status: loaded, document, duplicate or failed."""
    source = rel.parts[0] if len(rel.parts) > 1 else "unlabeled"
    digest = sha(path)
    size = path.stat().st_size
    known = conn.execute("SELECT id, status FROM dockets.files WHERE sha256 = %s", (digest,)).fetchone()
    arch = ROOT / "archive" / today / rel
    if known and known[1] in ("loaded", "document", "duplicate"):
        arch2 = ROOT / "archive" / today / "duplicates" / rel
        arch2.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(path), str(arch2))
        return "duplicate"
    fid = known[0] if known else conn.execute(
        "INSERT INTO dockets.files (sha256, source, name, orig_path, size, status) VALUES (%s,%s,%s,%s,%s,'new') RETURNING id",
        (digest, source, path.name, str(rel), size)).fetchone()[0]
    try:
        kind, seen, loaded = "document", 0, 0
        with conn.transaction():
            if path.suffix.lower() == ".zip":
                kind = "zip"
                with zipfile.ZipFile(path) as z:
                    for info in z.infolist():
                        if info.is_dir() or info.file_size > 500_000_000 or ".." in info.filename:
                            continue
                        data = z.read(info)
                        k2, s2, l2 = load_bytes(conn, fid, source, info.filename, data, Path(source) / info.filename)
                        seen, loaded = seen + s2, loaded + l2
                        if k2 == "document":                      # a document inside a zip: stored beside the archive copy
                            dest = ROOT / "archive" / today / "unzipped" / rel.parent / (path.stem) / info.filename
                            dest.parent.mkdir(parents=True, exist_ok=True)
                            dest.write_bytes(data)
            else:
                kind, seen, loaded = load_bytes(conn, fid, source, path.name, path.read_bytes() if path.stat().st_size < 400_000_000 else b"", rel)
                if kind == "document":
                    register_document(conn, fid, source, path.name, rel)
            status = "document" if kind == "document" else "loaded"
            conn.execute("UPDATE dockets.files SET kind=%s, status=%s, rows_seen=%s, rows_loaded=%s, loaded=now(), stored_path=%s, error=NULL WHERE id=%s",
                         (kind, status, seen, loaded, str(arch), fid))
        arch.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(path), str(arch))
        return status
    except Exception as e:  # noqa: BLE001 - one bad file never stops the others
        conn.rollback()
        conn.execute("UPDATE dockets.files SET status='failed', error=%s WHERE id=%s", (f"{type(e).__name__}: {str(e)[:400]}", fid))
        conn.commit()
        bad = ROOT / "failed" / rel
        bad.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(path), str(bad))
        return "failed"


def run(settle: int | None = None) -> dict:
    settle = SETTLE if settle is None else settle
    inc = ROOT / "incoming"
    inc.mkdir(parents=True, exist_ok=True)
    conn = db.connect()
    ensure(conn)
    today = date.today().isoformat()
    now = time.time()
    # data files first (cases before the documents that point at them), then everything else
    files = [p for p in inc.rglob("*") if p.is_file() and not p.name.startswith(".") and now - p.stat().st_mtime >= settle]
    files.sort(key=lambda p: (p.suffix.lower() not in (".json", ".jsonl", ".ndjson", ".csv", ".tsv", ".zip"), str(p)))
    out = {"loaded": 0, "document": 0, "duplicate": 0, "failed": 0, "waiting": 0}
    for p in files:
        res = process(conn, p, p.relative_to(inc), today)
        conn.commit()
        out[res] += 1
    out["waiting"] = sum(1 for p in inc.rglob("*") if p.is_file() and now - p.stat().st_mtime < settle)
    for d in sorted((x for x in inc.rglob("*") if x.is_dir()), key=lambda x: -len(x.parts)):      # empty folders left behind
        try:
            d.rmdir()
        except OSError:
            pass
    # documents that arrived before their case was loaded: link them now
    conn.execute("""UPDATE dockets.documents d SET case_id = c.id FROM dockets.cases c
                    WHERE d.case_id IS NULL AND d.case_hint IS NOT NULL AND c.source = d.source AND c.case_number = d.case_hint""")
    conn.commit()
    print(json.dumps(out))
    return out


def status() -> None:
    conn = db.connect()
    try:
        print("files:", conn.execute("SELECT status, count(*) FROM dockets.files GROUP BY 1 ORDER BY 1").fetchall())
        print("by source (cases, parties, events, charges, documents):")
        for r in conn.execute("""SELECT c.source, count(DISTINCT c.id), (SELECT count(*) FROM dockets.parties p JOIN dockets.cases cc ON cc.id = p.case_id WHERE cc.source = c.source),
                                 (SELECT count(*) FROM dockets.events e JOIN dockets.cases cc ON cc.id = e.case_id WHERE cc.source = c.source),
                                 (SELECT count(*) FROM dockets.charges h JOIN dockets.cases cc ON cc.id = h.case_id WHERE cc.source = c.source),
                                 (SELECT count(*) FROM dockets.documents d WHERE d.source = c.source)
                                 FROM dockets.cases c GROUP BY c.source ORDER BY 2 DESC""").fetchall():
            print("  ", r)
        print("raw rows kept whole:", conn.execute("SELECT count(*) FROM dockets.raw_rows").fetchone()[0])
        for r in conn.execute("SELECT name, error FROM dockets.files WHERE status = 'failed' ORDER BY id DESC LIMIT 5").fetchall():
            print("   FAILED", r)
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        print("not created yet:", str(e)[:80])
    inc = ROOT / "incoming"
    print("waiting in incoming/:", sum(1 for p in inc.rglob("*") if p.is_file()) if inc.exists() else 0)


def retry() -> None:
    conn = db.connect()
    n = 0
    for p in (ROOT / "failed").rglob("*"):
        if p.is_file():
            rel = p.relative_to(ROOT / "failed")
            dest = ROOT / "incoming" / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(p), str(dest))
            os.utime(dest, (time.time() - 3600, time.time() - 3600))
            n += 1
    conn.execute("UPDATE dockets.files SET status = 'new' WHERE status = 'failed'")
    conn.commit()
    print("moved back:", n)


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "init":
        c = db.connect()
        ensure(c)
        print("dockets schema ready")
    elif cmd == "run":
        run()
    elif cmd == "retry":
        retry()
    else:
        status()
