"""The people index (owner, 2026-11-29): every person named in any record, one row per person-record, searchable by
surname key + first name in milliseconds (table person_index). Built by `python -m loader.people_index build`.

Why: the site search only read the 990 people and Form D/ADV people tables; officers on state registrations, UK
Companies House, payroll, patents, donations, awards and the rest were invisible to it.

Keys (SQL functions pk_parts / pk_skey, migrations/versions/0083): `sk` folds transliteration variants of the
surname (Dokuchaev / Dokuchayev / Dokuchaiev / Dokuchaeva), `first` is the cleaned first name (nickname and
transliteration variants are expanded at search time, app/who.py). Each source is one INSERT..SELECT, resumable
(person_index_sources records finished ones), read-only on the source tables.
"""
from __future__ import annotations

import os
import sys
import time

import psycopg

ORG_WORDS = (r"\y(inc|llc|corp|company|co|ltd|services?|agents?|corporation|registered|trust|law|group|associates|"
             r"partners|lp|llp|pllc|pc|bank|solutions|holdings|incorporators?|national|business|filings?)\y")
ADDR = "lower(regexp_replace(coalesce({s},''), '[^A-Za-z0-9]', '', 'g')) || '|' || coalesce(left({z},5),'')"

# Each source: code -> SELECT of (name, org, org_key, role, state, city, addr_key, birth, y1, y2, amount, ref, rank).
SOURCES: list[tuple[str, str]] = [
 ("iapd", """SELECT i.name, NULL::text org, NULL::text org_key, 'investment adviser / broker (IAPD)' role, i.states[1] state, NULL::text city,
      NULL::text addr_key, NULL::int birth, NULL::int y1, extract(year from i.feed_date)::int y2, NULL::numeric amount, i.crd ref, 2 rank
      FROM iapd_individuals i"""),
 ("wiki", """SELECT w.fl name, NULL, 'wd:'||w.qid, 'Wikipedia / Wikidata person' role, NULL, NULL, NULL, NULL::int, NULL::int, NULL::int, NULL::numeric, w.qid, 1
      FROM wiki.person_name w WHERE w.src = 'label'"""),
 ("donor990", """SELECT d.name, NULL, d.ein org_key, 'donor on a 990 Schedule B' role, d.state, d.city, NULL, NULL::int, min(d.tax_year)::int, max(d.tax_year)::int,
      max(d.total_amount)::numeric, d.ein||'|'||d.name_norm, 1
      FROM donors d WHERE d.is_person GROUP BY d.ein, d.name, d.name_norm, d.state, d.city"""),
 ("fecdon", """SELECT f.name, f.employer org, NULL org_key, 'political donor' || coalesce(' (' || nullif(f.occupation,'') || ')','') role, f.state, f.city,
      NULL, NULL::int, min(f.cycle)::int, max(f.cycle)::int, sum(f.total)::numeric, f.zip5||'|'||f.name_norm, 2
      FROM fec_donor_totals f GROUP BY f.name, f.employer, f.occupation, f.state, f.city, f.zip5, f.name_norm"""),
 ("optpay", """SELECT o.name, NULL, NULL, 'physician / clinician paid by drug and device makers' || coalesce(' (' || o.specialty || ')','') role,
      o.state, o.city, NULL, NULL::int, o.first_year::int, o.last_year::int, o.total, o.key, 2
      FROM op_recipients o WHERE o.kind <> 'teaching_hospital' OR o.kind IS NULL"""),
 ("lobby", """SELECT l.name, NULL, NULL, 'federal lobbyist' role, NULL, NULL, NULL, NULL::int, NULL::int, NULL::int, NULL::numeric, l.lobbyist_id::text, 2
      FROM (SELECT lobbyist_id, max(name) name FROM lda_activity_lobbyists WHERE lobbyist_id IS NOT NULL GROUP BY lobbyist_id) l"""),
 ("secsell", """SELECT max(h.name_raw), max(h.issuer), h.cik::text, 'selling stockholder in an SEC resale filing: ' || coalesce(to_char(max(h.shares_offered), 'FM999,999,999,999'), 'n/a') || ' shares offered (' || max(h.form) || ')' role,
      NULL, NULL, NULL, NULL::int, extract(year from min(h.filed))::int, extract(year from max(h.filed))::int, NULL::numeric, h.name_norm, 2
      FROM sellers.holders h WHERE h.kind = 'person' GROUP BY h.name_norm, h.cik"""),
 ("secfn", """SELECT max(p.person), max(h.issuer), h.cik::text, 'named in SEC filing footnote: ' || coalesce(max(p.role), 'control person') || ' of ' || max(h.name_raw) role,
      NULL, NULL, NULL, NULL::int, extract(year from min(h.filed))::int, extract(year from max(h.filed))::int, NULL::numeric, p.person_norm, 2
      FROM sellers.footnote_people p JOIN sellers.holders h ON h.id = p.holder_id GROUP BY p.person_norm, h.cik, h.name_norm"""),
 ("secins", """SELECT max(s.owner_name), NULL, NULL, 'SEC insider (' || coalesce(max(s.title), max(s.relationship), 'owner') || ')' role, max(s.state), max(s.city),
      NULL, NULL::int, NULL::int, NULL::int, NULL::numeric, s.owner_cik, 2
      FROM sec_insider_owners s WHERE s.owner_cik IS NOT NULL GROUP BY s.owner_cik"""),
 ("formd", """SELECT p.name, f.issuer_name org, f.cik org_key, 'Form D: ' || coalesce(p.relationships,'related person') role, p.state, p.city,
      """ + ADDR.format(s="f.street", z="f.zip") + """, NULL::int, extract(year from f.filing_date)::int, NULL::int, f.offering_amount::numeric,
      p.accession||'|'||p.seq, 2
      FROM sec_formd_people p JOIN sec_formd f ON f.accession = p.accession"""),
 ("advown", """SELECT o.name, coalesce(f.business_name, f.legal_name) org, o.crd org_key, 'adviser owner: ' || coalesce(o.title,'owner') role, f.state, f.city,
      """ + ADDR.format(s="f.street", z="f.postal") + """, NULL::int, o.year, o.year, NULL::numeric, o.crd||'|'||o.owner_id, 2
      FROM adv_owners o LEFT JOIN adv_filings f ON f.filing_id = o.filing_id WHERE o.entity_kind = 'I'"""),
 ("uktrustee", """SELECT t.name, NULL, t.organisation_number::text org_key, 'UK charity trustee' role, 'GB', NULL, NULL, NULL::int,
      extract(year from t.appointed)::int, NULL::int, NULL::numeric, t.trustee_id::text, 1
      FROM uk.trustee t WHERE coalesce(t.kind,'') NOT ILIKE '%organi%'"""),
 ("epost", """SELECT e.officer_name, e.legal_name, e.ein, 'officer on the 990-N postcard' role, e.officer_state, e.officer_city, NULL, NULL::int,
      min(e.tax_year)::int, max(e.tax_year)::int, NULL::numeric, e.ein, 1
      FROM irs_epostcard e WHERE e.officer_name IS NOT NULL GROUP BY e.officer_name, e.legal_name, e.ein, e.officer_state, e.officer_city"""),
 ("patinv", """SELECT i.name, i.top_assignee, i.top_assignee_id, 'patent inventor (' || i.n_patents || ' patents)' role, i.states[1], i.places, NULL,
      NULL::int, extract(year from i.first_grant)::int, extract(year from i.last_grant)::int, NULL::numeric, i.inventor_id, least(i.n_patents, 9)
      FROM pat_inventor_people i"""),
 ("ukoff", """SELECT o.name, c.name org, o.company_number org_key, 'UK company ' || coalesce(o.role,'officer') || coalesce(' (' || o.occupation || ')','') role,
      o.residence, o.addr_area, lower(regexp_replace(coalesce(c.address1,''),'[^A-Za-z0-9]','','g')) || '|' || coalesce(c.postcode,''),
      (o.birth_year*100 + coalesce(o.birth_month,0))::int, extract(year from o.appointed_on)::int, extract(year from o.resigned_on)::int, NULL::numeric,
      o.officer_id, CASE WHEN o.resigned_on IS NULL THEN 2 ELSE 1 END
      FROM uk_companies.officer o LEFT JOIN uk_companies.company c ON c.company_number = o.company_number WHERE NOT coalesce(o.corporate,false)"""),
 ("ukpsc", """SELECT p.name, c.name org, p.company_number org_key, 'UK person with significant control' role, p.country_of_residence, p.addr_locality,
      lower(regexp_replace(coalesce(c.address1,''),'[^A-Za-z0-9]','','g')) || '|' || coalesce(p.addr_postcode, c.postcode,''),
      (p.birth_year*100 + coalesce(p.birth_month,0))::int, extract(year from p.notified_on)::int, extract(year from p.ceased_on)::int, NULL::numeric,
      p.psc_id, CASE WHEN p.ceased_on IS NULL THEN 2 ELSE 1 END
      FROM uk_companies.psc p LEFT JOIN uk_companies.company c ON c.company_number = p.company_number WHERE p.kind = 'individual'"""),
 ("awards", """SELECT r.recipient_name, NULL, NULL, 'received a federal ' || r.kind || ' award' role, r.state, r.city, NULL, NULL::int,
      min(r.fiscal_year)::int, max(r.fiscal_year)::int, sum(r.total)::numeric, r.zip5||'|'||r.recipient_name, 1
      FROM usa_recipient_totals r WHERE NOT coalesce(r.nonprofit,false) AND r.recipient_ein IS NULL
        AND r.recipient_name !~* '""" + ORG_WORDS + """' AND r.recipient_name ~ '^[A-Za-z][A-Za-z.''-]* ([A-Za-z.''-]+ )?[A-Za-z.''-]+$'
      GROUP BY r.recipient_name, r.state, r.city, r.zip5, r.kind"""),
 ("agent", """SELECT e.agent_name, e.name org, e.state||':'||e.entity_id org_key, 'registered agent' role, e.addr_state, e.city,
      """ + ADDR.format(s="e.street", z="e.zip") + """, NULL::int, extract(year from e.formed)::int, NULL::int, NULL::numeric, e.state||'|'||e.entity_id,
      CASE WHEN e.status ILIKE 'act%' THEN 2 ELSE 1 END
      FROM biz_entities e WHERE e.agent_name IS NOT NULL AND e.agent_name !~* '""" + ORG_WORDS + """'
        AND e.agent_name ~ '^[A-Za-z][A-Za-z.''-]* ([A-Za-z.''-]+ )?[A-Za-z.''-]+$'"""),
 ("payroll", """SELECT max(p.person_name), p.label, p.state||':'||p.label org_key, coalesce(max(p.title),'public employee') role, p.state, NULL, NULL,
      NULL::int, min(p.fiscal_year)::int, max(p.fiscal_year)::int, max(p.total_pay), p.state||'|'||p.label||'|'||p.name_norm, 1
      FROM payroll_person_years p WHERE NOT coalesce(p.withheld,false) AND p.name_norm IS NOT NULL GROUP BY p.state, p.label, p.name_norm"""),
 ("sos", """SELECT p.name, e.name org, p.state||':'||p.entity_id org_key, 'state registration: ' || coalesce(p.role,'officer') role, p.state, e.city,
      """ + ADDR.format(s="e.street", z="e.zip") + """, NULL::int, extract(year from e.formed)::int, NULL::int, NULL::numeric, p.state||'|'||p.entity_id,
      CASE WHEN e.status ILIKE 'act%' THEN 2 ELSE 1 END
      FROM biz_people p LEFT JOIN biz_entities e ON e.state = p.state AND e.entity_id = p.entity_id WHERE NOT coalesce(p.is_entity,false)"""),
 ("aklic", """SELECT o.name, CASE WHEN l.name_core = ANY(l.owner_cores) THEN NULL ELSE l.name END org, 'AK:'||l.entity_id org_key,
      'Alaska ' || CASE WHEN l.kind = 'business' THEN 'business license owner' ELSE coalesce(l.type, l.program) || ' license (' || coalesce(l.status, '') || ')' END role,
      l.state, l.city, NULL, NULL::int, extract(year from l.issued)::int, NULL::int, NULL::numeric, l.kind||':'||l.num, CASE WHEN l.status = 'Active' THEN 2 ELSE 1 END
      FROM alaska.licenses l, unnest(l.owners) AS o(name) WHERE o.name !~* '""" + ORG_WORDS + """' AND o.name ~ '^[A-Za-z][A-Za-z.''-]*( [A-Za-z.''-]+){1,4}$'"""),
 ("tm", """SELECT t.name, NULL, t.owner_key org_key, 'trademark owner' role, t.state, t.city, NULL, NULL::int, extract(year from t.src_date)::int, NULL::int,
      NULL::numeric, t.serial_no, 1
      FROM tm_owners t WHERE t.owner_type IN ('10','11') AND t.name ~ '^[A-Za-z][A-Za-z.'', -]+$'"""),
 ("usaoff", """SELECT trim(regexp_replace(o.name, '\\s+', ' ', 'g')), NULL, NULL, 'one of the five highest-paid officers of a federal award recipient' role,
      NULL, NULL, NULL, NULL::int, o.fiscal_year::int, NULL::int, o.amount, o.award_key||'|'||o.n, 1
      FROM usa_officers o"""),
]

