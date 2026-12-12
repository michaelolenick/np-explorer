"""Sitemap kinds: organizations (990s) and their sub-pages, people, filings, vendors, the day's finds."""

from __future__ import annotations

from app import slugs
from loader.smkind import Kind

FILED = "SELECT max(filed_date) FROM filings WHERE filed_date <= current_date"
NOT_SUPPRESSED = """id NOT IN (SELECT person_id FROM suppressed_people WHERE active AND person_id IS NOT NULL)
                    AND name_norm NOT IN (SELECT name_norm FROM suppressed_people WHERE active)"""


def _org(r):
    return slugs.canonical("org", r[0], r[1])


KINDS = [
    Kind("org", """SELECT o.ein, o.name, o.ein AS xkey,
                          (SELECT max(f.filed_date) FROM filings f WHERE f.ein = o.ein AND f.filed_date <= current_date) AS moddate,
                          o.ein AS sk
                   FROM organizations o WHERE o.latest_filing_year IS NOT NULL""",
         _org, xkind="org", fallback=FILED),
    Kind("person", f"""SELECT id, display_name, id::text AS xkey, NULL::date AS moddate, id AS sk FROM person_clusters
                       WHERE NOT is_institution AND {NOT_SUPPRESSED}""",
         lambda r: slugs.canonical("person", r[0], r[1]), xkind="person", fallback=FILED),
    # A vendor page shows every row with that name; the page's canonical id is the lowest id of the vendor_key group.
    Kind("contractor", """SELECT DISTINCT ON (vendor_key) id, name_raw, NULL::text AS xkey, NULL::date AS moddate, vendor_key AS sk
                          FROM contractors WHERE vendor_key IS NOT NULL AND name_norm <> '' ORDER BY vendor_key, id""",
         lambda r: slugs.canonical("contractor", r[0], r[1]), fallback=FILED),
    Kind("filing", "SELECT id, NULL::text AS xkey, filed_date AS moddate, id AS sk FROM filings",
         lambda r: f"/filing/{r[0]}", fallback=FILED),
    Kind("grants", """SELECT g.ein, g.tax_year, g.ein AS xkey, NULL::date AS moddate, g.ein || '/' || g.tax_year AS sk
                      FROM (SELECT ein, tax_year FROM grants WHERE tax_year IS NOT NULL GROUP BY ein, tax_year) g
                      JOIN organizations o ON o.ein = g.ein""",
         lambda r: f"/org/{r[0]}/grants/{r[1]}", xkind="org", fallback=FILED, requires=("grants",)),
    Kind("funders", """SELECT f.ein, f.ein AS xkey, NULL::date AS moddate, f.ein AS sk
                       FROM (SELECT DISTINCT recipient_ein AS ein FROM org_funders) f JOIN organizations o ON o.ein = f.ein""",
         lambda r: f"/org/{r[0]}/funders", xkind="org", fallback=FILED, requires=("org_funders",)),
    Kind("similar", """SELECT p.ein, p.ein AS xkey, NULL::date AS moddate, p.ein AS sk FROM org_profile p
                       JOIN organizations o ON o.ein = p.ein WHERE p.ntee_code IS NOT NULL""",
         lambda r: f"/org/{r[0]}/similar", xkind="org", fallback=FILED, requires=("org_profile",)),
    Kind("funders-like", """SELECT p.ein, p.ein AS xkey, NULL::date AS moddate, p.ein AS sk FROM org_profile p
                            JOIN organizations o ON o.ein = p.ein WHERE p.ntee_code IS NOT NULL""",
         lambda r: f"/org/{r[0]}/funders-like", xkind="org", fallback=FILED, requires=("org_profile",)),
    Kind("today", "SELECT DISTINCT pool, NULL::text AS xkey, pool AS moddate, pool AS sk FROM home_ideas WHERE pool IS NOT NULL",
         lambda r: f"/today/{r[0].isoformat()}", requires=("home_ideas",)),
]
STATIC: list[str] = []
