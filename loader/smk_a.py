"""Sitemap kinds, group A: SEC corporate pages (Form D, insiders, advisers, funds), IPOs and S-1s, selling stockholders,
student-loan ABS, federal-spending recipients, Open Payments, Form 5500, and the Form D category pages.

Every SQL here returns only pages that answer 200 with no redirect and no noindex (see loader/smkind.py). Names of
people are checked against the suppression list (app/suppress.py tables suppressed_people and privacy_suppressions),
in SQL where the table has a normalized name and again in path() on the displayed name."""

from __future__ import annotations

from urllib.parse import quote

from app import slugs
from loader.smkind import Kind

# ---------------------------------------------------------------- suppression

# normalized names that must not be listed: suppressed_people.name_norm plus the 'name' values of privacy_suppressions
SUPP_SQL = ("(SELECT name_norm FROM suppressed_people WHERE active "
            "UNION SELECT btrim(regexp_replace(lower(value), '[^a-z0-9]+', ' ', 'g')) FROM privacy_suppressions WHERE kind = 'name')")
SUPP_IDS = "(SELECT person_id FROM suppressed_people WHERE active AND person_id IS NOT NULL)"

_supp: set | None = None


def _load_supp() -> set:
    global _supp
    if _supp is None:
        from app.names import normalize_name
        from loader import db
        out: set = set()
        try:
            with db.connect() as conn:
                for (n,) in conn.execute("SELECT name FROM suppressed_people WHERE active").fetchall():
                    out.add(normalize_name(n))
                for (n,) in conn.execute("SELECT name_norm FROM suppressed_people WHERE active").fetchall():
                    out.add(n)
                for (v,) in conn.execute("SELECT value FROM privacy_suppressions WHERE kind = 'name'").fetchall():
                    out.add(normalize_name(v))
        except Exception:  # noqa: BLE001 - tables missing: nothing suppressed
            pass
        _supp = {x for x in out if x}
    return _supp


def suppressed(name) -> bool:
    """True when this displayed name (any order, e.g. "READ, MATTHEW D") is on the suppression list."""
    if not name:
        return False
    from app.names import normalize_name
    return normalize_name(name) in _load_supp()


def _slug_path(prefix):
    return lambda r: f"{prefix}{slugs.slug(r[1])}-{r[0]}"


def _person_slug_path(prefix):
    return lambda r: None if suppressed(r[1]) else f"{prefix}{slugs.slug(r[1])}-{r[0]}"


# ---------------------------------------------------------------- SEC: companies, insiders, Form D

# Companies: every issuer with insider filings (a ten-digit CIK, as the page looks it up), plus companies that have only
# executive-pay or buyback data (the page exists for those too). The name is the one the page uses for its slug.
COMPANY_SQL = """
SELECT cik,
       coalesce(nullif(name, ''),
                (SELECT e.entity_name FROM sec_exec_pay e WHERE e.cik = a.cik ORDER BY e.period_end DESC LIMIT 1),
                (SELECT s.name FROM sec_fin_subs s WHERE s.cik = a.cik ORDER BY s.filed DESC LIMIT 1)) AS name,
       cik AS xkey, d AS moddate, lpad(cik, 12, '0') AS sk FROM (
  SELECT DISTINCT ON (ltrim(issuer_cik, '0')) ltrim(issuer_cik, '0') AS cik, issuer_name AS name, filing_date AS d
  FROM sec_insider_filings WHERE issuer_cik ~ '^[0-9]{10}$' AND issuer_cik <> '0000000000'
  ORDER BY ltrim(issuer_cik, '0'), filing_date DESC NULLS LAST, (nullif(issuer_name, '') IS NULL), accession DESC) a
UNION ALL
SELECT p.cik, p.name, p.cik, p.d, lpad(p.cik, 12, '0') FROM (
  SELECT DISTINCT ON (e.cik) e.cik, e.entity_name AS name, e.period_end AS d FROM sec_exec_pay e
  WHERE e.cik ~ '^[1-9][0-9]*$' AND NOT EXISTS (SELECT 1 FROM sec_insider_filings f WHERE f.issuer_cik = lpad(e.cik, 10, '0'))
  ORDER BY e.cik, e.period_end DESC) p
UNION ALL
SELECT b.cik, (SELECT s.name FROM sec_fin_subs s WHERE s.cik = b.cik ORDER BY s.filed DESC LIMIT 1), b.cik, b.d, lpad(b.cik, 12, '0') FROM (
  SELECT cik, max(period_end) AS d FROM sec_buybacks WHERE qtrs IN (1, 4) AND cik ~ '^[1-9][0-9]*$' GROUP BY cik) b
  WHERE NOT EXISTS (SELECT 1 FROM sec_insider_filings f WHERE f.issuer_cik = lpad(b.cik, 10, '0'))
    AND NOT EXISTS (SELECT 1 FROM sec_exec_pay e WHERE e.cik = b.cik)
"""