CREATE = """
CREATE TABLE IF NOT EXISTS person_index (
  id bigserial, src text NOT NULL, ref text, name text NOT NULL, first text, last text, mid text, sk text NOT NULL,
  org text, org_key text, role text, state text, city text, addr_key text, birth int, y1 int, y2 int,
  amount numeric, rank smallint);
CREATE TABLE IF NOT EXISTS person_index_sources (src text PRIMARY KEY, n bigint, seconds int, built timestamptz DEFAULT now());
"""
INDEXES = ["CREATE INDEX IF NOT EXISTS person_index_sk ON person_index (sk, first)",
           "CREATE UNIQUE INDEX IF NOT EXISTS person_index_id ON person_index (id)",
           "CREATE INDEX IF NOT EXISTS person_index_org ON person_index (org_key) WHERE org_key IS NOT NULL",
           "CREATE INDEX IF NOT EXISTS person_index_addr ON person_index (addr_key) WHERE addr_key IS NOT NULL AND addr_key <> '|'"]


def insert_sql(src: str, select: str) -> str:
    return f"""INSERT INTO person_index (src, ref, name, first, last, mid, sk, org, org_key, role, state, city, addr_key, birth, y1, y2, amount, rank)
      SELECT '{src}', s.ref, s.name, p[1], p[2], p[3], pk_skey(p[2]), s.org, s.org_key, s.role, s.state, s.city, nullif(s.addr_key, '|'), s.birth, s.y1, s.y2, s.amount, s.rank
      FROM ({select}) AS s(name, org, org_key, role, state, city, addr_key, birth, y1, y2, amount, ref, rank),
      LATERAL (SELECT pk_parts(s.name) AS p) x
      WHERE s.name IS NOT NULL AND length(p[2]) >= 2 AND length(p[1]) >= 1"""


