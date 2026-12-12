"""Sitemap kinds, group C: patents, trademarks, UK charities/companies/officers, census, school districts, colleges,
payroll sources, category pages, insights, brain items.

Every kind lists the final canonical URL of each indexable record page and leaves out people on the suppression list
(suppressed_people / privacy_suppressions): a regex built once per query from those tables is tested against the names
the page shows (inventors, trademark owners, trustees, officers). `who/person` pages are not listed: one page per
person_index row would be 140 million near-duplicate URLs (the /person pages cover the 990 people); `/deep/q/{id}`
pages are private to their owner and redirect everybody else, so they are not listed either.
"""

from __future__ import annotations

from app import slugs
from loader.smkind import Kind

# A regex (one scalar subquery, computed once per statement) that matches a lower-cased name when it holds every word
# (2+ letters) of any suppressed name, in any order: "rufo, christopher" and "Christopher J. Rufo" both match.
RX = r"""(SELECT coalesce(string_agg(p, '|'), '\mzzqqnomatchzz\M') FROM (
           SELECT '^' || (SELECT string_agg('(?=.*\m' || t || '\M)', '') FROM regexp_split_to_table(lower(n), '[^a-z]+') t
                          WHERE length(t) > 1) AS p
           FROM (SELECT name_norm AS n FROM suppressed_people WHERE active
                 UNION SELECT value FROM privacy_suppressions WHERE kind = 'name' AND value !~ '<') s) q
         WHERE p IS NOT NULL AND p <> '^')"""


def _p(fmt):
    return lambda r: fmt.format(r[0])