INSIDER_SQL = f"""
SELECT cik, name, cik AS xkey, d AS moddate, lpad(cik, 12, '0') AS sk FROM (
  SELECT DISTINCT ON (o.owner_cik) ltrim(o.owner_cik, '0') AS cik, o.owner_name AS name, f.filing_date AS d, o.name_norm
  FROM sec_insider_owners o JOIN sec_insider_filings f ON f.accession = o.accession
  WHERE o.owner_cik ~ '^[0-9]{{10}}$' AND o.owner_cik <> '0000000000'
  ORDER BY o.owner_cik, f.filing_date DESC NULLS LAST, f.accession DESC) x
WHERE coalesce(name_norm, '') NOT IN {SUPP_SQL}
"""

FORMD_SQL = f"""
SELECT accession, issuer_name, cik AS xkey, filing_date AS moddate, accession AS sk FROM sec_formd
WHERE accession ~ '^[0-9]{{10}}-[0-9]{{2}}-[0-9]{{6}}$'
  AND lower(regexp_replace(coalesce(issuer_name, ''), '[^A-Za-z0-9]+', ' ', 'g')) NOT IN {SUPP_SQL}
"""

ENTITY_SQL = """
SELECT id, name, id::text AS xkey, last_date AS moddate, lpad(id::text, 12, '0') AS sk FROM sec_formd_parties WHERE kind = 'entity'
"""

FUND_PERSON_SQL = f"""
SELECT id, name, id::text AS xkey, last_date AS moddate, lpad(id::text, 12, '0') AS sk FROM sec_formd_parties
WHERE kind = 'person' AND coalesce(name_norm, '') NOT IN {SUPP_SQL}
  AND coalesce(cluster_id, 0) NOT IN {SUPP_IDS}
"""

# A person on Form ADV with a Form D page redirects to it (formd_party_id): those are not listed here.
ADVISER_PERSON_SQL = f"""
SELECT id, name, id::text AS xkey, make_date(last_year, 12, 31) AS moddate, lpad(id::text, 12, '0') AS sk FROM adv_people
WHERE formd_party_id IS NULL AND coalesce(name_norm, '') NOT IN {SUPP_SQL}
  AND coalesce(cluster_id, 0) NOT IN {SUPP_IDS}
"""

# Private funds on Form ADV (the page needs at least one report with a year).
FUND_SQL = """
SELECT fund_id, NULL::text AS xkey, make_date(max(year), 12, 31) AS moddate, fund_id AS sk FROM adv_funds
WHERE fund_id ~ '^805-[0-9]{6,12}$' AND year IS NOT NULL GROUP BY fund_id
"""

# ---------------------------------------------------------------- IPOs and S-1s

IPO_SQL = """
SELECT cik, name, cik AS xkey, last_filed AS moddate, lpad(cik, 12, '0') AS sk FROM ipo_companies
WHERE cik ~ '^[0-9]{1,10}$'
"""


def _ipo_path(r):
    s = slugs.slug(r[1]) if r[1] else ""
    return f"/ipos/{s}-{int(r[0])}" if s else f"/ipos/{int(r[0])}"


# the page looks the key up with dashes turned into spaces, so only keys of plain words round-trip
UNDERWRITER_SQL = """
SELECT name_key, name_key AS xkey, last AS moddate, name_key AS sk FROM ipo_underwriters
WHERE name_key ~ '^[a-z0-9]+( [a-z0-9]+)*$' AND length(name_key) <= 200
"""

