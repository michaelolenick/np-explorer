"""Federal awards from USAspending: grants and other assistance, and contracts, by fiscal year.

Source: the Award Data Archive (https://files.usaspending.gov/award_data_archive/), one zip per fiscal year and
kind (FYyyyy_All_Assistance_Full_*.zip, FYyyyy_All_Contracts_Full_*.zip), transaction-level CSVs. A file is read
once: the columns we use go into usa_stage, then one row per award and fiscal year is written to usa_awards
(obligations summed over that year's transactions) and the officer pay the recipient reported to usa_officers.
Re-loading a year replaces that year and kind. Assistance records for individuals and county-level aggregates
(record_type_code 1 and 3) are left out: only awards to organizations are kept.

Since 2026-12 the archive's bucket listing is refused; the monthly files are listed by the API (bulk_download/list_monthly_files). The one
command is `python -m loader.usaspending update` (exit 9 = nothing new, 3 = already running). It never reloads a year:
  * the two open fiscal years (current and last), when a newer full-year file is listed: the file is added up per award and only the rows that
    differ are written (Defense actions are published 90 days late, so only the full-year file shows what is new in them);
  * other years, from the monthly change file (FY(All)_..._Delta_<date>.zip), award year by award year (classify): an award or year we do not
    hold is added from the file's rows; a held one that may have changed is recomputed from the award's whole transaction history
    (api/v2/transactions, one request an award, queued in usa_history_queue). The change file is never added onto held figures: it lists
    re-processed and re-submitted actions that look new but are already counted (checked against the API, 2026-12-27).
Summaries are updated for the recipients that changed only. usa_runs records each file applied (fiscal_year 0 = a change file).

Every award links to its source: usaspending_permalink, the award's page on usaspending.gov.
"""

from __future__ import annotations

import csv
import io
import json
import re
import sys
import time
import zipfile
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from loader import db, fetch, rawarchive
from loader.source import SourceDown

ARCHIVE = "https://files.usaspending.gov/award_data_archive/"
LISTING = "https://api.usaspending.gov/api/v2/bulk_download/list_monthly_files/"
TRANSACTIONS = "https://api.usaspending.gov/api/v2/transactions/"
RAW = Path("/bulk/usaspending")
FIRST_FY = 2007
SOURCE = "usaspending"
KINDS = {"Assistance": "assistance", "Contracts": "contract"}
csv.field_size_limit(10_000_000)

STAGE_COLS = ["award_key", "kind", "fiscal_year", "obligation", "action_date", "agency", "sub_agency",
              "recipient_uei", "recipient_duns", "recipient_name", "parent_name", "street", "city", "state", "zip5",
              "program_code", "program_title", "award_type", "description", "business_types", "nonprofit",
              "permalink", "officers"]


def _listed(fy: int) -> list[str]:
    """Names of the monthly files listed for a fiscal year, both kinds (full-year files and the change files)."""
    names = []
    for word in ("assistance", "contracts"):
        r = fetch.post(LISTING, json={"agency": "all", "fiscal_year": fy, "type": word}, timeout=60, crawl=False)
        r.raise_for_status()
        names += [m["file_name"] for m in r.json()["monthly_files"]]
    return names


def _files(fy: int) -> dict[str, str]:
    """{kind: latest full-year file name} for one fiscal year."""
    if fetch.FROM_ARCHIVE:             # no listing request: the files we hold
        keys = [r["dest_name"] for r in rawarchive.index().find(source=SOURCE) if r.get("dest_name")]
    else:
        keys = _listed(fy)
    out = {}
    for key in sorted(set(keys)):
        m = re.match(rf"FY{fy}_All_(Assistance|Contracts)_Full_\d+\.zip$", key)
        if m:
            out[KINDS[m.group(1)]] = key          # sorted: the latest date wins
    return out


def _download(name: str) -> Path | None:
    """The archive zip through loader.fetch (kept in RAW and the raw archive); None when deferred to a later, off-peak run."""
    RAW.mkdir(parents=True, exist_ok=True)
    dest = RAW / name
    if dest.exists() and not fetch.FROM_ARCHIVE:
        return dest
    r = fetch.download(ARCHIVE + name, dest, source=SOURCE, heavy=True, status=print)
    if r.deferred or not dest.exists():
        print(f"usaspending: {name} deferred to a later run (quiet hours are far away); nothing new this run")
        return None
    return dest


def _f(v: str) -> str | None:
    v = (v or "").strip()
    return v or None


def _records(path: Path):
    """(get, row) for every line of every CSV in the zip."""
    with zipfile.ZipFile(path) as z:
        for info in z.infolist():
            if not info.filename.endswith(".csv"):
                continue
            with z.open(info) as raw:
                r = csv.reader(io.TextIOWrapper(raw, encoding="utf-8", errors="replace", newline=""))
                h = {k: i for i, k in enumerate(next(r))}
                g = lambda row, k: row[h[k]] if k in h and h[k] < len(row) else ""   # noqa: E731
                for row in r:
                    yield g, row


def _stage_row(g, row, kind: str) -> tuple | None:
    """One transaction as a staging row; None for what we leave out."""
    if kind == "assistance" and g(row, "record_type_code") in ("1", "3"):
        return None
    key = g(row, "assistance_award_unique_key" if kind == "assistance" else "contract_award_unique_key")
    fy = g(row, "action_date_fiscal_year")
    if not key or not fy.isdigit():
        return None
    try:
        ob = float(g(row, "federal_action_obligation") or 0)
    except ValueError:
        ob = 0.0
    z5 = re.sub(r"\D", "", g(row, "recipient_zip_code") or g(row, "recipient_zip_4_code"))[:5]
    officers = "|".join(f"{g(row, f'highly_compensated_officer_{i}_name')}~"
                        f"{g(row, f'highly_compensated_officer_{i}_amount')}"
                        for i in range(1, 6) if g(row, f"highly_compensated_officer_{i}_name"))
    if kind == "assistance":
        prog, title, atype = g(row, "cfda_number"), g(row, "cfda_title"), g(row, "assistance_type_code")
        btypes = g(row, "business_types_description")
        nonprofit = "NONPROFIT" in btypes.upper() or "HIGHER EDUCATION" in btypes.upper() and "PRIVATE" in btypes.upper()
    else:
        prog, title, atype = g(row, "naics_code"), g(row, "naics_description"), g(row, "award_type")
        btypes = g(row, "organizational_type")
        nonprofit = g(row, "nonprofit_organization") == "t" or g(row, "other_not_for_profit_organization") == "t"
    return (key, kind, int(fy), ob, _f(g(row, "action_date")), _f(g(row, "awarding_agency_name")),
           _f(g(row, "awarding_sub_agency_name")), _f(g(row, "recipient_uei")),
           _f(g(row, "recipient_duns")), _f(g(row, "recipient_name")),
           _f(g(row, "recipient_parent_name")), _f(g(row, "recipient_address_line_1")),
           _f(g(row, "recipient_city_name")), _f(g(row, "recipient_state_code")), z5 or None,
           _f(prog), _f(title), _f(atype),
           _f((g(row, "prime_award_base_transaction_description") or g(row, "transaction_description"))[:1000]),
           _f(btypes), nonprofit, _f(g(row, "usaspending_permalink")), officers or None)


