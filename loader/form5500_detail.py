"""Form 5500 detail: plan financials (Schedules H and I), service providers and their fees (Schedule C), and plan
size (participants), from the Department of Labor's EFAST2 bulk datasets
(https://www.dol.gov/agencies/ebsa/about-ebsa/our-activities/public-disclosure/foia/form-5500-datasets;
owner, 2026-12-16 data queue #1). Adds to loader/form5500.py, which keeps names and states.

Files in /bulk/form5500/detail (per plan year, ACK_ID joins to form5500_filings):
  F_SCH_H_{y}_Latest.zip               large-plan financial statements
  F_SCH_I_{y}_Latest.zip               small-plan financial statements
  F_SCH_C_PART1_ITEM2_{y}_Latest.zip   service providers paid $5,000+ (direct and indirect compensation)
  F_SCH_C_PART1_ITEM1_{y}_Latest.zip   service providers who got only indirect compensation (names, no amounts)
  plus the main F_5500 / F_5500_SF files, read again for participant counts, business code and plan type.

Tables (a re-run replaces a year's rows; ACK_ID is the key):
  form5500_fin        one row per filing with a Schedule H or I: assets, liabilities, contributions, benefits, income,
                      expenses, administrative expenses and fees, and the plan's auditor
  form5500_providers  one row per provider line on Schedule C (kind 'paid' or 'indirect')
  form5500_plan_info  participants, business code, plan entity and benefit codes
  form5500_provider_totals  one row per provider EIN (the page and the leaderboards)

Usage: .venv/bin/python -m loader.form5500_detail [download] [load [YEAR ...]] [summarize]
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import sys
import time
import urllib.request
import zipfile
from pathlib import Path

from app.names import normalize_name
from loader import db
from loader.form5500 import BASE, FIRST_YEAR, RAW, UA, _ein, _s, _state, _year

DETAIL = RAW / "detail"
FILES = {"H": "F_SCH_H_{year}_Latest.zip", "I": "F_SCH_I_{year}_Latest.zip",
         "C2": "F_SCH_C_PART1_ITEM2_{year}_Latest.zip", "C1": "F_SCH_C_PART1_ITEM1_{year}_Latest.zip"}

DDL = """
CREATE TABLE IF NOT EXISTS form5500_fin (
    ack_id text PRIMARY KEY, year smallint NOT NULL, form text NOT NULL, plan_year smallint, ein text, plan_num text,
    assets_boy bigint, assets_eoy bigint, liabilities_eoy bigint, net_assets_eoy bigint, contrib_total bigint,
    contrib_employer bigint, contrib_participants bigint, benefits_paid bigint, income_total bigint, expenses_total bigint,
    admin_expenses bigint, fees_professional bigint, fees_contract_admin bigint, fees_investment bigint, fees_other bigint,
    auditor_name text, auditor_ein text);
CREATE INDEX IF NOT EXISTS form5500_fin_year ON form5500_fin (year);
CREATE INDEX IF NOT EXISTS form5500_fin_ein ON form5500_fin (ein);
CREATE TABLE IF NOT EXISTS form5500_providers (
    ack_id text NOT NULL, row_order int, year smallint NOT NULL, kind text NOT NULL, name text NOT NULL, ein text,
    state text, city text, service_codes text, relation text, direct_comp bigint, indirect_comp bigint);
CREATE INDEX IF NOT EXISTS form5500_providers_ack ON form5500_providers (ack_id);
CREATE INDEX IF NOT EXISTS form5500_providers_ein ON form5500_providers (ein) WHERE ein IS NOT NULL;
CREATE INDEX IF NOT EXISTS form5500_providers_year ON form5500_providers (year);
CREATE TABLE IF NOT EXISTS form5500_plan_info (
    ack_id text PRIMARY KEY, year smallint NOT NULL, participants integer, active_participants integer,
    business_code text, entity_code text, pension_codes text, welfare_codes text);