_PID = "coalesce(p.pid, regexp_replace(p.name_key, '[^a-z]+', '-', 'g') || '-1')"
IPO_PERSON_SQL = f"""
SELECT pid, name, NULL::text AS xkey, mx AS moddate, pid AS sk FROM (
  SELECT {_PID} AS pid, (array_agg(p.name ORDER BY length(p.name) DESC))[1] AS name, max(p.loaded)::date AS mx,
         bool_or(p.name_key IN {SUPP_SQL}) AS gone
  FROM s1_people p JOIN ipo_companies co USING (cik) GROUP BY 1) x
WHERE NOT gone AND pid ~ '^[a-z]+(-[a-z]+)*-[0-9]{{1,3}}$'
"""

_HK = "regexp_replace(lower(e.name_key), '[^a-z0-9]+', '-', 'g')"
IPO_HOLDER_SQL = f"""
SELECT k, name, NULL::text AS xkey, mx AS moddate, k AS sk FROM (
  SELECT {_HK} AS k, (array_agg(e.name ORDER BY length(e.name) DESC))[1] AS name, max(e.loaded)::date AS mx,
         bool_or(e.name_key IN {SUPP_SQL}) AS gone
  FROM s1_entities e JOIN ipo_companies co USING (cik) GROUP BY 1) x
WHERE NOT gone AND k ~ '^[a-z0-9]([a-z0-9-]*[a-z0-9])?$' AND length(k) BETWEEN 2 AND 120
"""

# S-1 strategic profiles: only companies whose profile is already read and stored, so a crawler never starts a build.
S1_SQL = """
SELECT cik, cik AS xkey, max(filed) AS moddate, lpad(cik, 12, '0') AS sk FROM s1_profile
WHERE version = 8 AND cik ~ '^[1-9][0-9]*$' GROUP BY cik
"""

# ---------------------------------------------------------------- selling stockholders

SELLERS_ISSUER_SQL = """
SELECT cik, cik::text AS xkey, max(filed) AS moddate, lpad(cik::text, 12, '0') AS sk FROM sellers.holders
WHERE cik IS NOT NULL GROUP BY cik
"""


def _holder_key_path(r):
    return None if suppressed(r[1]) else "/sellers/holder?key=" + quote(r[0], safe="")


# Holders at two or more issuers, computed from the rows (the sellers.frequent view is only refreshed by the loader).
SELLERS_HOLDER_SQL = f"""
SELECT name_norm, name, name_norm AS xkey, last AS moddate, name_norm AS sk FROM (
  SELECT name_norm, max(name_raw) AS name, max(filed) AS last FROM sellers.holders GROUP BY name_norm
  HAVING count(DISTINCT cik) >= 2) f
WHERE name_norm = btrim(regexp_replace(upper(name_norm), '[^A-Z0-9]+', ' ', 'g'))
  AND name_norm <> '' AND lower(name_norm) NOT IN {SUPP_SQL}
"""

# ---------------------------------------------------------------- student-loan ABS

TRUST_SQL = "SELECT cik, name, NULL::text AS xkey, last_report AS moddate, lpad(cik::text, 12, '0') AS sk FROM student_loan_trusts"
SL_ISSUER_SQL = "SELECT slug, slug AS xkey, retrieved_at::date AS moddate, slug AS sk FROM student_loan_parties WHERE slug <> ''"

# ---------------------------------------------------------------- federal spending, Open Payments, Form 5500

RECIPIENT_SQL = f"""
SELECT uei, name, uei AS xkey, NULL::date AS moddate, uei AS sk FROM fed_recipient_names
WHERE uei ~ '^[A-Z0-9]{{12}}$'
  AND lower(btrim(regexp_replace(coalesce(core, ''), '[^a-z0-9]+', ' ', 'g'))) NOT IN {SUPP_SQL}
"""

OP_RECIPIENT_SQL = f"""
SELECT key, name, key AS xkey, make_date(last_year::int, 12, 31) AS moddate, key AS sk FROM op_recipients
WHERE key ~ '^[phn][0-9a-f]{{1,20}}$' AND coalesce(name_norm, '') NOT IN {SUPP_SQL}
"""
OP_COMPANY_SQL = "SELECT id, id::text AS xkey, make_date(last_year::int, 12, 31) AS moddate, id AS sk FROM op_payers"