def _rows(path: Path, kind: str):
    """Staging rows from every CSV in the zip."""
    for g, row in _records(path):
        r = _stage_row(g, row, kind)
        if r:
            yield r


AGGREGATE = """
INSERT INTO usa_awards (award_key, kind, fiscal_year, obligation, n_actions, first_date, last_date, agency,
                        sub_agency, recipient_uei, recipient_duns, recipient_name, parent_name, street, city, state,
                        zip5, program_code, program_title, award_type, description, business_types, nonprofit,
                        permalink)
SELECT award_key, kind, fiscal_year, sum(obligation), count(*), min(action_date), max(action_date),
       (array_agg(agency ORDER BY action_date DESC NULLS LAST))[1],
       (array_agg(sub_agency ORDER BY action_date DESC NULLS LAST))[1],
       (array_agg(recipient_uei ORDER BY action_date DESC NULLS LAST) FILTER (WHERE recipient_uei IS NOT NULL))[1],
       (array_agg(recipient_duns ORDER BY action_date DESC NULLS LAST) FILTER (WHERE recipient_duns IS NOT NULL))[1],
       (array_agg(recipient_name ORDER BY action_date DESC NULLS LAST))[1],
       (array_agg(parent_name ORDER BY action_date DESC NULLS LAST) FILTER (WHERE parent_name IS NOT NULL))[1],
       (array_agg(street ORDER BY action_date DESC NULLS LAST))[1],
       (array_agg(city ORDER BY action_date DESC NULLS LAST))[1],
       (array_agg(state ORDER BY action_date DESC NULLS LAST))[1],
       (array_agg(zip5 ORDER BY action_date DESC NULLS LAST))[1],
       (array_agg(program_code ORDER BY action_date DESC NULLS LAST))[1],
       (array_agg(program_title ORDER BY action_date DESC NULLS LAST))[1],
       (array_agg(award_type ORDER BY action_date DESC NULLS LAST))[1],
       (array_agg(description ORDER BY action_date ASC NULLS LAST) FILTER (WHERE description IS NOT NULL))[1],
       (array_agg(business_types ORDER BY action_date DESC NULLS LAST))[1],
       bool_or(nonprofit), (array_agg(permalink ORDER BY action_date DESC NULLS LAST))[1]
FROM usa_stage WHERE abs(hashtext(award_key)) % {parts} = {part} GROUP BY award_key, kind, fiscal_year
ON CONFLICT (award_key, fiscal_year) DO UPDATE SET obligation = usa_awards.obligation + excluded.obligation,
    n_actions = usa_awards.n_actions + excluded.n_actions"""

OFFICERS = """
INSERT INTO usa_officers (award_key, fiscal_year, n, name, amount)
SELECT award_key, fiscal_year, o.n, split_part(o.v, '~', 1),
       -- some filings carry impossible amounts (over $10 billion): those are typos, kept as not reported
       CASE WHEN nullif(regexp_replace(split_part(o.v, '~', 2), '[^0-9.]', '', 'g'), '')::numeric < 1e10
            THEN nullif(regexp_replace(split_part(o.v, '~', 2), '[^0-9.]', '', 'g'), '')::numeric END
FROM (SELECT DISTINCT ON (award_key, fiscal_year) award_key, fiscal_year, officers FROM usa_stage
      WHERE officers IS NOT NULL AND abs(hashtext(award_key)) % {parts} = {part}
      ORDER BY award_key, fiscal_year, action_date DESC NULLS LAST) s,
     unnest(string_to_array(s.officers, '|')) WITH ORDINALITY o(v, n)
ON CONFLICT DO NOTHING"""


PARTS = 20                    # the aggregate is written in this many batches, each committed (bounded WAL)
PAUSE_FILE = Path("/tmp/load_pause")   # a monitor creates this while the database's disk or CPU is over 70%


def _gate(status=print) -> None:
    """Wait while the load monitor says the shared database is busy, then a short breather."""
    waited = 0
    while PAUSE_FILE.exists():
        if waited % 300 == 0:
            status("usaspending: database busy, waiting")
        time.sleep(30)
        waited += 30
    time.sleep(2)