def build(only: list[str] | None = None, status=print, refresh: bool = False) -> None:
    """Load every source not yet built. refresh=True rebuilds all of them (each one atomically), for the weekly run."""
    with psycopg.connect(os.environ["DATABASE_URL"].replace("+psycopg", ""), autocommit=True) as c:
        c.execute("SET statement_timeout = 0")
        c.execute("SET maintenance_work_mem = '1GB'")
        c.execute(CREATE)
        for stmt in INDEXES[:1]:
            c.execute(stmt)
        done = set() if refresh else {r[0] for r in c.execute("SELECT src FROM person_index_sources")}
        for src, select in SOURCES:
            if (only and src not in only) or src in done:
                continue
            t0 = time.time()
            status(f"{src}: loading")
            try:
                with c.transaction():       # readers see the old rows of this source until the new ones are all in
                    c.execute(f"DELETE FROM person_index WHERE src = '{src}'")
                    n = c.execute(insert_sql(src, select)).rowcount
                    c.execute("INSERT INTO person_index_sources (src, n, seconds) VALUES (%s,%s,%s) ON CONFLICT (src) DO UPDATE "
                              "SET n = EXCLUDED.n, seconds = EXCLUDED.seconds, built = now()", (src, n, int(time.time() - t0)))
            except Exception as e:  # noqa: BLE001
                status(f"{src}: FAILED {type(e).__name__}: {str(e)[:300]}")
                continue
            status(f"{src}: {n:,} rows in {int(time.time() - t0)}s")
        for stmt in INDEXES[1:]:
            status(stmt[:60]); c.execute(stmt)
        c.execute("ANALYZE person_index")
        failed = [s for s, _ in SOURCES if s not in {r[0] for r in c.execute("SELECT src FROM person_index_sources")}]
        if not failed:
            c.execute("INSERT INTO person_index_sources (src, n, seconds) VALUES ('_complete', 0, 0) ON CONFLICT (src) DO UPDATE SET built = now()")
        status("DONE" + (f" (missing: {', '.join(failed)})" if failed else ""))


if __name__ == "__main__":
    args = sys.argv[1:]
    say = lambda m: print(time.strftime("%H:%M:%S"), m, flush=True)  # noqa: E731
    if args and args[0] == "build":
        build(args[1:] or None, status=say)
    elif args and args[0] == "refresh":          # weekly: rebuild every source, each in one transaction
        build(args[1:] or None, status=say, refresh=True)