CREATE INDEX IF NOT EXISTS form5500_plan_info_year ON form5500_plan_info (year);
CREATE TABLE IF NOT EXISTS form5500_detail_files (
    file text PRIMARY KEY, kind text, year smallint, bytes bigint, rows integer, loaded timestamptz);
"""


def _n(v):
    """A whole-dollar amount (the files hold integers, sometimes negative) or None."""
    v = (v or "").strip().replace(",", "")
    if not v:
        return None
    try:
        return int(float(v))
    except ValueError:
        return None


def _rows(path: Path):
    with zipfile.ZipFile(path) as z:
        member = next(m for m in z.namelist() if m.lower().endswith(".csv"))
        with z.open(member) as raw:
            text = io.TextIOWrapper(raw, encoding="utf-8", errors="replace", newline="")
            for r in csv.DictReader(text):
                if (r.get("ACK_ID") or "").strip():
                    yield r


def download(years=None, status=print) -> None:
    DETAIL.mkdir(parents=True, exist_ok=True)
    for year in years or range(FIRST_YEAR, dt.date.today().year + 1):
        for kind, pat in FILES.items():
            name = pat.format(year=year)
            path = DETAIL / name
            if path.exists() and path.stat().st_size > 1000:
                continue
            req = urllib.request.Request(BASE.format(year=year, name=name), headers={"User-Agent": UA})
            try:
                with urllib.request.urlopen(req, timeout=600) as r, open(path.with_suffix(".part"), "wb") as out:
                    while chunk := r.read(1 << 20):
                        out.write(chunk)
            except Exception as e:  # noqa: BLE001 - a year or file not published
                status(f"form5500_detail: {name}: {type(e).__name__}")
                path.with_suffix(".part").unlink(missing_ok=True)
                continue
            path.with_suffix(".part").rename(path)
            status(f"form5500_detail: {name} {path.stat().st_size:,} bytes")
            time.sleep(2)            # polite: a request every couple of seconds at most


def _fin_row(kind, year, r):
    if kind == "H":
        return (r["ACK_ID"].strip(), year, "H", _year(r.get("SCH_H_PLAN_YEAR_BEGIN_DATE")), _ein(r.get("SCH_H_EIN")),
                _s(r.get("SCH_H_PN"), 3), _n(r.get("TOT_ASSETS_BOY_AMT")), _n(r.get("TOT_ASSETS_EOY_AMT")),
                _n(r.get("TOT_LIABILITIES_EOY_AMT")), _n(r.get("NET_ASSETS_EOY_AMT")), _n(r.get("TOT_CONTRIB_AMT")),
                _n(r.get("EMPLR_CONTRIB_INCOME_AMT")), _n(r.get("PARTICIPANT_CONTRIB_AMT")), _n(r.get("TOT_DISTRIB_BNFT_AMT")),
                _n(r.get("TOT_INCOME_AMT")), _n(r.get("TOT_EXPENSES_AMT")), _n(r.get("TOT_ADMIN_EXPENSES_AMT")),
                _n(r.get("PROFESSIONAL_FEES_AMT")), _n(r.get("CONTRACT_ADMIN_FEES_AMT")), _n(r.get("INVST_MGMT_FEES_AMT")),
                _n(r.get("OTHER_ADMIN_FEES_AMT")), _s(r.get("ACCOUNTANT_FIRM_NAME"), 200), _ein(r.get("ACCOUNTANT_FIRM_EIN")))
    return (r["ACK_ID"].strip(), year, "I", _year(r.get("SCH_I_PLAN_YEAR_BEGIN_DATE")), _ein(r.get("SCH_I_EIN")),
            _s(r.get("SCH_I_PLAN_NUM"), 3), _n(r.get("SMALL_TOT_ASSETS_BOY_AMT")), _n(r.get("SMALL_TOT_ASSETS_EOY_AMT")),
            _n(r.get("SMALL_TOT_LIABILITIES_EOY_AMT")), _n(r.get("SMALL_NET_ASSETS_EOY_AMT")),
            None, _n(r.get("SMALL_EMPLR_CONTRIB_INCOME_AMT")), _n(r.get("SMALL_PARTICIPANT_CONTRIB_AMT")),
            _n(r.get("SMALL_TOT_DISTRIB_BNFT_AMT")), _n(r.get("SMALL_TOT_INCOME_AMT")), _n(r.get("SMALL_TOT_EXPENSES_AMT")),
            _n(r.get("SMALL_ADMIN_SRVC_PROVIDERS_AMT")), None, None, None, None, None, None)


FIN_COLS = ["ack_id", "year", "form", "plan_year", "ein", "plan_num", "assets_boy", "assets_eoy", "liabilities_eoy",
            "net_assets_eoy", "contrib_total", "contrib_employer", "contrib_participants", "benefits_paid", "income_total",
            "expenses_total", "admin_expenses", "fees_professional", "fees_contract_admin", "fees_investment", "fees_other",
            "auditor_name", "auditor_ein"]
PROV_COLS = ["ack_id", "row_order", "year", "kind", "name", "ein", "state", "city", "service_codes", "relation",
             "direct_comp", "indirect_comp"]
INFO_COLS = ["ack_id", "year", "participants", "active_participants", "business_code", "entity_code", "pension_codes",
             "welfare_codes"]


def _prov_row(kind, year, r):
    p = "PROVIDER_OTHER_" if kind == "C2" else "PROVIDER_ELIGIBLE_"
    name = _s(r.get(p + "NAME"), 200)
    if not name:
        return None
    if kind == "C2":
        ind = _n(r.get("PROV_OTHER_TOT_IND_COMP_AMT"))
        return (r["ACK_ID"].strip(), _n(r.get("ROW_ORDER")), year, "paid", name, _ein(r.get(p + "EIN")),
                _state(r.get(p + "US_STATE")), _s(r.get(p + "US_CITY"), 100), _s(r.get(p + "SRVC_CODES"), 60),
                _s(r.get(p + "RELATION"), 60), _n(r.get(p + "DIRECT_COMP_AMT")), ind)
    return (r["ACK_ID"].strip(), _n(r.get("ROW_ORDER")), year, "indirect", name, _ein(r.get(p + "EIN")),
            _state(r.get(p + "US_STATE")), _s(r.get(p + "US_CITY"), 100), None, None, None, None)


def _info_row(form, year, r):
    if form == "5500":
        return (r["ACK_ID"].strip(), year, _n(r.get("TOT_PARTCP_BOY_CNT")), _n(r.get("TOT_ACTIVE_PARTCP_CNT")),
                _s(r.get("BUSINESS_CODE"), 8), _s(r.get("TYPE_PLAN_ENTITY_CD"), 4), _s(r.get("TYPE_PENSION_BNFT_CODE"), 80),
                _s(r.get("TYPE_WELFARE_BNFT_CODE"), 80))
    return (r["ACK_ID"].strip(), year, _n(r.get("SF_TOT_PARTCP_BOY_CNT")), _n(r.get("SF_TOT_ACT_PARTCP_EOY_CNT")),
            _s(r.get("SF_BUSINESS_CODE"), 8), _s(r.get("SF_PLAN_ENTITY_CD"), 4), _s(r.get("SF_TYPE_PENSION_BNFT_CODE"), 80),
            _s(r.get("SF_TYPE_WELFARE_BNFT_CODE"), 80))


def load_year(conn, year: int, status=print) -> None:
    now = dt.datetime.now(dt.UTC)
    # financials: H and I together replace the year's form5500_fin
    paths = {k: DETAIL / pat.format(year=year) for k, pat in FILES.items()}
    if paths["H"].exists() or paths["I"].exists():
        conn.execute("CREATE TEMP TABLE IF NOT EXISTS tmp_fin (LIKE form5500_fin)")
        conn.execute("TRUNCATE tmp_fin")
        n = 0
        with conn.cursor() as cur, cur.copy(f"COPY tmp_fin ({', '.join(FIN_COLS)}) FROM STDIN") as cp:
            for kind in ("H", "I"):
                if paths[kind].exists():
                    for r in _rows(paths[kind]):
                        cp.write_row(_fin_row(kind, year, r))
                        n += 1
        conn.execute("DELETE FROM form5500_fin WHERE year = %s OR ack_id IN (SELECT ack_id FROM tmp_fin)", (year,))
        conn.execute(f"INSERT INTO form5500_fin ({', '.join(FIN_COLS)}) SELECT DISTINCT ON (ack_id) {', '.join(FIN_COLS)} "
                     f"FROM tmp_fin ORDER BY ack_id")
        status(f"form5500_detail: {year}: {n:,} financial statements")
    # providers
    if paths["C2"].exists() or paths["C1"].exists():
        conn.execute("DELETE FROM form5500_providers WHERE year = %s", (year,))
        n = 0
        with conn.cursor() as cur, cur.copy(f"COPY form5500_providers ({', '.join(PROV_COLS)}) FROM STDIN") as cp:
            for kind in ("C2", "C1"):
                if paths[kind].exists():
                    for r in _rows(paths[kind]):
                        row = _prov_row(kind, year, r)
                        if row:
                            cp.write_row(row)
                            n += 1
        status(f"form5500_detail: {year}: {n:,} provider lines")
    # plan info from the main files
    conn.execute("DELETE FROM form5500_plan_info WHERE year = %s", (year,))
    n = 0
    seen = set()
    with conn.cursor() as cur, cur.copy(f"COPY form5500_plan_info ({', '.join(INFO_COLS)}) FROM STDIN") as cp:
        for form, pat in (("5500", "F_5500_{year}_Latest.zip"), ("5500-SF", "F_5500_SF_{year}_Latest.zip")):
            path = RAW / pat.format(year=year)
            if path.exists():
                for r in _rows(path):
                    row = _info_row(form, year, r)
                    if row[0] not in seen:
                        seen.add(row[0])
                        cp.write_row(row)
                        n += 1
    status(f"form5500_detail: {year}: {n:,} plan info rows")
    for kind, path in paths.items():
        if path.exists():
            conn.execute("""INSERT INTO form5500_detail_files (file, kind, year, bytes, loaded) VALUES (%s, %s, %s, %s, now())
                            ON CONFLICT (file) DO UPDATE SET bytes = excluded.bytes, loaded = now()""",
                         (path.name, kind, year, path.stat().st_size))
    conn.commit()


def load(years=None, status=print) -> None:
    with db.connect() as conn:
        conn.execute(DDL)
        conn.execute("SET statement_timeout = 0")
        conn.commit()
        for year in years or range(FIRST_YEAR, dt.date.today().year + 1):
            load_year(conn, year, status)


def summarize(status=print) -> None:
    """form5500_provider_totals: one row per provider EIN with its latest name, state, plans served, sponsors served and
    the direct compensation reported (all years, and the latest complete year)."""
    from loader.recalls import core
    with db.connect() as conn:
        conn.execute("SET statement_timeout = 0")
        conn.execute("SET work_mem = '1GB'")
        conn.execute("DROP TABLE IF EXISTS form5500_provider_totals_new")
        conn.execute("""
            CREATE TABLE form5500_provider_totals_new AS
            WITH base AS (SELECT p.ein, p.name, p.state, p.year, p.kind, p.ack_id, p.direct_comp, p.indirect_comp, f.sponsor_ein
                          FROM form5500_providers p LEFT JOIN form5500_filings f USING (ack_id) WHERE p.ein IS NOT NULL),
                 latest AS (SELECT DISTINCT ON (ein) ein, name, state FROM base ORDER BY ein, year DESC),
                 mx AS (SELECT max(year) - 1 AS y FROM form5500_providers)
            SELECT l.ein, l.name, ''::text AS name_core, l.state,
                   count(DISTINCT b.ack_id)::int AS filings, count(DISTINCT b.sponsor_ein)::int AS sponsors,
                   coalesce(sum(b.direct_comp) FILTER (WHERE b.kind = 'paid'), 0)::bigint AS direct_all,
                   coalesce(sum(b.direct_comp) FILTER (WHERE b.kind = 'paid' AND b.year = mx.y), 0)::bigint AS direct_latest,
                   count(DISTINCT b.ack_id) FILTER (WHERE b.year = mx.y)::int AS filings_latest,
                   mx.y AS latest_year, min(b.year)::smallint AS first_year, max(b.year)::smallint AS last_year
            FROM latest l JOIN base b USING (ein) CROSS JOIN mx GROUP BY l.ein, l.name, l.state, mx.y""")
        rows = conn.execute("SELECT ein, name FROM form5500_provider_totals_new").fetchall()
        conn.execute("CREATE TEMP TABLE f5p_core (ein text, core text) ON COMMIT DROP")
        with conn.cursor() as cur, cur.copy("COPY f5p_core FROM STDIN") as cp:
            for ein, name in rows:
                cp.write_row((ein, core(name)[:300]))
        conn.execute("UPDATE form5500_provider_totals_new s SET name_core = c.core FROM f5p_core c WHERE c.ein = s.ein")
        conn.execute("ALTER TABLE form5500_provider_totals_new ADD PRIMARY KEY (ein)")
        conn.execute("CREATE INDEX ON form5500_provider_totals_new (name_core text_pattern_ops)")
        conn.execute("CREATE INDEX ON form5500_provider_totals_new (direct_latest DESC)")
        db.swap_table(conn, "form5500_provider_totals")
        conn.commit()
        n = conn.execute("SELECT count(*) FROM form5500_provider_totals").fetchone()[0]
    status(f"form5500_detail: {n:,} providers")


def summarize_provider_detail(status=print) -> None:
    """The three small tables a provider page reads (owner, 2026-12-17: the biggest providers have 80,000 lines and the page timed out
    under crawler load): form5500_provider_sponsors (the top 200 sponsors per provider), form5500_provider_years, form5500_provider_extra
    (names and service codes)."""
    with db.connect() as conn:
        conn.execute("SET statement_timeout = 0")
        conn.execute("SET work_mem = '1GB'")
        conn.execute("DROP TABLE IF EXISTS form5500_provider_sponsors_new")
        conn.execute("""
            CREATE TABLE form5500_provider_sponsors_new AS
            SELECT * FROM (
                SELECT x.ein, f.sponsor_ein, max(f.sponsor_name) AS name, max(f.sponsor_state) AS state,
                       sum(x.direct_comp) FILTER (WHERE x.kind = 'paid') AS comp, count(DISTINCT x.ack_id)::int AS filings,
                       min(x.year) AS y0, max(x.year) AS y1, string_agg(DISTINCT x.service_codes, ' ') AS codes,
                       row_number() OVER (PARTITION BY x.ein ORDER BY sum(x.direct_comp) FILTER (WHERE x.kind = 'paid') DESC NULLS LAST,
                                          count(DISTINCT x.ack_id) DESC) AS rk
                FROM form5500_providers x JOIN form5500_filings f USING (ack_id)
                WHERE x.ein IS NOT NULL AND f.sponsor_ein IS NOT NULL GROUP BY x.ein, f.sponsor_ein) a WHERE rk <= 200""")
        conn.execute("CREATE INDEX ON form5500_provider_sponsors_new (ein, rk)")
        db.swap_table(conn, "form5500_provider_sponsors")
        conn.execute("DROP TABLE IF EXISTS form5500_provider_years_new")
        conn.execute("""CREATE TABLE form5500_provider_years_new AS
                        SELECT ein, year, sum(direct_comp) FILTER (WHERE kind = 'paid') AS comp, count(DISTINCT ack_id)::int AS filings
                        FROM form5500_providers WHERE ein IS NOT NULL GROUP BY ein, year""")
        conn.execute("CREATE INDEX ON form5500_provider_years_new (ein)")
        db.swap_table(conn, "form5500_provider_years")
        conn.execute("DROP TABLE IF EXISTS form5500_provider_extra_new")
        conn.execute("""CREATE TABLE form5500_provider_extra_new AS
                        WITH n AS (SELECT ein, name, count(*) AS n, row_number() OVER (PARTITION BY ein ORDER BY count(*) DESC) AS rk
                                   FROM form5500_providers WHERE ein IS NOT NULL GROUP BY ein, name)
                        SELECT c.ein, c.codes, (SELECT jsonb_agg(jsonb_build_object('name', n.name, 'n', n.n) ORDER BY n.rk) FROM n WHERE n.ein = c.ein AND n.rk <= 10) AS names
                        FROM (SELECT ein, string_agg(DISTINCT service_codes, ' ') AS codes FROM form5500_providers WHERE ein IS NOT NULL GROUP BY ein) c""")
        conn.execute("CREATE UNIQUE INDEX ON form5500_provider_extra_new (ein)")
        db.swap_table(conn, "form5500_provider_extra")
        conn.commit()
    status("form5500: provider detail tables built")


def summarize_sponsors(status=print) -> None:
    """form5500_sponsor_fin: for each sponsor EIN, its latest plan year with financial statements: plans, participants,
    assets, benefits paid, expenses and administrative expenses summed over that year's filings."""
    with db.connect() as conn:
        conn.execute("SET statement_timeout = 0")
        conn.execute("SET work_mem = '1GB'")
        conn.execute("DROP TABLE IF EXISTS form5500_sponsor_fin_new")
        conn.execute("""
            CREATE TABLE form5500_sponsor_fin_new AS
            WITH j AS (SELECT f.sponsor_ein AS ein, f.plan_year, f.plan_num, x.assets_eoy, x.liabilities_eoy, x.benefits_paid,
                              x.expenses_total, x.admin_expenses, x.contrib_total, i.participants
                       FROM form5500_fin x JOIN form5500_filings f USING (ack_id) LEFT JOIN form5500_plan_info i USING (ack_id)
                       WHERE f.sponsor_ein IS NOT NULL AND f.plan_year IS NOT NULL),
                 mx AS (SELECT ein, max(plan_year) AS y FROM j GROUP BY ein)
            SELECT j.ein, mx.y::smallint AS plan_year, count(DISTINCT j.plan_num)::int AS plans,
                   coalesce(sum(j.participants), 0)::bigint AS participants, coalesce(sum(j.assets_eoy), 0)::bigint AS assets,
                   coalesce(sum(j.liabilities_eoy), 0)::bigint AS liabilities, coalesce(sum(j.benefits_paid), 0)::bigint AS benefits_paid,
                   coalesce(sum(j.contrib_total), 0)::bigint AS contributions, coalesce(sum(j.expenses_total), 0)::bigint AS expenses,
                   coalesce(sum(j.admin_expenses), 0)::bigint AS admin_expenses
            FROM j JOIN mx ON mx.ein = j.ein AND mx.y = j.plan_year GROUP BY j.ein, mx.y""")
        conn.execute("ALTER TABLE form5500_sponsor_fin_new ADD PRIMARY KEY (ein)")
        conn.execute("CREATE INDEX ON form5500_sponsor_fin_new (assets DESC)")
        db.swap_table(conn, "form5500_sponsor_fin")
        conn.commit()
        n = conn.execute("SELECT count(*) FROM form5500_sponsor_fin").fetchone()[0]
    status(f"form5500_detail: {n:,} sponsors with financials")


def main(argv=None) -> None:
    args = list(argv if argv is not None else sys.argv[1:])
    years = [int(a) for a in args if a.isdigit()]
    cmds = [a for a in args if not a.isdigit()] or ["download", "load", "summarize"]
    if "download" in cmds:
        download(years or None)
    if "load" in cmds:
        load(years or None)
    if "summarize" in cmds:
        summarize()
        summarize_sponsors()
        summarize_provider_detail()


if __name__ == "__main__":
    main()