def load_file(fy: int, kind: str, name: str, status=print) -> int:
    t0 = time.time()
    p = _download(name)
    if p is None:
        return 0
    status(f"usaspending FY{fy} {kind}: downloaded {p.stat().st_size / 1e9:.2f} GB in {time.time() - t0:.0f}s")
    with db.connect() as conn:
        conn.execute("TRUNCATE usa_stage")
        conn.commit()
        n = 0
        with conn.cursor().copy(f"COPY usa_stage ({', '.join(STAGE_COLS)}) FROM STDIN") as cp:
            for row in _rows(p, kind):
                cp.write_row(row)
                n += 1
                if n % 2_000_000 == 0:
                    status(f"usaspending FY{fy} {kind}: {n:,} transactions ({time.time() - t0:.0f}s)")
        conn.commit()
        # Transactions dated in other fiscal years stay in this file's load; the year comes from each row.
        years = [r[0] for r in conn.execute("SELECT DISTINCT fiscal_year FROM usa_stage").fetchall()]
        conn.execute("SET work_mem = '256MB'")
        # Replace the year in batches, each committed, waiting whenever the database is busy (prod shares it).
        for part in range(PARTS):
            _gate(status)
            conn.execute(f"""DELETE FROM usa_officers o USING usa_awards a WHERE a.award_key = o.award_key
                             AND a.fiscal_year = o.fiscal_year AND a.kind = %s AND a.fiscal_year = %s
                             AND abs(hashtext(a.award_key)) %% {PARTS} = {part}""", (kind, fy))
            conn.execute(f"""DELETE FROM usa_awards WHERE kind = %s AND fiscal_year = %s
                             AND abs(hashtext(award_key)) %% {PARTS} = {part}""", (kind, fy))
            conn.commit()
        for part in range(PARTS):
            _gate(status)
            conn.execute(AGGREGATE.format(parts=PARTS, part=part))
            conn.execute(OFFICERS.format(parts=PARTS, part=part))
            conn.commit()
        conn.execute("INSERT INTO usa_runs (fiscal_year, kind, file, transactions, finished) VALUES (%s, %s, %s, %s, now())",
                     (fy, kind, name, n))
        conn.execute("TRUNCATE usa_stage")
        conn.commit()
    p.unlink()
    status(f"usaspending FY{fy} {kind}: {n:,} transactions, years {sorted(years)[:3]}..., in {time.time() - t0:.0f}s")
    return n


def load(years: list[int] | None = None, kinds: tuple[str, ...] = ("assistance", "contract"), status=print) -> None:
    today = date.today()
    current = today.year + (1 if today.month >= 10 else 0)
    for fy in years or range(current, FIRST_FY - 1, -1):
        files = _files(fy)
        for kind in kinds:
            if kind in files:
                load_file(fy, kind, files[kind], status)


# --- incremental update ----------------------------------------------------------------------------

DDL = """
CREATE TABLE IF NOT EXISTS usa_history_queue (award_key text PRIMARY KEY, kind text NOT NULL, delta text NOT NULL, latest jsonb,
    queued timestamptz NOT NULL DEFAULT now(), done timestamptz, error text);
ALTER TABLE usa_runs ADD COLUMN IF NOT EXISTS data_through date;
CREATE INDEX IF NOT EXISTS usa_history_queue_todo ON usa_history_queue (queued) WHERE done IS NULL;
CREATE TABLE IF NOT EXISTS usa_dirty (recipient_name text, zip5 text, recipient_uei text, award_key text);
CREATE UNLOGGED TABLE IF NOT EXISTS usa_new (LIKE usa_awards INCLUDING DEFAULTS);
ALTER TABLE usa_new ADD COLUMN IF NOT EXISTS part smallint;
ALTER TABLE usa_new ADD COLUMN IF NOT EXISTS officers text;
CREATE INDEX IF NOT EXISTS usa_new_key ON usa_new (award_key, fiscal_year);
CREATE INDEX IF NOT EXISTS usa_new_part ON usa_new (part);
"""
ATTRS = ["agency", "sub_agency", "recipient_uei", "recipient_duns", "recipient_name", "parent_name", "street", "city", "state", "zip5",
         "program_code", "program_title", "award_type", "description", "business_types", "nonprofit", "permalink"]
VALUES = ["obligation", "n_actions", "first_date", "last_date"]
COLS = ["award_key", "kind", "fiscal_year"] + VALUES + ATTRS
# A row is rewritten only when money, dates or the recipient changed: the other attributes are picked from tied actions and would flap.
CHANGED = ["obligation", "n_actions", "first_date", "last_date", "agency", "recipient_uei", "recipient_name", "zip5"]
BATCH = 40_000


def file_date(name: str) -> date:
    d = re.search(r"_(\d{8})\.zip$", name)[1]
    return date(int(d[:4]), int(d[4:6]), int(d[6:]))


def current_fy(today: date | None = None) -> int:
    t = today or date.today()
    return t.year + (1 if t.month >= 10 else 0)


def fy_of(action_date: str) -> int:
    return int(action_date[:4]) + (int(action_date[5:7]) >= 10)


def changed_since(g, kind: str, last: date) -> bool:
    """Did the source change this line since the last applied file? The change file also lists lines that were only re-processed.
    Defense actions reach USAspending 90 days after they are reported, so their window is that much longer."""
    if g("correction_delete_ind") == "D":
        return True
    lag = 100 if kind == "contract" and g("awarding_agency_name") == "Department of Defense" else 2
    return g("last_modified_date")[:10] >= (last - timedelta(days=lag)).isoformat()


def deleted_key(g, kind: str) -> str | None:
    """A deletion line carries only its identifiers: the award key is built from them."""
    if kind == "assistance":
        fain, sub_code = g("award_id_fain"), g("awarding_sub_agency_code")
        if fain:
            return f"ASST_NON_{fain}_{sub_code}"
        uri = g("award_id_uri")
        return f"ASST_AGG_{uri}_{sub_code}" if uri else None
    parts = (g("contract_transaction_unique_key") or "").split("_")     # agency_parentagency_piid_mod_parentpiid_number
    if len(parts) != 6:
        return None
    agency, parent_agency, piid, _, parent, _ = parts
    return f"CONT_AWD_{piid}_{agency}_{parent}_{parent_agency}"


def by_year(results: list[dict]) -> dict[int, tuple]:
    """{fiscal year: (obligation, actions, first date, last date)} from the API's transaction list."""
    out: dict[int, list] = {}
    for t in results:
        d = t["action_date"][:10]
        e = out.setdefault(fy_of(d), [Decimal(0), 0, d, d])
        e[0] += Decimal(str(t.get("federal_action_obligation") or 0))
        e[1] += 1
        e[2], e[3] = min(e[2], d), max(e[3], d)
    return {y: (v[0], v[1], date.fromisoformat(v[2]), date.fromisoformat(v[3])) for y, v in out.items()}