F5500_PROVIDER_SQL = """
SELECT ein, ein AS xkey, make_date(last_year::int, 12, 31) AS moddate, ein AS sk FROM form5500_provider_totals WHERE ein ~ '^[0-9]{9}$'
"""

FDIC_BANK_SQL = """
SELECT cert, cert::text AS xkey, coalesce(updated, repdte) AS moddate, cert AS sk FROM fdic.institutions
"""

CMS_NH_SQL = """
SELECT ccn, ccn AS xkey, processed AS moddate, ccn AS sk FROM cms.nh_providers
"""

CMS_HOSPITAL_SQL = """
SELECT ccn, ccn AS xkey, NULL::date AS moddate, ccn AS sk FROM cms.hospitals
"""

CMS_COMPANY_SQL = """
SELECT key, key AS xkey, NULL::date AS moddate, key AS sk FROM cms.companies WHERE nursing_homes + hospitals >= 2
"""

# S-1 strategic profiles (app/s1profile.py, indexed since 2026-12-17): only companies whose profile has already been built and stored,
# so a crawler never triggers a read of a filing from EDGAR.
S1_PROFILE_SQL = """
SELECT cik, cik AS xkey, max(filed) AS moddate, cik AS sk FROM s1_profile WHERE NOT (data ? 'error') AND NOT coalesce((data->>'partial')::boolean, false) GROUP BY cik
"""

FDA_CLEARANCE_SQL = """
SELECT k_number, k_number AS xkey, decision_date AS moddate, k_number AS sk FROM fdadevice.clearances
"""

FDA_RECALL_SQL = """
SELECT res_number, res_number AS xkey, coalesce(posted, initiated) AS moddate, res_number AS sk FROM fdadevice.recalls
"""

FDA_FIRM_SQL = """
SELECT key, key AS xkey, greatest(last_clearance, last_recall) AS moddate, key AS sk FROM fdadevice.firms
"""

FDA_CODE_SQL = """
SELECT code, code AS xkey, NULL::date AS moddate, code AS sk FROM fdadevice.product_codes WHERE clearances + recalls > 0
"""

OB_APP_SQL = """
SELECT key, key AS xkey, coalesce(last_exclusivity, first_approval) AS moddate, key AS sk FROM orangebook.applications
"""

OB_PATENT_SQL = """
SELECT patent_no, NULL::text AS xkey, max(submitted) AS moddate, patent_no AS sk FROM orangebook.patents GROUP BY patent_no
"""

OB_COMPANY_SQL = """
SELECT key, key AS xkey, last_patent_expiry AS moddate, key AS sk FROM orangebook.applicants
"""

CT_STUDY_SQL = """
SELECT nct_id, nct_id AS xkey, last_update AS moddate, nct_id AS sk FROM ct.studies
"""

CT_SPONSOR_SQL = """
SELECT key, key AS xkey, last_update AS moddate, key AS sk FROM ct.sponsors
"""

CT_CONDITION_SQL = """
SELECT ckey, NULL::text AS xkey, NULL::date AS moddate, ckey AS sk FROM ct.conditions WHERE studies >= 5
"""

NHTSA_RECALL_SQL = """
SELECT campno, campno AS xkey, received AS moddate, campno AS sk FROM nhtsa.campaigns
"""

NHTSA_INV_SQL = """
SELECT action, action AS xkey, coalesce(closed, opened) AS moddate, action AS sk FROM nhtsa.investigations
"""

NHTSA_MFR_SQL = """
SELECT key, key AS xkey, last_recall AS moddate, key AS sk FROM nhtsa.manufacturers
"""

NHTSA_MODEL_SQL = """
SELECT make, model, NULL::text AS xkey, NULL::date AS moddate, make || '/' || model AS sk FROM nhtsa.models WHERE complaints + recalls >= 3
"""

UCMR_SQL = """
SELECT pwsid, pwsid AS xkey, last_sample AS moddate, pwsid AS sk FROM ucmr.systems
"""

REGS_SQL = """
SELECT id, modified::date AS moddate, id AS sk FROM regs.dockets
"""

REGS_ORG_SQL = """
SELECT norm, norm AS xkey, max(posted) AS moddate, norm AS sk FROM regs.comments WHERE norm IS NOT NULL AND withdrawn IS NOT TRUE GROUP BY 1
"""

