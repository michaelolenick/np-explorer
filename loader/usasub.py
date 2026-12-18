"""USAspending SUBAWARDS: the money federal prime awardees pass on to other organizations (owner request 2026-12-17).

Source: USAspending.gov custom award download API (https://api.usaspending.gov/api/v2/bulk_download/awards/), the same
service behind "Download" on usaspending.gov, filtered to sub-award types only (procurement = subcontracts,
grant = subgrants). Subawards come from the FFATA Subaward Reporting System (SAM.gov). One window (a calendar month of
subaward action dates, split in halves if the API refuses it for size) is requested at a time, one request every few
seconds through loader.fetch (declared User-Agent); the zip holds All_Contracts_Subawards_*.csv and All_Assistance_Subawards_*.csv.
The API blocks some cloud IP ranges (the dev server's among them), so the download is run on the production server.

Schema usasub: awards (one row per subaward; officer names and pay are NOT stored), recipients (roll-up per subawardee),
primes (roll-up per prime awardee), agencies, states, loads (windows done).

Usage: python -m loader.usasub run [--from YYYY-MM] [--to YYYY-MM] [--redo] | recent | link | summarize
Refresh: weekly (Sunday), `recent` re-reads the last three months (SAM reports are late and amended), link, summarize.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import sys
import time
import zipfile
from datetime import date, timedelta
from pathlib import Path

from loader import db, fetch, rawarchive

RAW = Path("/bulk/usasub")
API = "https://api.usaspending.gov/api/v2/"
SOURCE = "usasub"
FIRST = (2007, 10)
csv.field_size_limit(10_000_000)

DDL = """
CREATE SCHEMA IF NOT EXISTS usasub;
CREATE TABLE IF NOT EXISTS usasub.awards (
    skey text PRIMARY KEY, kind text, prime_key text, prime_amount numeric(16,2), prime_fy smallint, agency text, sub_agency text,
    prime_uei text, prime_name text, sub_type text, sub_number text, amount numeric(16,2), action_date date, fy smallint,
    sub_uei text, sub_duns text, sub_name text, parent_name text, name_norm text, city text, state text, zip5 text,
    business_types text, nonprofit boolean, description text, permalink text, rkey text, sub_ein text);
CREATE INDEX IF NOT EXISTS usasub_aw_rkey ON usasub.awards (rkey, amount DESC);
CREATE INDEX IF NOT EXISTS usasub_aw_prime ON usasub.awards (prime_uei, amount DESC) WHERE prime_uei IS NOT NULL;
CREATE INDEX IF NOT EXISTS usasub_aw_primekey ON usasub.awards (prime_key);
CREATE INDEX IF NOT EXISTS usasub_aw_date ON usasub.awards (action_date);
CREATE TABLE IF NOT EXISTS usasub.recipients (
    rkey text PRIMARY KEY, name text, name_norm text, uei text, duns text, state text, city text, zip5 text, subawards integer, total numeric(18,2),
    n_primes integer, n_agencies integer, first_fy smallint, last_fy smallint, top_agency text, top_prime text, nonprofit boolean, ein text,
    contract_total numeric(18,2), assistance_total numeric(18,2), last_date date, prime_direct numeric(18,2));
CREATE INDEX IF NOT EXISTS usasub_rc_name ON usasub.recipients (name_norm);
CREATE INDEX IF NOT EXISTS usasub_rc_uei ON usasub.recipients (uei) WHERE uei IS NOT NULL;
CREATE INDEX IF NOT EXISTS usasub_rc_ein ON usasub.recipients (ein) WHERE ein IS NOT NULL;
CREATE INDEX IF NOT EXISTS usasub_rc_state ON usasub.recipients (state);
CREATE TABLE IF NOT EXISTS usasub.primes (
    pkey text PRIMARY KEY, name text, uei text, state text, subawards integer, total numeric(18,2), n_recipients integer, top_agency text,
    first_fy smallint, last_fy smallint);