def history(award_key: str) -> list[dict]:
    """Every transaction of one award, from the API."""
    out, page = [], 1
    while True:
        r = fetch.post(TRANSACTIONS, json={"award_id": award_key, "limit": 500, "page": page, "sort": "action_date", "order": "asc"},
                       timeout=90, crawl=False)
        r.raise_for_status()
        j = r.json()
        out += j["results"]
        if not j["page_metadata"].get("hasNext"):
            return out
        page += 1


def prepare() -> None:
    with db.connect() as conn:
        conn.execute("SET lock_timeout = '10s'")
        conn.execute(DDL)
        conn.commit()
    with db.connect(autocommit=True) as conn:   # the per-recipient summary update needs it
        conn.execute("SET statement_timeout = '1h'")
        conn.execute("CREATE INDEX CONCURRENTLY IF NOT EXISTS usa_recipient_totals_name ON usa_recipient_totals (recipient_name, zip5)")


def _build_new(conn, source: str) -> int:
    """usa_new = one row per award and year from the staging table `source`."""
    conn.execute("TRUNCATE usa_new")
    sql = AGGREGATE.split("ON CONFLICT")[0].replace("INSERT INTO usa_awards", "INSERT INTO usa_new").replace("FROM usa_stage", f"FROM {source}")
    conn.execute(sql.format(parts=1, part=0))
    conn.execute(f"""UPDATE usa_new n SET officers = s.officers FROM
                     (SELECT DISTINCT ON (award_key, fiscal_year) award_key, fiscal_year, officers FROM {source}
                      WHERE officers IS NOT NULL ORDER BY award_key, fiscal_year, action_date DESC NULLS LAST) s
                     WHERE s.award_key = n.award_key AND s.fiscal_year = n.fiscal_year""")
    n = conn.execute("SELECT count(*) FROM usa_new").fetchone()[0]
    conn.execute("UPDATE usa_new SET part = abs(hashtext(award_key)) %% %s", (n // BATCH + 1,))
    conn.commit()
    conn.execute("ANALYZE usa_new")
    conn.commit()
    return n


def _officers(conn, keys_sql: str, params=()) -> None:
    """Replace officer pay for the (award, year) pairs picked by keys_sql from usa_new, where the file reports any."""
    conn.execute(f"""DELETE FROM usa_officers o USING ({keys_sql}) k
                     WHERE o.award_key = k.award_key AND o.fiscal_year = k.fiscal_year AND k.officers IS NOT NULL""", params)
    conn.execute(f"""INSERT INTO usa_officers (award_key, fiscal_year, n, name, amount)
                     SELECT award_key, fiscal_year, o.n, split_part(o.v, '~', 1),
                            CASE WHEN nullif(regexp_replace(split_part(o.v, '~', 2), '[^0-9.]', '', 'g'), '')::numeric < 1e10
                                 THEN nullif(regexp_replace(split_part(o.v, '~', 2), '[^0-9.]', '', 'g'), '')::numeric END
                     FROM ({keys_sql}) k, unnest(string_to_array(k.officers, '|')) WITH ORDINALITY o(v, n)
                     ON CONFLICT DO NOTHING""", params)


def _write_new(conn, status=print) -> tuple[int, int]:
    """Write usa_new into usa_awards: insert the missing rows, update the ones that differ, one committed batch at a time.
    Safe to run twice (values are whole, never added). Returns (inserted, updated)."""
    cols = ", ".join(COLS)
    differ = f"({', '.join('a.' + c for c in CHANGED)}) IS DISTINCT FROM ({', '.join('n.' + c for c in CHANGED)})"
    ins = upd = 0
    for (part,) in conn.execute("SELECT DISTINCT part FROM usa_new ORDER BY 1").fetchall():
        _gate(status)
        conn.execute("""CREATE TEMP TABLE todo ON COMMIT DROP AS
                        SELECT n.*, a.award_key IS NULL AS is_new, a.recipient_name AS old_name, a.zip5 AS old_zip, a.recipient_uei AS old_uei
                        FROM usa_new n LEFT JOIN usa_awards a ON a.award_key = n.award_key AND a.fiscal_year = n.fiscal_year
                        WHERE n.part = %s AND (a.award_key IS NULL OR """ + differ + ")", (part,))
        conn.execute("""INSERT INTO usa_dirty SELECT recipient_name, zip5, recipient_uei, award_key FROM todo
                        UNION SELECT old_name, old_zip, old_uei, award_key FROM todo WHERE NOT is_new""")
        upd += conn.execute(f"""UPDATE usa_awards a SET ({', '.join(COLS[3:])}) = ({', '.join('t.' + c for c in COLS[3:])})
                                FROM todo t WHERE NOT t.is_new AND a.award_key = t.award_key AND a.fiscal_year = t.fiscal_year""").rowcount
        ins += conn.execute(f"INSERT INTO usa_awards ({cols}) SELECT {cols} FROM todo WHERE is_new").rowcount
        _officers(conn, "SELECT award_key, fiscal_year, officers FROM todo")
        conn.commit()
    return ins, upd


def _record(conn, fy: int, kind: str, name: str, n: int, through: str | None = None) -> None:
    # data_through: the newest report date inside a change file, which lags the date in its name by days
    conn.execute("INSERT INTO usa_runs (fiscal_year, kind, file, transactions, finished, data_through) VALUES (%s, %s, %s, %s, now(), %s)",
                 (fy, kind, name, n, through))
    # summaries are updated for the changed recipients here (summaries), so the off-hours job must not rebuild them all
    conn.execute("INSERT INTO offhours_done (key, at) VALUES ('usa-summaries', now()) ON CONFLICT (key) DO UPDATE SET at = now()")


def compare_year(fy: int, kind: str, name: str, status=print, check=None) -> dict | None:
    """One open year against its newer full-year file, writing only the differences. None when the download is deferred.
    check(conn) may look at usa_new before anything is written and raise to stop."""
    t0 = time.time()
    p = _download(name)
    if p is None:
        return None
    with db.connect() as conn:
        conn.execute("SET statement_timeout = '1h'")
        conn.execute("SET work_mem = '256MB'")
        conn.execute("TRUNCATE usa_stage")
        conn.commit()
        n = 0
        with conn.cursor().copy(f"COPY usa_stage ({', '.join(STAGE_COLS)}) FROM STDIN") as cp:
            for row in _rows(p, kind):
                if row[2] == fy:
                    cp.write_row(row)
                    n += 1
        conn.commit()
        rows = _build_new(conn, "usa_stage")
        held = conn.execute("SELECT count(*) FROM usa_awards WHERE kind = %s AND fiscal_year = %s", (kind, fy)).fetchone()[0]
        if not rows or rows < 0.8 * held:
            raise SourceDown(f"{name}: {rows:,} award rows, {held:,} held: the file looks cut off, nothing written")
        conn.commit()
        status(f"usaspending FY{fy} {kind}: {n:,} transactions, {rows:,} award rows (held {held:,}) after {time.time() - t0:.0f}s")
        if check:
            check(conn)
            conn.commit()
        ins, upd = _write_new(conn, status)
        # rows the source no longer has (deleted actions, or moved to another year)
        conn.execute("""CREATE TEMP TABLE gone AS SELECT a.award_key, a.fiscal_year, a.recipient_name, a.zip5, a.recipient_uei
                        FROM usa_awards a WHERE a.kind = %s AND a.fiscal_year = %s
                          AND NOT EXISTS (SELECT 1 FROM usa_new n WHERE n.award_key = a.award_key AND n.fiscal_year = a.fiscal_year)""", (kind, fy))
        conn.commit()
        removed = conn.execute("SELECT count(*) FROM gone").fetchone()[0]
        if removed > 0.05 * max(held, 1000):
            raise SourceDown(f"{name}: {removed:,} of {held:,} rows would be removed; not removing, check the file")
        conn.execute("INSERT INTO usa_dirty SELECT recipient_name, zip5, recipient_uei, award_key FROM gone")
        for t in ("usa_officers", "usa_awards"):
            conn.execute(f"DELETE FROM {t} x USING gone g WHERE x.award_key = g.award_key AND x.fiscal_year = g.fiscal_year")
        conn.execute("DROP TABLE gone")
        _record(conn, fy, kind, name, n)
        conn.execute("TRUNCATE usa_stage")
        conn.execute("TRUNCATE usa_new")
        conn.commit()
    p.unlink()
    out = {"inserted": ins, "updated": upd, "removed": removed}
    status(f"usaspending FY{fy} {kind}: {out} in {time.time() - t0:.0f}s")
    return out


def classify(kind: str, last: date, held: tuple | None, gone: bool, lines: list[tuple]) -> str:
    """What one (award, year) of a change file means, for an award we hold. held = (actions, obligation) of our row for that year, or
    None. lines = (modified, reported, defense, obligation) for every line the file has for it. 'same': nothing to do; 'direct': a year we
    do not hold whose lines are all new, so the file has the whole year; 'history': ask for the award's history."""
    since = lambda defense: (last - timedelta(days=100 if defense else 2)).isoformat()   # noqa: E731
    if not gone and not any(modified >= since(d) for modified, _, d, _ in lines):
        return "same"
    if gone:
        return "history"
    if held is None:
        return "direct" if all(modified >= since(d) and reported >= last.isoformat() for modified, reported, d, _ in lines) else "history"
    # the file lists every action we count, none of them new, and they add up to our figure: nothing changed
    total = sum((Decimal(str(ob)) for *_, ob in lines), Decimal(0))
    if all(reported < since(d) for _, reported, d, _ in lines) and len(lines) == held[0] and abs(total - held[1]) < Decimal("0.005"):
        return "same"
    return "history"


def read_delta(kind: str, name: str, last: date, full_years: set[int], status=print):
    """(held keys, awards to recompute, rows to stage whole, newest attributes of those to recompute, newest report date in the file)."""
    p = _download(name)
    if p is None:
        return None
    t0 = time.time()
    key_col = "assistance_award_unique_key" if kind == "assistance" else "contract_award_unique_key"
    touched: set[str] = set()
    removed: set[str] = set()
    through = ""
    for get, row in _records(p):
        g = lambda k: get(row, k)   # noqa: E731, B023
        through = max(through, g("initial_report_date")[:10])
        if not changed_since(g, kind, last):
            continue
        if g("correction_delete_ind") == "D":
            k = deleted_key(g, kind)
            if k:
                removed.add(k)
        else:
            fy = g("action_date_fiscal_year")
            k = g(key_col) if fy.isdigit() and int(fy) not in full_years else None
            if kind == "assistance" and g("record_type_code") in ("1", "3"):
                k = None
            if k:
                touched.add(k)
    keys = sorted(touched | removed)
    ours: dict[tuple[str, int], tuple] = {}
    with db.connect() as conn:
        for i in range(0, len(keys), 5000):
            for k, fy, n, ob in conn.execute("SELECT award_key, fiscal_year, n_actions, obligation FROM usa_awards WHERE award_key = ANY(%s)",
                                             (keys[i:i + 5000],)).fetchall():
                ours[(k, fy)] = (n, ob)
            conn.commit()
    held = {k for k, _ in ours}
    removed &= held                                # deletions of awards we never held need nothing
    lines: dict[tuple[str, int], list] = {}
    for get, row in _records(p):
        k = get(row, key_col)
        if k not in touched or get(row, "correction_delete_ind") == "D":
            continue
        r = _stage_row(get, row, kind)
        if not r or r[2] in full_years:
            continue
        lines.setdefault((k, r[2]), []).append((get(row, "last_modified_date")[:10], get(row, "initial_report_date")[:10],
                                                kind == "contract" and get(row, "awarding_agency_name") == "Department of Defense", r))
    ob = STAGE_COLS.index("obligation")
    recompute, whole = set(removed), []
    for (k, fy), ls in lines.items():
        if k not in held:
            whole += [x[3] for x in ls]            # an award we do not hold: all it has is in this file
            continue
        what = classify(kind, last, ours.get((k, fy)), k in removed, [(m, rep, d, r[ob]) for m, rep, d, r in ls])
        if what == "history":
            recompute.add(k)
        elif what == "direct":
            whole += [x[3] for x in ls]
    whole = [r for r in whole if r[0] not in recompute]
    latest: dict[str, dict] = {}
    for (k, fy), ls in lines.items():
        if k in recompute:
            d = dict(zip(STAGE_COLS, max((x[3] for x in ls), key=lambda r: r[4] or "")))
            latest.setdefault(k, {})[str(fy)] = {c: d[c] for c in ATTRS + ["action_date"]}
    status(f"usaspending {kind} change file {name}: {len(held):,} held awards touched; {len(recompute):,} to recompute, "
           f"{len({(r[0], r[2]) for r in whole}):,} award years added whole ({time.time() - t0:.0f}s)")
    return held, recompute, whole, latest, through[:10] or None


def apply_delta(kind: str, name: str, last: date, full_years: set[int], status=print) -> dict | None:
    """Apply one monthly change file (see classify)."""
    t0 = time.time()
    got = read_delta(kind, name, last, full_years, status)
    if got is None:
        return None
    held, recompute, whole, latest, through = got
    with db.connect() as conn:
        conn.execute("SET statement_timeout = '1h'")
        conn.execute("SET work_mem = '256MB'")
        conn.execute("CREATE TEMP TABLE delta_stage (LIKE usa_stage)")
        with conn.cursor().copy(f"COPY delta_stage ({', '.join(STAGE_COLS)}) FROM STDIN") as cp:
            for r in whole:
                cp.write_row(r)
        conn.commit()
        _build_new(conn, "delta_stage")
        ins, upd = _write_new(conn, status)
        todo = sorted(recompute)
        for i in range(0, len(todo), 5000):
            with conn.cursor() as cur:
                cur.executemany("""INSERT INTO usa_history_queue (award_key, kind, delta, latest) VALUES (%s, %s, %s, %s)
                                   ON CONFLICT (award_key) DO UPDATE SET delta = excluded.delta, latest = excluded.latest,
                                       queued = now(), done = NULL, error = NULL""",
                                [(k, kind, name, json.dumps(latest.get(k, {}))) for k in todo[i:i + 5000]])
            conn.commit()
        _record(conn, 0, kind, name, len(whole), through)
        conn.execute("TRUNCATE usa_new")
        conn.commit()
    (RAW / name).unlink(missing_ok=True)
    out = {"inserted": ins, "updated": upd, "queued": len(recompute)}
    status(f"usaspending {kind} change file {name}: {out} in {time.time() - t0:.0f}s")
    return out


def _put_history(conn, key: str, kind: str, latest: dict, years: dict[int, tuple]) -> int:
    """Set an award's rows to its history. Returns rows written or removed."""
    have = {r[0]: r[1:] for r in conn.execute(f"""SELECT fiscal_year, {', '.join(VALUES + ATTRS)} FROM usa_awards
                                                  WHERE award_key = %s ORDER BY fiscal_year""", (key,)).fetchall()}
    n = 0
    dirty = lambda name, zip5, uei: conn.execute("INSERT INTO usa_dirty VALUES (%s, %s, %s, %s)", (name, zip5, uei, key))   # noqa: E731
    at = {c: len(VALUES) + i for i, c in enumerate(ATTRS)}
    for fy, v in years.items():
        old = have.get(fy)
        new = latest.get(str(fy))
        if old:
            # the file's attributes replace ours only when its action is the year's newest
            attrs = [new[c] if new[c] is not None else old[at[c]] for c in ATTRS] \
                if new and new["action_date"] and new["action_date"][:10] >= str(v[3]) else list(old[len(VALUES):])
            attrs[ATTRS.index("description")] = old[at["description"]] or attrs[ATTRS.index("description")]
            attrs[ATTRS.index("nonprofit")] = bool(old[at["nonprofit"]] or attrs[ATTRS.index("nonprofit")])
        else:
            base = new or (dict(zip(ATTRS, list(have.values())[-1][len(VALUES):])) if have else None)
            if not base:
                continue
            attrs = [base[c] for c in ATTRS]
        row = list(v) + attrs
        if old and all(row[(VALUES + ATTRS).index(c)] == old[(VALUES + ATTRS).index(c)] for c in CHANGED):
            continue
        for src in ([row, old] if old else [row]):
            dirty(src[at["recipient_name"]], src[at["zip5"]], src[at["recipient_uei"]])
        conn.execute(f"""INSERT INTO usa_awards (award_key, kind, fiscal_year, {', '.join(VALUES + ATTRS)})
                         VALUES ({', '.join(['%s'] * (3 + len(row)))})
                         ON CONFLICT (award_key, fiscal_year) DO UPDATE SET
                         {', '.join(f'{c} = excluded.{c}' for c in VALUES + ATTRS)}""", [key, kind, fy] + row)
        n += 1
    for fy, old in have.items():
        if fy not in years:
            dirty(old[at["recipient_name"]], old[at["zip5"]], old[at["recipient_uei"]])
            conn.execute("DELETE FROM usa_officers WHERE award_key = %s AND fiscal_year = %s", (key, fy))
            conn.execute("DELETE FROM usa_awards WHERE award_key = %s AND fiscal_year = %s", (key, fy))
            n += 1
    return n


def process_queue(limit: int | None = None, max_seconds: float = 3 * 3600, status=print) -> tuple[int, int]:
    """Recompute queued awards from the API, oldest first. No transaction is open while requests are out.
    Returns (awards done, rows written)."""
    t0, done, written, errors = time.time(), 0, 0, 0
    while time.time() - t0 < max_seconds and (limit is None or done < limit):
        with db.connect() as conn:
            batch = conn.execute("""SELECT award_key, kind, latest FROM usa_history_queue WHERE done IS NULL AND error IS NULL
                                    ORDER BY queued, award_key LIMIT %s""", (min(50, limit - done) if limit else 50,)).fetchall()
        if not batch:
            break
        got = []
        for key, kind, latest in batch:
            try:
                res = history(key)
                if not res:
                    raise ValueError("no transactions returned")
                got.append((key, kind, latest or {}, by_year(res), None))
            except Exception as e:                       # noqa: BLE001 - kept in the queue with its reason
                errors += 1
                got.append((key, kind, {}, None, str(e)[:200]))
        with db.connect() as conn:
            conn.execute("SET statement_timeout = '5min'")
            for key, kind, latest, years, err in got:
                if years is not None:
                    written += _put_history(conn, key, kind, latest, years)
                conn.execute("UPDATE usa_history_queue SET done = CASE WHEN %s::text IS NULL THEN now() END, error = %s WHERE award_key = %s",
                             (err, err, key))
            conn.commit()
        done += len(batch)
        if done % 1000 < 50:
            status(f"usaspending history: {done:,} awards, {written:,} rows changed, {errors} errors ({time.time() - t0:.0f}s)")
        if errors > 200 and errors > done / 2:
            raise RuntimeError(f"usaspending history: {errors} of {done} requests failed")
    return done, written


def summaries(status=print) -> int:
    """Recipient links, totals, officer links and SAM totals for the recipients in usa_dirty only. Returns pairs updated."""
    from app.fedspend import YEAR_TOTALS
    from app.names import normalize_name
    from loader import sam
    from loader.fec_links import ensure_function
    t0 = time.time()
    with db.connect() as conn:
        if not conn.execute("SELECT 1 FROM usa_dirty LIMIT 1").fetchone():
            return 0
        ensure_function(conn)
        conn.execute("SET statement_timeout = '1h'")
        conn.execute("SET work_mem = '256MB'")
        conn.execute("CREATE TEMP TABLE d AS SELECT DISTINCT recipient_name, zip5 FROM usa_dirty WHERE recipient_name IS NOT NULL")
        conn.execute("ALTER TABLE d ADD COLUMN id serial, ADD COLUMN ein text")
        conn.execute("CREATE TEMP TABLE keys AS SELECT DISTINCT award_key FROM usa_dirty")
        ueis = [r[0] for r in conn.execute("SELECT DISTINCT recipient_uei FROM usa_dirty WHERE recipient_uei IS NOT NULL").fetchall()]
        conn.execute("""CREATE TEMP TABLE org_keys AS
                        SELECT np_name_core(name) AS core, left(regexp_replace(zip, '\\D', '', 'g'), 5) AS z5, min(ein) AS ein
                        FROM organizations WHERE name IS NOT NULL AND zip IS NOT NULL GROUP BY 1, 2 HAVING count(*) = 1""")
        conn.execute("CREATE INDEX ON org_keys (core, z5)")
        conn.execute("UPDATE d SET ein = k.ein FROM org_keys k WHERE d.zip5 IS NOT NULL AND k.core = np_name_core(d.recipient_name) AND k.z5 = d.zip5")
        conn.execute("ANALYZE d")
        n = conn.execute("SELECT count(*) FROM d").fetchone()[0]
        conn.commit()
        # zip5 is matched with = or IS NULL, two passes, so both columns of the (recipient_name, zip5) indexes are used
        same = "a.recipient_name = d.recipient_name AND d.id BETWEEN %s AND %s AND "
        zips = (same + "d.zip5 IS NOT NULL AND a.zip5 = d.zip5", same + "d.zip5 IS NULL AND a.zip5 IS NULL")
        for lo in range(1, n + 1, 2000):
            _gate(status)
            p = (lo, lo + 1999)
            for match in zips:
                conn.execute(f"UPDATE usa_awards a SET recipient_ein = d.ein FROM d WHERE {match} AND a.recipient_ein IS DISTINCT FROM d.ein", p)
                conn.execute(f"DELETE FROM usa_recipient_totals a USING d WHERE {match}", p)
                conn.execute(f"""INSERT INTO usa_recipient_totals (fiscal_year, kind, recipient_name, zip5, recipient_ein, nonprofit, state, city,
                                                                  total, n_awards, top_agency, top_award_url)
                                SELECT fiscal_year, kind, a.recipient_name, a.zip5, min(recipient_ein), bool_or(nonprofit), min(state), min(city),
                                       sum(obligation), count(*), mode() WITHIN GROUP (ORDER BY agency),
                                       (array_agg(permalink ORDER BY obligation DESC NULLS LAST))[1]
                                FROM d JOIN usa_awards a ON {match} GROUP BY 1, 2, 3, 4""", p)
            conn.commit()
            if lo % 20000 == 1:
                status(f"usaspending: summaries {min(lo + 1999, n):,} of {n:,} recipients ({time.time() - t0:.0f}s)")
        # the small per-year table, replaced in one transaction
        conn.execute("CREATE TEMP TABLE yt AS " + YEAR_TOTALS)
        conn.execute("DELETE FROM usa_year_totals")
        conn.execute("INSERT INTO usa_year_totals SELECT * FROM yt")
        conn.commit()
        rows = conn.execute("""SELECT o.award_key, o.fiscal_year, o.n, o.name, np_name_core(a.recipient_name)
                               FROM keys k JOIN usa_officers o ON o.award_key = k.award_key
                               JOIN usa_awards a ON a.award_key = o.award_key AND a.fiscal_year = o.fiscal_year
                               WHERE o.name IS NOT NULL""").fetchall()
        conn.execute("CREATE TEMP TABLE onorm (award_key text, fiscal_year smallint, n smallint, name_norm text, core text)")
        with conn.cursor().copy("COPY onorm FROM STDIN") as cp:
            for k, fy, i, name, core in rows:
                cp.write_row((k, fy, i, normalize_name(name), core))
        conn.execute("DELETE FROM usa_person_links l USING keys k WHERE l.award_key = k.award_key")
        conn.execute("""INSERT INTO usa_person_links SELECT o.award_key, o.fiscal_year, o.n, k.cluster_id FROM onorm o
                        JOIN fec_person_keys k ON k.name_norm = o.name_norm AND k.core = o.core""")
        conn.commit()
        sam.fed_totals(conn, ueis)
        conn.execute("DELETE FROM usa_dirty")
        conn.commit()
    status(f"usaspending: summaries updated for {n:,} recipients, {len(ueis):,} UEIs in {time.time() - t0:.0f}s")
    return n


def plan(listed: list[str], runs: list[tuple], fy: int) -> list[tuple]:
    """What to apply, from the listed names and the (year, kind, file, data_through) rows of usa_runs. Full files of the two open years
    first, then each kind's change file. A file already applied, or older than the newest applied, is never planned. A change step carries
    the first report date that is new: the day after the last change file's data, or the date of the full files loaded before any."""
    out = []
    for word, kind in KINDS.items():
        newest = lambda y: max((file_date(r[2]) for r in runs if r[1] == kind and r[0] == y), default=None)   # noqa: E731
        for y in (fy - 1, fy):
            full = sorted(f for f in listed if re.match(rf"FY{y}_All_{word}_Full_\d+\.zip$", f))
            if full and (newest(y) is None or file_date(full[-1]) > newest(y)):
                out.append(("full", y, kind, full[-1]))
        delta = sorted(f for f in listed if re.match(rf"FY\(All\)_All_{word}_Delta_\d+\.zip$", f))
        if delta and (newest(0) is None or file_date(delta[-1]) > newest(0)):
            done = sorted((file_date(r[2]), r[3]) for r in runs if r[1] == kind and r[0] == 0)
            if done:
                last, before = (done[-1][1] or done[-1][0] - timedelta(days=14)) + timedelta(days=1), done[-1][0]
            else:
                last = before = max((file_date(r[2]) for r in runs if r[1] == kind and "_Full_" in r[2]
                                     and file_date(r[2]) < file_date(delta[-1]) - timedelta(days=20)), default=None)
            out.append(("delta", 0, kind, delta[-1], last, before))
    return out


def update(status=print, history_limit: int | None = None, history_seconds: float = 3 * 3600) -> int:
    """The nightly command. 0 = something loaded or recomputed, 9 = nothing new, 3 = already running."""
    lock = db.only_one("usaspending")
    if lock is None:
        status("usaspending: already running")
        return 3
    try:
        prepare()
        fy = current_fy()
        listed = sorted(set(_listed(fy - 1) + _listed(fy)))
        with db.connect() as conn:
            runs = conn.execute("SELECT fiscal_year, kind, file, data_through FROM usa_runs WHERE finished IS NOT NULL").fetchall()
        todo = plan(listed, runs, fy)
        did = False
        for step in todo:
            if step[0] == "full":
                did = compare_year(step[1], step[2], step[3], status) is not None or did
            else:
                _, _, kind, name, last, before = step
                if last is None or (file_date(name) - before).days > 50:
                    raise RuntimeError(f"usaspending: {name} follows a file from {before}: a month of changes is missing, not applied")
                # the years a full-year file has covered up to (about) this change file's date
                with db.connect() as conn:
                    covered = {r[0] for r in conn.execute("SELECT fiscal_year, file FROM usa_runs WHERE kind = %s AND fiscal_year > 0",
                                                          (kind,)).fetchall() if file_date(r[1]) >= file_date(name) - timedelta(days=10)}
                did = apply_delta(kind, name, last, covered, status) is not None or did
        done, _ = process_queue(history_limit, history_seconds, status)
        updated = summaries(status)
        with db.connect() as conn:
            conn.execute("""INSERT INTO offhours_done (key, at) VALUES ('usaspending-checked', now())
                            ON CONFLICT (key) DO UPDATE SET at = now()""")
            left = conn.execute("SELECT count(*) FILTER (WHERE error IS NULL), count(error) FROM usa_history_queue WHERE done IS NULL").fetchone()
            conn.commit()
        status(f"usaspending: {len(todo)} file(s) applied, {done:,} awards recomputed, {updated:,} recipients summarized; "
               f"{left[0]:,} awards still queued, {left[1]:,} failed")
        return 0 if did or done or updated else 9
    finally:
        lock.close()


def refresh(status=print) -> list[tuple[int, str]]:
    """Kept for scripts/offhours.py: the incremental update."""
    update(status)
    return []


def link_orgs(status=print) -> None:
    """Recipients that are filing organizations: normalized name (np_name_core) and zip5 equal, exactly one EIN.
    Sets usa_awards.recipient_ein."""
    from loader.fec_links import ensure_function
    with db.connect() as conn:
        ensure_function(conn)
        conn.execute("""CREATE TEMP TABLE org_keys AS
                        SELECT np_name_core(name) AS core, left(regexp_replace(zip, '\\D', '', 'g'), 5) AS z5,
                               min(ein) AS ein
                        FROM organizations WHERE name IS NOT NULL AND zip IS NOT NULL GROUP BY 1, 2
                        HAVING count(*) = 1""")
        conn.execute("CREATE INDEX ON org_keys (core, z5)")
        conn.execute("""CREATE TEMP TABLE rec AS
                        SELECT DISTINCT recipient_name, zip5, np_name_core(recipient_name) AS core FROM usa_awards
                        WHERE recipient_name IS NOT NULL AND zip5 IS NOT NULL""")
        conn.execute("""UPDATE usa_awards a SET recipient_ein = k.ein FROM rec r JOIN org_keys k
                        ON k.core = r.core AND k.z5 = r.zip5
                        WHERE a.recipient_name = r.recipient_name AND a.zip5 = r.zip5
                          AND a.recipient_ein IS DISTINCT FROM k.ein""")
        conn.commit()
        r = conn.execute("""SELECT count(DISTINCT (recipient_name, zip5)) FILTER (WHERE recipient_ein IS NOT NULL),
                                   count(DISTINCT (recipient_name, zip5)),
                                   count(DISTINCT (recipient_name, zip5)) FILTER (WHERE nonprofit),
                                   count(DISTINCT (recipient_name, zip5)) FILTER (WHERE nonprofit AND recipient_ein IS NOT NULL)
                            FROM usa_awards""").fetchone()
    status(f"usaspending: recipients linked {r[0]:,} of {r[1]:,}; nonprofit recipients linked {r[3]:,} of {r[2]:,}")


def main(argv=None) -> None:
    a = list(argv if argv is not None else sys.argv[1:]) or ["update"]
    say = lambda m: print(m, flush=True)   # noqa: E731
    if a[0] == "update":
        n = int(a[a.index("--history") + 1]) if "--history" in a else None
        hours = float(a[a.index("--hours") + 1]) if "--hours" in a else 3
        sys.exit(update(say, n, hours * 3600))
    sys.exit("usage: python -m loader.usaspending update [--history N] [--hours H]")


if __name__ == "__main__":
    main()