AK_LICENSE_SQL = """
SELECT kind, num, kind || ':' || num AS xkey, loaded::date AS moddate, kind || '/' || num AS sk FROM alaska.licenses WHERE kind = 'business' OR is_org
"""

FCC_SQL = """
SELECT ekey, ekey AS xkey, last_grant AS moddate, ekey AS sk FROM fcc.licensees WHERE active > 0 OR licenses >= 3
"""

FCC_LICENSE_SQL = """
SELECT usi::text, NULL::text AS xkey, coalesce(grant_date, expired) AS moddate, usi::text AS sk FROM fcc.licenses WHERE status = 'A'
"""

USASUB_SQL = """
SELECT rkey, rkey AS xkey, last_date AS moddate, rkey AS sk FROM usasub.recipients WHERE total > 0
"""

USASUB_PRIME_SQL = """
SELECT pkey, NULL::text AS xkey, NULL::date AS moddate, pkey AS sk FROM usasub.primes WHERE total > 0 AND subawards >= 2
"""

SBIR_FIRM_SQL = """
SELECT fkey, fkey AS xkey, make_date(last_year::int, 12, 31) AS moddate, fkey AS sk FROM sbir.firms
"""

SBIR_AWARD_SQL = """
SELECT aid, NULL::text AS xkey, coalesce(award_date, make_date(year::int, 12, 31)) AS moddate, aid AS sk FROM sbir.awards
"""

SAM_SQL = """
SELECT uei, uei AS xkey, updated AS moddate, uei AS sk FROM sam.entities
"""

F5500_SPONSOR_SQL = """
SELECT ein, ein AS xkey, make_date(last_year::int, 12, 31) AS moddate, ein AS sk FROM form5500_sponsors WHERE ein ~ '^[0-9]{9}$'
"""

# People named on Form 5500 (preparers and signers): one page per state and normalized name.
F5500_NAME_SQL = f"""
SELECT n.state || ':' || n.name_norm AS k, NULL::text AS xkey, NULL::date AS moddate, n.state || ':' || n.name_norm AS sk
FROM form5500_names n
WHERE n.kind IN ('preparer', 'admin_signer', 'sponsor_signer', 'dfe_signer')
  AND n.state ~ '^[A-Z]{{2}}$' AND n.name_norm ~ '^[a-z0-9 ]{{3,120}}$' AND n.name_norm = btrim(n.name_norm)
  AND n.name_norm NOT IN {SUPP_SQL}
GROUP BY n.state, n.name_norm
"""

# ---------------------------------------------------------------- Form D category pages

CATEGORY_SQL = """
SELECT p, NULL::text AS xkey, NULL::date AS moddate, p AS sk FROM (
  SELECT '/categories/formd/' || group_name AS p FROM (SELECT DISTINCT group_name FROM formd_taxonomy) g
  UNION ALL SELECT '/categories/formd/' || group_name || '/' || industry FROM formd_taxonomy
  UNION ALL SELECT '/categories/formd/fund/' || k FROM unnest(ARRAY['venture', 'private_equity', 'hedge', 'real_estate',
                                                                     'operating_company', 'other']) k) t
"""


def _cat_path(r):
    return quote(r[0], safe="/")