KINDS = [
    # ---------------------------------------------------------------------------------------------- patents
    Kind("patent", f"""SELECT p.patent_id, NULL::text AS xkey, p.granted AS moddate, p.patent_id AS sk FROM pat_patents p
                       WHERE p.patent_id IS NOT NULL
                         AND p.patent_id NOT IN (SELECT i.patent_id FROM pat_inventors i
                                                 WHERE lower(coalesce(i.first_name, '') || ' ' || coalesce(i.last_name, '')) ~ {RX})""",
         _p("/patent/{}"), requires=("pat_patents", "pat_inventors"), fallback="SELECT max(src_date) FROM pat_patents"),
    Kind("inventor", f"""SELECT inventor_id, inventor_id AS xkey, last_grant AS moddate, inventor_id AS sk FROM pat_inventor_people
                         WHERE inventor_id IS NOT NULL AND length(inventor_id) <= 64
                           AND lower(coalesce(name_norm, name, '')) !~ {RX} AND lower(coalesce(name, '')) !~ {RX}""",
         _p("/inventor/{}"), requires=("pat_inventor_people",), xkind="pat_inventor",
         fallback="SELECT max(src_date) FROM pat_inventor_people"),
    Kind("patent-assignee", f"""SELECT assignee_id, assignee_id AS xkey, last_grant AS moddate, assignee_id AS sk FROM pat_assignee_orgs
                                WHERE assignee_id IS NOT NULL AND length(assignee_id) <= 64
                                  AND NOT (coalesce(is_person, false) AND lower(coalesce(name, '')) ~ {RX})""",
         _p("/patents/assignee/{}"), requires=("pat_assignee_orgs",), xkind="pat_assignee",
         fallback="SELECT max(src_date) FROM pat_assignee_orgs"),
    # ---------------------------------------------------------------------------------------------- trademarks
    Kind("trademark", f"""SELECT m.serial_no, NULL::text AS xkey, m.filing_date AS moddate, m.serial_no AS sk FROM tm_marks m
                          WHERE m.serial_no ~ '^[0-9]{{8}}$'
                            AND m.serial_no NOT IN (SELECT o.serial_no FROM tm_owners o WHERE lower(coalesce(o.name, '')) ~ {RX})""",
         _p("/trademark/{}"), requires=("tm_marks", "tm_owners"), fallback="SELECT max(src_date) FROM tm_marks"),
    Kind("trademark-owner", f"""SELECT owner_key, owner_key AS xkey, last_filed AS moddate, owner_key AS sk FROM tm_owner_orgs
                                WHERE owner_key ~ '^[0-9a-f]{{12}}$' AND lower(coalesce(name, '')) !~ {RX}""",
         _p("/trademarks/owner/{}"), requires=("tm_owner_orgs",), xkind="tm_owner",
         fallback="SELECT max(src_date) FROM tm_owner_orgs"),
    # ---------------------------------------------------------------------------------------------- UK
    Kind("uk-charity", f"""SELECT c.reg_number, c.reg_number::text AS xkey, coalesce(c.fin_end, c.registered) AS moddate, c.reg_number AS sk
                           FROM uk.charity_main c WHERE c.reg_number < 100000000
                             AND c.reg_number NOT IN (SELECT t.reg_number FROM uk.trustee t
                                                      WHERE t.reg_number IS NOT NULL AND lower(coalesce(t.name, '')) ~ {RX})""",
         _p("/uk/charity/{}"), requires=("uk.charity_main", "uk.trustee"), xkind="uk_charity", fallback="2026-11-14"),
    Kind("uk-trustee", f"""SELECT t.trustee_id, t.trustee_id::text AS xkey, max(t.appointed) AS moddate, t.trustee_id AS sk
                           FROM uk.trustee t JOIN uk.charity_main c ON c.reg_number = t.reg_number
                           WHERE t.trustee_id IS NOT NULL GROUP BY t.trustee_id
                           HAVING NOT bool_or(lower(coalesce(t.name, '')) ~ {RX})""",
         _p("/uk/trustee/{}"), requires=("uk.trustee", "uk.charity_main"), xkind="uk_trustee", fallback="2026-11-14"),
    Kind("uk-company", f"""SELECT c.company_number, c.company_number AS xkey, coalesce(c.accounts_last, c.incorporated) AS moddate,
                                  c.company_number AS sk
                           FROM uk_companies.company c
                           WHERE c.company_number ~ '^[A-Z]{{0,2}}[0-9]+$' AND length(c.company_number) = 8
                             AND c.company_number NOT IN (SELECT o.company_number FROM uk_companies.officer o
                                                          WHERE lower(coalesce(o.name, '')) ~ {RX})""",
         _p("/uk/company/{}"), requires=("uk_companies.company", "uk_companies.officer"), xkind="uk_company", fallback="2026-11-14"),
    Kind("uk-officer", f"""SELECT o.officer_id, o.officer_id AS xkey, max(coalesce(o.resigned_on, o.appointed_on)) AS moddate, o.officer_id AS sk
                           FROM uk_companies.officer o
                           WHERE o.officer_id ~ '^[A-Za-z0-9_-]{{8,64}}$' GROUP BY o.officer_id
                           HAVING NOT bool_or(lower(coalesce(o.name, '')) ~ {RX})""",
         _p("/uk/officer/{}"), requires=("uk_companies.officer",), xkind="uk_officer", fallback="2026-11-14"),
    # ---------------------------------------------------------------------------------------------- census
    Kind("census-state", """SELECT lower(stusab), NULL::text AS xkey, NULL::date AS moddate, lower(stusab) AS sk FROM census_area
                            WHERE level = 'state' AND stusab ~ '^[A-Z]{2}$'""",
         _p("/census/{}"), requires=("census_area",), fallback="SELECT max(updated)::date FROM census_area"),
    Kind("census-county", """SELECT lower(stusab), slug, NULL::text AS xkey, NULL::date AS moddate, lower(stusab) || '/' || slug AS sk
                             FROM census_area WHERE level = 'county' AND stusab ~ '^[A-Z]{2}$' AND slug ~ '^[a-z0-9-]{1,90}$'
                               AND slug NOT IN ('place', 'map')""",
         lambda r: f"/census/{r[0]}/{r[1]}", requires=("census_area",), fallback="SELECT max(updated)::date FROM census_area"),
    Kind("census-place", """SELECT lower(stusab), slug, NULL::text AS xkey, NULL::date AS moddate, lower(stusab) || '/' || slug AS sk
                            FROM census_area WHERE level = 'place' AND stusab ~ '^[A-Z]{2}$' AND slug ~ '^[a-z0-9-]{1,90}$'""",
         lambda r: f"/census/{r[0]}/place/{r[1]}", requires=("census_area",), fallback="SELECT max(updated)::date FROM census_area"),
    Kind("census-tract", """SELECT geoid, NULL::text AS xkey, NULL::date AS moddate, geoid AS sk FROM census_area
                            WHERE level = 'tract' AND geoid ~ '^[0-9]{11}$'""",
         _p("/census/tract/{}"), requires=("census_area",), fallback="SELECT max(updated)::date FROM census_area"),
    # ---------------------------------------------------------------------------------------------- schools
    Kind("district", """SELECT leaid, NULL::text AS xkey, NULL::date AS moddate, leaid AS sk FROM k12.directory
                        WHERE leaid ~ '^[0-9]{7}$'""",
         _p("/district/{}"), requires=("k12.directory",)),
    Kind("districts-state", """SELECT lower(state_location), NULL::text AS xkey, NULL::date AS moddate, state_location AS sk
                               FROM k12.directory WHERE state_location ~ '^[A-Za-z]{2}$' GROUP BY state_location""",
         _p("/districts/{}"), requires=("k12.directory",)),
    Kind("institution", """SELECT unitid, name, unitid::text AS xkey, NULL::date AS moddate, unitid AS sk FROM colleges""",
         lambda r: slugs.canonical("institution", r[0], r[1]), requires=("colleges",), xkind="college"),
    Kind("institution-payroll", """SELECT y.unitid, y.unitid::text AS xkey, NULL::date AS moddate, y.unitid AS sk
                                   FROM (SELECT DISTINCT unitid FROM college_payroll_years) y JOIN colleges c ON c.unitid = y.unitid""",
         _p("/institution/{}/payroll"), requires=("colleges", "college_payroll_years"), xkind="college"),
    Kind("pay", """SELECT source_key, NULL::text AS xkey, NULL::date AS moddate, source_key AS sk FROM payroll_sources
                   WHERE source_key ~ '^gov_[a-z_]{2,30}$'""",
         _p("/pay/{}"), requires=("payroll_sources",)),
    # ---------------------------------------------------------------------------------------------- categories etc.
    Kind("category-broad", """SELECT code, NULL::text AS xkey, NULL::date AS moddate, code AS sk FROM ntee_counts
                              WHERE view = 'ntee' AND level = 'broad' AND code ~ '^(I|II|III|IV|V|VI|VII|VIII|IX|X)$'""",
         _p("/categories/broad/{}"), requires=("ntee_counts",), fallback="2026-11-08"),
    Kind("category-ntee", """SELECT code, NULL::text AS xkey, NULL::date AS moddate, code AS sk FROM ntee_counts
                             WHERE view = 'ntee' AND level IN ('major', 'code') AND code ~ '^[A-Za-z][0-9A-Za-z]{0,2}$'""",
         _p("/categories/ntee/{}"), requires=("ntee_counts",), fallback="2026-11-08"),
    Kind("category-furp", """SELECT replace(code, ':', '/'), NULL::text AS xkey, NULL::date AS moddate, code AS sk FROM ntee_counts
                             WHERE view = 'furp' AND level IN ('topic', 'sense') AND code ~ '^[a-z_]{1,40}(:[a-z_]{1,40})?$'""",
         _p("/categories/furp/{}"), requires=("ntee_counts",), fallback="2026-11-08"),
    Kind("insight", """SELECT slug, NULL::text AS xkey, ran::date AS moddate, slug AS sk FROM insight_runs
                       WHERE ok AND slug ~ '^[A-Za-z0-9_-]+$'""",
         _p("/insight/{}"), requires=("insight_runs",)),
    Kind("brain", """SELECT id, NULL::text AS xkey, updated_at::date AS moddate, id AS sk FROM brain_items
                     WHERE removed_at IS NULL AND visibility = 'public' AND review_status = 'approved'""",
         _p("/brain/{}"), requires=("brain_items",)),
]
STATIC: list[str] = []