CREATE TABLE IF NOT EXISTS usasub.agencies (agency text PRIMARY KEY, subawards integer, total numeric(18,2), n_recipients integer, top_recipient text);
CREATE TABLE IF NOT EXISTS usasub.states (state text PRIMARY KEY, subawards integer, total numeric(18,2), n_recipients integer, top_recipient text);
CREATE TABLE IF NOT EXISTS usasub.loads (win text PRIMARY KEY, rows integer, loaded timestamptz);
"""
# Subaward amounts are self-reported and some are typos (a $200 billion plumbing subcontract). Totals leave out amounts over $10 billion and amounts larger than the prime award they sit under.
OK = "CASE WHEN amount BETWEEN 0 AND 1e10 AND (prime_amount IS NULL OR prime_amount <= 0 OR amount <= prime_amount * 1.01) THEN amount END"
COLS = ("skey,kind,prime_key,prime_amount,prime_fy,agency,sub_agency,prime_uei,prime_name,sub_type,sub_number,amount,action_date,fy,sub_uei,sub_duns,"
        "sub_name,parent_name,name_norm,city,state,zip5,business_types,nonprofit,description,permalink,rkey").split(",")


def _s(v, n=300):
    v = (v or "").strip()
    return v[:n] or None


def _n(v):
    try:
        return round(float((v or "").replace(",", "")), 2)
    except ValueError:
        return None


def _d(v):
    m = re.match(r"(\d{4})-(\d\d)-(\d\d)", (v or "").strip())
    try:
        return date(int(m[1]), int(m[2]), int(m[3])) if m else None
    except ValueError:
        return None


def _y(v):
    v = (v or "").strip()
    return int(v) if v.isdigit() and 1990 < int(v) < 2100 else None


def _norm(name):
    from loader.recalls import core
    c = core(name or "")
    return c[:200] if c and len(c) >= 3 else None


def rkey_of(uei, name_norm, state):
    """One subawardee: its Unique Entity ID when it has one, else exact normalized name and state."""
    if uei:
        return uei.upper()
    if name_norm:
        return "n:" + hashlib.sha1(f"{name_norm}|{state or ''}".encode()).hexdigest()[:14]
    return None


def rows_of(fileobj, kind):
    r = csv.reader(io.TextIOWrapper(fileobj, encoding="utf-8", errors="replace", newline=""))
    h = {k: i for i, k in enumerate(next(r))}
    g = lambda row, k: row[h[k]] if k in h and h[k] < len(row) else ""   # noqa: E731
    for row in r:
        pk, num, amt = g(row, "prime_award_unique_key"), g(row, "subaward_number"), _n(g(row, "subaward_amount"))
        sname = _s(g(row, "subawardee_name"), 250)
        if not sname:
            continue
        rep = g(row, "subaward_sam_report_id")
        skey = hashlib.sha1(f"{kind}|{pk}|{num}|{rep}|{g(row, 'subaward_action_date')}|{g(row, 'subaward_amount')}|{sname}".encode()).hexdigest()[:24]
        uei = _s(g(row, "subawardee_uei"), 12)
        state = _s(g(row, "subawardee_state_code"), 2)
        z5 = re.sub(r"\D", "", g(row, "subawardee_zip_code"))[:5] or None
        nn = _norm(sname)
        bt = g(row, "subawardee_business_types").upper()
        nonprofit = "NOT FOR PROFIT" in bt or "NONPROFIT" in bt or "EDUCATIONAL" in bt or "HOSPITAL" in bt
        yield (skey, kind, _s(pk, 120), _n(g(row, "prime_award_amount")), _y(g(row, "prime_award_base_action_date_fiscal_year")),
               _s(g(row, "prime_award_awarding_agency_name"), 120), _s(g(row, "prime_award_awarding_sub_agency_name"), 120),
               _s(g(row, "prime_awardee_uei"), 12), _s(g(row, "prime_awardee_name"), 250), _s(g(row, "subaward_type"), 30), _s(num, 80), amt,
               _d(g(row, "subaward_action_date")), _y(g(row, "subaward_action_date_fiscal_year")), uei, _s(g(row, "subawardee_duns"), 9), sname,
               _s(g(row, "subawardee_parent_name"), 250), nn, _s(g(row, "subawardee_city_name"), 80), state, z5, _s(bt, 300), nonprofit,
               _s(g(row, "subaward_description"), 600), _s(g(row, "usaspending_permalink"), 300), rkey_of(uei, nn, state))


# ---- download -----------------------------------------------------------------------------------

def _api_json(path, data=None, timeout=120):
    """One USAspending API call through loader.fetch (the documented API: robots does not apply)."""
    try:
        r = fetch.post(API + path, json=data, timeout=timeout, crawl=False) if data is not None \
            else fetch.get(API + path, timeout=timeout, crawl=False)
    except fetch.FetchError as e:
        raise RuntimeError("usaspending api: " + str(e)[:200])
    try:
        return r.json()
    except ValueError:
        raise RuntimeError("usaspending api: " + r.text[:200].replace("\n", " "))


def request_window(a: date, b: date) -> Path | None:
    """Ask the API for the subawards with action dates a..b, wait for the zip, download it, return its path (None when the
    download was deferred to a later run). The zip is kept in the raw archive as subawards_<a>_<b>.zip; with --from-archive it
    comes back from there and the API is not called."""
    RAW.mkdir(parents=True, exist_ok=True)
    dest = RAW / f"subawards_{a}_{b}.zip"
    if fetch.FROM_ARCHIVE:
        try:
            return rawarchive.restore(SOURCE, dest, name=dest.name, date=fetch.FROM_ARCHIVE)
        except rawarchive.NotArchived as e:
            raise RuntimeError(str(e))
    body = {"filters": {"sub_award_types": ["procurement", "grant"], "date_type": "action_date",
                        "date_range": {"start_date": a.isoformat(), "end_date": b.isoformat()}}, "file_format": "csv"}
    j = _api_json("bulk_download/awards/", body)
    if "file_name" not in j:
        raise RuntimeError(f"request refused: {json.dumps(j)[:300]}")
    name = j["file_name"]
    for _ in range(360):                       # up to an hour
        time.sleep(10)
        s = _api_json("download/status?file_name=" + name)
        if s.get("status") == "finished":
            break
        if s.get("status") == "failed":
            raise RuntimeError(f"download failed: {s.get('message')}")
    else:
        raise RuntimeError("download timed out")
    try:
        res = fetch.download(j["file_url"], dest, source=SOURCE, name=dest.name, heavy=True, force=True, timeout=3600)
    except fetch.FetchError as e:
        raise RuntimeError(f"download failed: {e}")
    if res.deferred:
        print(f"usasub: {a}..{b} zip deferred to a later run (quiet hours are far away)")
        return None
    return dest


def load_zip(path: Path) -> int:
    n = 0
    with db.connect() as conn, zipfile.ZipFile(path) as z:
        conn.execute("SET statement_timeout = 0")
        conn.execute("CREATE TEMP TABLE st (LIKE usasub.awards INCLUDING DEFAULTS) ON COMMIT DROP")
        with conn.cursor().copy(f"COPY st ({', '.join(COLS)}) FROM STDIN") as cp:
            for info in z.infolist():
                kind = "contract" if "Contracts_Subawards" in info.filename else "assistance" if "Assistance_Subawards" in info.filename else None
                if not kind or not info.filename.endswith(".csv"):
                    continue
                with z.open(info) as f:
                    for row in rows_of(f, kind):
                        cp.write_row(row)
                        n += 1
        conn.execute(f"""INSERT INTO usasub.awards ({', '.join(COLS)})
                         SELECT DISTINCT ON (skey) {', '.join(COLS)} FROM st ORDER BY skey
                         ON CONFLICT (skey) DO UPDATE SET amount = excluded.amount, description = excluded.description,
                             permalink = excluded.permalink, prime_amount = excluded.prime_amount""")
        conn.commit()
    return n


def _windows(first: tuple, last: tuple):
    y, m = first
    while (y, m) <= last:
        a = date(y, m, 1)
        b = date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1)
        yield a, b
        y, m = y + (m == 12), m % 12 + 1


def run_window(a: date, b: date, status=print, depth=0) -> int:
    win = f"{a}..{b}"
    try:
        p = request_window(a, b)
    except RuntimeError as e:
        if depth < 3 and a < b:
            status(f"usasub: {win} refused ({e}); splitting")
            mid = a + (b - a) // 2
            return run_window(a, mid, status, depth + 1) + run_window(mid + timedelta(days=1), b, status, depth + 1)
        raise
    if p is None:
        status(f"usasub: {win}: download deferred; nothing new this run")
        return 0
    n = load_zip(p)
    p.unlink()
    with db.connect() as conn:
        conn.execute("""INSERT INTO usasub.loads (win, rows, loaded) VALUES (%s, %s, now())
                        ON CONFLICT (win) DO UPDATE SET rows = excluded.rows, loaded = now()""", (win, n))
        conn.commit()
    status(f"usasub: {win}: {n:,} subawards")
    return n


def _ym(s):
    y, m = s.split("-")
    return int(y), int(m)


def run(first=FIRST, last=None, redo=False, status=print) -> int:
    today = date.today()
    last = last or (today.year, today.month)
    with db.connect() as conn:
        conn.execute(DDL)
        conn.commit()
        done = {r[0] for r in conn.execute("SELECT win FROM usasub.loads").fetchall()}
    total = 0
    for a, b in _windows(first, last):
        # a finished month older than 90 days is not asked for twice unless redo
        if not redo and f"{a}..{b}" in done and b < today - timedelta(days=90):
            continue
        total += run_window(a, b, status)
        time.sleep(5)
    return total


def recent(status=print) -> int:
    t = date.today()
    y, m = t.year, t.month - 2
    if m < 1:
        y, m = y - 1, m + 12
    return run((y, m), (t.year, t.month), redo=True, status=status)


# ---- links and roll-ups -------------------------------------------------------------------------

def link(status=print) -> None:
    """Subawardees that file a Form 990: sub_ein = the one EIN in `organizations` with the same normalized name (np_name_core) and ZIP5,
    exactly one filer (the rule loader/usaspending.link_orgs uses for prime recipients). Deterministic; no AI."""
    from loader.fec_links import ensure_function
    with db.connect() as conn:
        ensure_function(conn)
        conn.execute("SET statement_timeout = 0")
        conn.execute("""CREATE TEMP TABLE org_keys AS
                        SELECT np_name_core(name) AS core, left(regexp_replace(zip, '\\D', '', 'g'), 5) AS z5, min(ein) AS ein
                        FROM organizations WHERE name IS NOT NULL AND zip IS NOT NULL GROUP BY 1, 2 HAVING count(*) = 1""")
        conn.execute("CREATE INDEX ON org_keys (core, z5)")
        conn.execute("""CREATE TEMP TABLE rec AS SELECT DISTINCT sub_name, zip5, np_name_core(sub_name) AS core FROM usasub.awards
                        WHERE zip5 IS NOT NULL AND sub_ein IS NULL""")
        conn.execute("""UPDATE usasub.awards a SET sub_ein = k.ein FROM rec r JOIN org_keys k ON k.core = r.core AND k.z5 = r.zip5
                        WHERE a.sub_name = r.sub_name AND a.zip5 = r.zip5 AND a.sub_ein IS NULL""")
        conn.commit()
        n = conn.execute("SELECT count(DISTINCT rkey) FILTER (WHERE sub_ein IS NOT NULL), count(DISTINCT rkey) FROM usasub.awards").fetchone()
    status(f"usasub: subawardees linked to a 990 filer {n[0]:,} of {n[1]:,}")


def summarize(status=print) -> None:
    with db.connect() as conn:
        conn.execute(DDL)
        conn.commit()
        conn.execute("SET statement_timeout = 0")
        conn.execute("SET work_mem = '512MB'")
        for t in ("recipients", "primes", "agencies", "states"):
            conn.execute(f"DROP TABLE IF EXISTS usasub.{t}_new")
            conn.execute(f"CREATE TABLE usasub.{t}_new (LIKE usasub.{t} INCLUDING DEFAULTS)")
        conn.execute(("""
            INSERT INTO usasub.recipients_new
            SELECT rkey, (array_agg(sub_name ORDER BY action_date DESC NULLS LAST))[1], max(name_norm), max(sub_uei), max(sub_duns),
                   (array_agg(state ORDER BY action_date DESC NULLS LAST))[1], (array_agg(city ORDER BY action_date DESC NULLS LAST))[1],
                   (array_agg(zip5 ORDER BY action_date DESC NULLS LAST))[1], count(*)::int, sum({OK}),
                   count(DISTINCT coalesce(prime_uei, prime_name))::int, count(DISTINCT agency)::int, min(fy), max(fy),
                   mode() WITHIN GROUP (ORDER BY agency), mode() WITHIN GROUP (ORDER BY prime_name), bool_or(nonprofit), max(sub_ein),
                   sum({OK}) FILTER (WHERE kind = 'contract'), sum({OK}) FILTER (WHERE kind = 'assistance'), max(action_date), NULL
            FROM usasub.awards WHERE rkey IS NOT NULL GROUP BY rkey""").replace("{OK}", OK))
        conn.execute(("""
            INSERT INTO usasub.primes_new
            SELECT coalesce(prime_uei, 'n:' || md5(prime_name)), (array_agg(prime_name ORDER BY action_date DESC NULLS LAST))[1], max(prime_uei), NULL,
                   count(*)::int, sum({OK}), count(DISTINCT rkey)::int, mode() WITHIN GROUP (ORDER BY agency), min(fy), max(fy)
            FROM usasub.awards WHERE prime_name IS NOT NULL GROUP BY 1""").replace("{OK}", OK))
        conn.execute(("""
            INSERT INTO usasub.agencies_new
            SELECT agency, count(*)::int, sum({OK}), count(DISTINCT rkey)::int, mode() WITHIN GROUP (ORDER BY sub_name)
            FROM usasub.awards WHERE agency IS NOT NULL GROUP BY 1""").replace("{OK}", OK))
        conn.execute(("""
            INSERT INTO usasub.states_new
            SELECT state, count(*)::int, sum({OK}), count(DISTINCT rkey)::int, mode() WITHIN GROUP (ORDER BY sub_name)
            FROM usasub.awards WHERE state ~ '^[A-Z]{2}$' GROUP BY 1""").replace("{OK}", OK))
        conn.commit()
        for t in ("recipients", "primes", "agencies", "states"):
            db.swap_table(conn, f"usasub.{t}")
            conn.commit()
        n = conn.execute("SELECT count(*), coalesce(sum(total), 0) FROM usasub.recipients").fetchone()
    status(f"usasub: {n[0]:,} subawardees, ${n[1]:,.0f}")


def main(argv=None) -> None:
    a = list(argv if argv is not None else sys.argv[1:]) or ["recent", "link", "summarize"]
    if "run" in a:
        f = _ym(a[a.index("--from") + 1]) if "--from" in a else FIRST
        t = _ym(a[a.index("--to") + 1]) if "--to" in a else None
        run(f, t, redo="--redo" in a, status=lambda m: print(m, flush=True))
    if "recent" in a:
        try:
            recent(status=lambda m: print(m, flush=True))
        except Exception as e:          # the API refuses some hosts (dev): keep the nightly going with what is loaded
            print(f"usasub: recent refresh skipped: {e}", flush=True)
    if "link" in a:
        link()
    if "summarize" in a:
        summarize()


if __name__ == "__main__":
    main()