KINDS = [
    Kind("corporate-company", COMPANY_SQL, lambda r: slugs.canonical("company", r[0], r[1]),
         requires=("sec_insider_filings", "sec_exec_pay", "sec_buybacks", "sec_fin_subs"), xkind="sec",
         fallback="SELECT max(filing_date) FROM sec_insider_filings"),
    Kind("corporate-insider", INSIDER_SQL, lambda r: None if suppressed(r[1]) else slugs.canonical("insider", r[0], r[1]),
         requires=("sec_insider_owners", "sec_insider_filings"), xkind="sec_insider",
         fallback="SELECT max(filing_date) FROM sec_insider_filings"),
    Kind("corporate-form-d", FORMD_SQL, lambda r: slugs.canonical("formd", r[0], r[1]),
         requires=("sec_formd",), xkind="formd", fallback="SELECT max(filing_date) FROM sec_formd"),
    Kind("corporate-entity", ENTITY_SQL, _slug_path("/corporate/entity/"), requires=("sec_formd_parties",),
         xkind="formd_party", fallback="SELECT max(filing_date) FROM sec_formd"),
    Kind("corporate-fund-person", FUND_PERSON_SQL, _person_slug_path("/corporate/fund-person/"),
         requires=("sec_formd_parties",), xkind="formd_party", fallback="SELECT max(filing_date) FROM sec_formd"),
    Kind("corporate-adviser-person", ADVISER_PERSON_SQL, _person_slug_path("/corporate/adviser-person/"),
         requires=("adv_people",), xkind="adv_person", fallback="SELECT make_date(max(year), 12, 31) FROM adv_funds"),
    Kind("corporate-fund", FUND_SQL, lambda r: f"/corporate/fund/{r[0]}", requires=("adv_funds",),
         fallback="SELECT make_date(max(year), 12, 31) FROM adv_funds"),
    Kind("ipos-company", IPO_SQL, _ipo_path, requires=("ipo_companies",), xkind="ipo_company",
         fallback="SELECT max(loaded)::date FROM ipo_companies"),
    Kind("ipos-underwriter", UNDERWRITER_SQL, lambda r: "/ipos/underwriters/" + r[0].replace(" ", "-"),
         requires=("ipo_underwriters",), xkind="ipo_underwriter", fallback="SELECT max(updated)::date FROM ipo_underwriters"),
    Kind("ipos-person", IPO_PERSON_SQL, lambda r: None if suppressed(r[1]) else f"/ipos/person/{r[0]}",
         requires=("s1_people", "ipo_companies"), fallback="SELECT max(loaded)::date FROM s1_people"),
    Kind("ipos-holder", IPO_HOLDER_SQL, lambda r: None if suppressed(r[1]) else f"/ipos/holder/{r[0]}",
         requires=("s1_entities", "ipo_companies"), fallback="SELECT max(loaded)::date FROM s1_entities"),
    Kind("sellers-issuer", SELLERS_ISSUER_SQL, lambda r: f"/sellers/issuer/{r[0]}", requires=("sellers.holders",),
         xkind="sec", fallback="SELECT max(filed) FROM sellers.filings"),
    Kind("sellers-holder", SELLERS_HOLDER_SQL, _holder_key_path, requires=("sellers.holders",), xkind="sec_seller",
         fallback="SELECT max(filed) FROM sellers.filings"),
    Kind("student-loan-trust", TRUST_SQL, lambda r: slugs.canonical("trust", r[0], r[1]), requires=("student_loan_trusts",),
         fallback="SELECT max(last_report) FROM student_loan_trusts"),
    Kind("student-loan-issuer", SL_ISSUER_SQL, lambda r: f"/student-loans/issuer/{r[0]}", requires=("student_loan_parties",),
         xkind="sl_issuer", fallback="SELECT max(retrieved_at)::date FROM student_loan_parties"),
    Kind("federal-recipient", RECIPIENT_SQL, lambda r: None if suppressed(r[1]) else slugs.canonical("recipient", r[0], r[1]),
         requires=("fed_recipient_names",), xkind="fed", fallback="SELECT max(built)::date FROM fed_recipient_names"),
    Kind("openpayments-recipient", OP_RECIPIENT_SQL, lambda r: None if suppressed(r[1]) else f"/openpayments/recipient/{r[0]}",
         requires=("op_recipients",), xkind="op_recipient", fallback="SELECT make_date(max(last_year)::int, 12, 31) FROM op_recipients"),
    Kind("openpayments-company", OP_COMPANY_SQL, lambda r: f"/openpayments/company/{r[0]}", requires=("op_payers",),
         xkind="op_payer", fallback="SELECT make_date(max(last_year)::int, 12, 31) FROM op_payers"),
    Kind("form5500-sponsor", F5500_SPONSOR_SQL, lambda r: f"/form5500/sponsor/{r[0]}", requires=("form5500_sponsors",),
         xkind="f5500_sponsor", fallback="SELECT make_date(max(last_year)::int, 12, 31) FROM form5500_sponsors"),
    Kind("form5500-provider", F5500_PROVIDER_SQL, lambda r: f"/form5500/provider/{r[0]}", requires=("form5500_provider_totals",),
         xkind="f5500_provider", fallback="SELECT make_date(max(last_year)::int, 12, 31) FROM form5500_provider_totals"),
    Kind("banks", FDIC_BANK_SQL, lambda r: f"/banks/{r[0]}", requires=("fdic.institutions",), xkind="fdic_bank",
         fallback="SELECT max(loaded)::date FROM fdic.loads"),
    Kind("care-nursing-homes", CMS_NH_SQL, lambda r: f"/care/nursing-homes/{r[0]}", requires=("cms.nh_providers",), xkind="cms_nh",
         fallback="SELECT max(loaded)::date FROM cms.loads"),
    Kind("care-hospitals", CMS_HOSPITAL_SQL, lambda r: f"/care/hospitals/{r[0]}", requires=("cms.hospitals",), xkind="cms_hospital",
         fallback="SELECT max(loaded)::date FROM cms.loads"),
    Kind("care-companies", CMS_COMPANY_SQL, lambda r: "/care/company/" + quote(r[0], safe=""), requires=("cms.companies",), xkind="cms_company",
         fallback="SELECT max(loaded)::date FROM cms.loads"),
    Kind("s1-profiles", S1_PROFILE_SQL, lambda r: f"/s1/{r[0]}", requires=("s1_profile",),
         fallback="SELECT max(built)::date FROM s1_profile"),
    Kind("devices-clearances", FDA_CLEARANCE_SQL, lambda r: f"/devices/clearance/{r[0]}", requires=("fdadevice.clearances",),
         fallback="SELECT max(loaded)::date FROM fdadevice.loads"),
    Kind("devices-recalls", FDA_RECALL_SQL, lambda r: f"/devices/recall/{r[0]}", requires=("fdadevice.recalls",),
         fallback="SELECT max(loaded)::date FROM fdadevice.loads"),
    Kind("devices-companies", FDA_FIRM_SQL, lambda r: "/devices/company/" + quote(r[0], safe=""), requires=("fdadevice.firms",), xkind="fda_firm",
         fallback="SELECT max(loaded)::date FROM fdadevice.loads"),
    Kind("devices-codes", FDA_CODE_SQL, lambda r: f"/devices/code/{r[0]}", requires=("fdadevice.product_codes",),
         fallback="SELECT max(loaded)::date FROM fdadevice.loads"),
    Kind("orangebook-applications", OB_APP_SQL, lambda r: f"/orangebook/application/{r[0]}", requires=("orangebook.applications",),
         fallback="SELECT max(loaded)::date FROM orangebook.loads"),
    Kind("orangebook-patents", OB_PATENT_SQL, lambda r: f"/orangebook/patent/{r[0]}", requires=("orangebook.patents",),
         fallback="SELECT max(loaded)::date FROM orangebook.loads"),
    Kind("orangebook-companies", OB_COMPANY_SQL, lambda r: "/orangebook/company/" + quote(r[0], safe=""), requires=("orangebook.applicants",), xkind="ob_applicant",
         fallback="SELECT max(loaded)::date FROM orangebook.loads"),
    Kind("trials-studies", CT_STUDY_SQL, lambda r: f"/trials/study/{r[0]}", requires=("ct.studies",),
         fallback="SELECT max(loaded)::date FROM ct.loads"),
    Kind("trials-sponsors", CT_SPONSOR_SQL, lambda r: "/trials/sponsor/" + quote(r[0], safe=""), requires=("ct.sponsors",), xkind="ct_sponsor",
         fallback="SELECT max(loaded)::date FROM ct.loads"),
    Kind("trials-conditions", CT_CONDITION_SQL, lambda r: "/trials/condition/" + quote(r[0], safe=""), requires=("ct.conditions",),
         fallback="SELECT max(loaded)::date FROM ct.loads"),
    Kind("nhtsa-recalls", NHTSA_RECALL_SQL, lambda r: f"/nhtsa/recall/{r[0]}", requires=("nhtsa.campaigns",),
         fallback="SELECT max(loaded)::date FROM nhtsa.loads"),
    Kind("nhtsa-investigations", NHTSA_INV_SQL, lambda r: f"/nhtsa/investigation/{r[0]}", requires=("nhtsa.investigations",),
         fallback="SELECT max(loaded)::date FROM nhtsa.loads"),
    Kind("nhtsa-manufacturers", NHTSA_MFR_SQL, lambda r: "/nhtsa/manufacturer/" + quote(r[0], safe=""), requires=("nhtsa.manufacturers",), xkind="nhtsa_mfr",
         fallback="SELECT max(loaded)::date FROM nhtsa.loads"),
    Kind("nhtsa-models", NHTSA_MODEL_SQL, lambda r: "/nhtsa/model/" + quote(r[0], safe="") + "/" + quote(r[1], safe=""), requires=("nhtsa.models",),
         fallback="SELECT max(loaded)::date FROM nhtsa.loads"),
    Kind("water-systems", UCMR_SQL, lambda r: f"/water/system/{r[0]}", requires=("ucmr.systems",), xkind="ucmr_system",
         fallback="SELECT max(loaded)::date FROM ucmr.loads"),
    Kind("regulations-dockets", REGS_SQL, lambda r: "/regulations/docket/" + quote(r[0], safe=""), requires=("regs.dockets",),
         fallback="SELECT max(fetched)::date FROM regs.dockets"),
    Kind("regulations-commenters", REGS_ORG_SQL, lambda r: "/regulations/commenter/" + quote(r[0], safe=""), requires=("regs.comments",), xkind="regs_org",
         fallback="SELECT max(fetched)::date FROM regs.dockets"),
    Kind("alaska-licenses", AK_LICENSE_SQL, lambda r: f"/alaska-licenses/{r[0]}/" + quote(r[1], safe=""), requires=("alaska.licenses",), xkind="ak_license",
         fallback="SELECT max(loaded)::date FROM alaska.licenses"),
    Kind("spectrum-licensees", FCC_SQL, lambda r: "/spectrum/licensee/" + quote(r[0], safe=""), requires=("fcc.licensees",), xkind="fcc_licensee",
         fallback="SELECT max(loaded)::date FROM fcc.loads"),
    Kind("spectrum-licenses", FCC_LICENSE_SQL, lambda r: f"/spectrum/license/{r[0]}", requires=("fcc.licenses",),
         fallback="SELECT max(loaded)::date FROM fcc.loads"),
    Kind("subawards-recipients", USASUB_SQL, lambda r: "/federal-spending/subawards/recipient/" + quote(r[0], safe=""), requires=("usasub.recipients",),
         xkind="usasub_recipient", fallback="SELECT max(loaded)::date FROM usasub.loads"),
    Kind("subawards-primes", USASUB_PRIME_SQL, lambda r: "/federal-spending/subawards/prime/" + quote(r[0], safe=""), requires=("usasub.primes",),
         fallback="SELECT max(loaded)::date FROM usasub.loads"),
    Kind("sbir-firms", SBIR_FIRM_SQL, lambda r: "/sbir/firm/" + quote(r[0], safe=""), requires=("sbir.firms",), xkind="sbir_firm",
         fallback="SELECT max(loaded)::date FROM sbir.loads"),
    Kind("sbir-awards", SBIR_AWARD_SQL, lambda r: f"/sbir/award/{r[0]}", requires=("sbir.awards",),
         fallback="SELECT max(loaded)::date FROM sbir.loads"),
    Kind("federal-contractors", SAM_SQL, lambda r: f"/federal-contractors/{r[0]}", requires=("sam.entities",), xkind="sam_entity",
         fallback="SELECT max(loaded)::date FROM sam.loads"),
    Kind("form5500-name", F5500_NAME_SQL, lambda r: "/form5500/name/" + quote(r[0], safe=":"), requires=("form5500_names",),
         xkind="f5500_person", fallback="SELECT max(loaded)::date FROM form5500_files"),
    Kind("categories-formd", CATEGORY_SQL, _cat_path, requires=("formd_taxonomy",),
         fallback="SELECT max(filing_date) FROM sec_formd"),
]

STATIC = ["/join", "/developers/claude", "/for-ai", "/tariffs", "/tariffs/rates", "/tariffs/imports", "/tariffs/special", "/tariffs/exclusions", "/care", "/devices", "/orangebook", "/trials", "/nhtsa", "/water", "/spectrum", "/sbir", "/federal-contractors", "/federal-spending/subawards", "/corporate", "/ipos", "/ipos/companies", "/ipos/filings", "/ipos/underwriters",
          "/ipos/by/year", "/ipos/by/state", "/ipos/by/industry", "/ipos/by/incorporation",
          "/federal-spending"]
