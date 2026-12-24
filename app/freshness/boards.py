"""Leaderboard source checks and data dates (owner, 2026-12-22).

Boards are never blanked and no row is hidden. Every board page prints NOTICE and the date of its data; the notice
comes off a board once every one of its rows has passed a recent check against the original source. (Only the notice
depends on these checks: nothing is held back anywhere since 2026-12-24.)

    python -m app.freshness.boards asof            # record each board's data date
    python -m app.freshness.boards check [slugs] [--top N] [--dry-run]
    python -m app.freshness.boards status

SPECS maps every board to its source families and its filing date. A board with `hold` has no checker yet.
"""

from __future__ import annotations

import argparse
import collections
import datetime as dt
import importlib
import logging
import os
import re
from dataclasses import dataclass, field

from app import db
from app.freshness import as_date

log = logging.getLogger("np.freshness.boards")

MAX_AGE_HOURS = int(os.environ.get("FRESHNESS_BOARD_MAX_HOURS", "36"))     # "checked recently"
TOP_N = 200                     # rows per view order the job checks: the pages served first
TOP_LIST_N = 500                # the first page of each /top list

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS freshness_boards (board text NOT NULL, row_key text NOT NULL, subject_kind text,
       subject_key text, rank bigint, ok boolean NOT NULL, reason text, source text, filed date, verb text,
       checked timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (board, row_key))""",
    "CREATE INDEX IF NOT EXISTS freshness_boards_subject ON freshness_boards (subject_kind, subject_key)",
    """CREATE TABLE IF NOT EXISTS board_as_of (board text PRIMARY KEY, as_of date, label text NOT NULL,
       updated timestamptz NOT NULL DEFAULT now())""",
]

NOT_CHECKED = "not yet checked against the original source for a newer filing"
NO_DATE = "no filing date is on record for this figure"
NO_MAPPING = "no freshness check is mapped for this board"
COMPOSITE = ("each row adds up or combines figures from several filings or sources, and a filing date cannot yet be "
             "shown and checked for each of them")
NO_RELEASE = "the publisher's release date for this data is not recorded here yet"
PSC_HOLD = "there is no check yet for a newer persons-with-significant-control snapshot"


def family_check(rows: list[dict], checks: list[tuple[str, dict]]) -> list[str | None]:
    """The first reason against each row, or None when every source family cleared it. Decides a board's notice only."""
    if not checks:
        return ["no freshness check exists for this source"] * len(rows)
    out: list[str | None] = [None] * len(rows)
    for name, cols in checks:
        try:
            got = list(importlib.import_module(f"app.freshness.{name}").check(rows, cols))
            if len(got) != len(rows):
                raise ValueError(f"{name}.check returned {len(got)} answers for {len(rows)} rows")
        except Exception as e:  # noqa: BLE001 - "can't check" is not "checked"
            log.exception("freshness check %s", name)
            got = [f"could not check the source ({name}: {type(e).__name__})"] * len(rows)
        out = [a or b for a, b in zip(out, got)]
    return out


@dataclass(frozen=True)
class Spec:
    checks: tuple                               # ((family, cols), ...)
    filed: str | None = None                    # SQL over the view row `v`: the filing's own date
    source: str | None = None                   # SQL over `v`: the source's name
    verb: str = "filed"
    extra: dict = field(default_factory=dict)   # more columns the families read: name -> SQL over `v`
    hold: str | None = None


def lit(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def rel(*sources: str) -> tuple:
    return ("release", {"sources": list(sources)})


def held(reason: str, *families) -> Spec:
    """A board that cannot be cleared yet; the families are what it will need."""
    return Spec(tuple(families), hold=reason)


# --- Form 990 --------------------------------------------------------------------------------

F990 = "'IRS Form ' || CASE v.form_type WHEN '990EZ' THEN '990-EZ' WHEN '990PF' THEN '990-PF' ELSE '990' END"
FILED_990 = "(SELECT f.filed_date FROM filings f WHERE f.id = v.filing_id)"
LATEST_990 = ("(SELECT f.{col} FROM filings f WHERE f.ein = {ein} AND NOT f.superseded AND f.tax_year IS NOT NULL "
              "ORDER BY f.tax_year DESC, f.filed_date DESC, f.id DESC LIMIT 1)")


def latest990(col: str, ein: str = "v.ein") -> str:
    return LATEST_990.format(col=col, ein=ein)


ONE_990 = Spec((("irs990", {"ein": "ein", "object_ids": "object_id"}),), FILED_990, F990)


def many_990(eins: str, object_ids: str, filed: str, source: str) -> Spec:
    """A row summed over several returns: every one of them is checked, and the latest filing date is shown."""
    return Spec((("irs990", {"eins": "chk_eins", "object_ids": "chk_oids"}),), filed, source,
                extra={"chk_eins": eins, "chk_oids": object_ids})


# biggest-swings: the row compares two years, so both returns are checked and both dates shown.
PRIOR = ("(SELECT g.{col} FROM filings g WHERE g.ein = v.ein AND g.tax_year = v.prior_year AND NOT g.superseded "
         "ORDER BY g.filed_date DESC, g.id DESC LIMIT 1)")
SWINGS = many_990("ARRAY[v.ein]", f"ARRAY[v.object_id, {PRIOR.format(col='object_id')}]", FILED_990,
                  f"{F990} || ' (prior year''s return filed ' || {PRIOR.format(col='filed_date')} || '), this year''s'")

LOOKALIKES = many_990("ARRAY[v.ein, v.twin_ein]", f"ARRAY[v.object_id, {latest990('object_id', 'v.twin_ein')}]", FILED_990,
                      f"{F990} || ' (lookalike''s return filed ' || {latest990('filed_date', 'v.twin_ein')} || '), this one'")

VENDOR_FILINGS = ("SELECT {what} FROM contractors k JOIN filings f ON f.id = k.filing_id WHERE k.vendor_key = v.subject_key "
                  "AND NOT f.superseded AND f.tax_year IS NOT NULL")
SHARED_VENDORS = many_990(f"ARRAY({VENDOR_FILINGS.format(what='DISTINCT f.ein')})",
                          f"ARRAY({VENDOR_FILINGS.format(what='f.object_id')})",
                          f"({VENDOR_FILINGS.format(what='max(f.filed_date)')})",
                          "'IRS Form 990 filings of ' || v.value || ' organizations, the latest'")

FLOOR_FILINGS = ("SELECT {what} FROM filings f JOIN pf_payout x ON x.filing_id = f.id WHERE f.ein = v.ein AND NOT f.superseded "
                 "AND f.tax_year BETWEEN v.first_year AND v.last_year")
FLOOR = many_990("ARRAY[v.ein]", f"ARRAY({FLOOR_FILINGS.format(what='f.object_id')})",
                 f"({FLOOR_FILINGS.format(what='max(f.filed_date)')})", "'IRS Form 990-PF filings of the run, the latest'")

LOOPS = many_990("ARRAY[v.ein, v.grantee_ein]",
                 "ARRAY[v.object_id, (SELECT g.object_id FROM filings g WHERE g.ein = v.grantee_ein AND g.tax_year = v.tax_year "
                 "AND NOT g.superseded ORDER BY g.filed_date DESC LIMIT 1)]", FILED_990, F990)

PERSON_FILINGS = ("SELECT {what} FROM person_cluster_members m JOIN people p ON p.id = m.person_id JOIN filings f ON f.id = p.filing_id "
                  "WHERE m.cluster_id = v.subject_key::bigint AND f.tax_year = v.tax_year AND NOT f.superseded")
REVOLVING = many_990(f"ARRAY({PERSON_FILINGS.format(what='DISTINCT f.ein')})", f"ARRAY({PERSON_FILINGS.format(what='f.object_id')})",
                     f"({PERSON_FILINGS.format(what='max(f.filed_date)')})", "'IRS Form 990 filings for the year, the latest'")

# Revenue on this board is the organization's latest return, which may not be the one the DAF figures come from.
DAF = many_990("ARRAY[v.ein]", f"ARRAY[v.object_id, {latest990('object_id')}]", FILED_990,
               f"{F990} || ' (revenue from the return filed ' || {latest990('filed_date')} || '), donor advised fund figures'")


def latest_org_990(source: str) -> Spec:
    return many_990("ARRAY[v.ein]", f"ARRAY[{latest990('object_id')}]", latest990("filed_date"), lit(source))


# --- payroll (no publisher release date is stored, so payroll figures are held) ------------------

PAYROLL = held(NO_RELEASE, rel("payroll"))
COACHES = Spec((("irs990", {"ein": "ein", "object_ids": "object_id"}),),
               "CASE WHEN v.from_payroll IS NULL THEN " + FILED_990 + " END", F990)

# --- SEC ---------------------------------------------------------------------------------------


def edgar(forms: list[str], filed: str, source: str, cik: str = "v.subject_key", verb: str = "filed",
          accession: str | None = None, period: str | None = None, through: bool = False, loaded: str | None = None) -> Spec:
    """One filer per row (app/freshness/edgar.py). accession: anything of `forms` accepted after that filing holds
    the row; through: the figure is a total up to the filed date; period: later filings about later periods are not
    replacements."""
    cols, extra = {"cik": "cik", "forms": forms}, {"cik": cik}
    if accession:
        cols["accession"], extra["chk_accession"] = "chk_accession", accession
    if period:
        cols["period"], extra["chk_period"] = "chk_period", period
    if through:
        cols["through"] = True
    if loaded:
        cols["loaded"] = loaded
    return Spec((("edgar", cols),), filed, lit(source), verb, extra=extra)


YEAR_END = "make_date(v.tax_year, 12, 31)"
TRUSTS = "(SELECT max(m.filing_date) FROM student_loan_trust_months m WHERE m.cik = v.subject_key::bigint{year})"
SL_FORMS = ["10-D", "10-D/A", "10-K", "10-K/A"]
SL_LATEST = edgar(SL_FORMS, TRUSTS.format(year=""), "SEC filings of the trust (10-D/10-K), the latest", through=True)
SL_YEAR = edgar(SL_FORMS, TRUSTS.format(year=" AND extract(year FROM m.period) = v.tax_year"),
                "SEC filings of the trust for the year (10-D/10-K), the latest", period=YEAR_END, through=True)
FORM_D = ["D", "D/A"]
OFFER = "(SELECT o.{col} FROM sec_formd_offerings o WHERE o.root_accession = v.subject_key)"
OFFERING = edgar(FORM_D, OFFER.format(col="latest_date"), "SEC Form D", OFFER.format(col="cik"),
                 accession=OFFER.format(col="latest_accession"))
BUYBACK = edgar(["10-K", "10-K/A"], "(SELECT max(b.filed) FROM sec_buybacks b WHERE b.cik = v.subject_key AND b.period_end = v.period_end AND b.qtrs = 4)",
                "SEC Form 10-K", period="v.period_end", through=True)
SALE_FILED = ("(SELECT max(f.filing_date) FROM sec_buyback_sales s JOIN sec_insider_filings f ON f.accession = s.accession "
              "WHERE s.issuer_cik = split_part(v.subject_key, ':', 2) AND s.owner_cik = split_part(v.subject_key, ':', 1) "
              "AND extract(year FROM s.trans_date) = v.tax_year)")
BB_FILED = ("(SELECT max(b.filed) FROM sec_buybacks b WHERE b.cik = split_part(v.subject_key, ':', 2) AND b.qtrs = 1 "
            "AND extract(year FROM b.period_end - 20) = v.tax_year)")
FORM_4 = ["4", "4/A", "5", "5/A"]
SELLERS = Spec((("edgar", {"cik": "cik", "forms": FORM_4, "period": "chk_period", "through": True, "loaded": "form4"}),
                ("edgar", {"cik": "issuer_cik", "forms": ["10-K", "10-K/A", "10-Q", "10-Q/A"], "filed": "bb_filed",
                           "period": "chk_period", "through": True})),
               SALE_FILED, f"'SEC Form 4 (company buybacks: 10-Q/10-K filed ' || coalesce({BB_FILED}::text, 'none on record') || '), sales'",
               extra={"cik": "split_part(v.subject_key, ':', 1)", "issuer_cik": "split_part(v.subject_key, ':', 2)",
                      "bb_filed": BB_FILED, "chk_period": YEAR_END})
IPO = edgar(["S-1", "S-1/A", "F-1", "F-1/A", "424B1", "424B4", "RW"],
            "(SELECT c.last_filed FROM ipo_companies c WHERE c.cik = v.subject_key)", "SEC EDGAR registration filings, the latest",
            through=True)
PRICED = "(SELECT o.{col} FROM ipo_offerings o WHERE o.cik = v.subject_key AND o.is_ipo ORDER BY o.filed DESC LIMIT 1)"
IPO_PRICED = edgar(["424B1", "424B4", "RW"], PRICED.format(col="filed"), "SEC prospectus", accession=PRICED.format(col="accession"))
# A total over very many filers: cleared only when everything in EDGAR's daily index is loaded.
UNDERWRITERS = Spec((("edgar", {"current": "ipo"}),), "(SELECT u.last FROM ipo_underwriters u WHERE u.name_key = v.subject_key)",
                    "'SEC prospectuses of ' || v.ipos || ' offerings, the latest'")


def pension(source: str) -> Spec:
    return Spec((rel("pension_commitments"),), "v.as_of", source, "as of")


ADV_SOURCE = "'SEC Form ADV'"


def adv(source: str = ADV_SOURCE, *more) -> Spec:
    return Spec((("adv", {"crd": "crd"}), *more), "v.filed", source)


# --- bulk releases ------------------------------------------------------------------------------


def http_date(schema: str, name: str | None = None) -> str:
    """The newest "DD Mon YYYY" in the publisher's file date recorded by the loader (never the load time)."""
    where = f" AND l.name = {lit(name)}" if name else ""
    return (f"(SELECT max(to_date(m[1], 'DD Mon YYYY')) FROM {schema}.loads l, regexp_matches(l.source_date, "
            f"'([0-9]{{2}} [A-Z][a-z]{{2}} [0-9]{{4}})', 'g') m WHERE true{where})")


def fdic(name: str) -> Spec:
    # api_index is the FDIC's own index build: name_YYYYMMDDhhmmss, or name_<milliseconds since 1970>.
    filed = ("(SELECT CASE WHEN s ~ '^20[0-9]{12}$' THEN to_date(left(s, 8), 'YYYYMMDD') WHEN s ~ '^[0-9]{13}$' "
             "THEN (to_timestamp(s::bigint / 1000) AT TIME ZONE 'UTC')::date END "
             f"FROM (SELECT substring(api_index FROM '[0-9]+$') AS s FROM fdic.loads WHERE name = {lit(name)}) q)")
    return Spec((rel("fdic"),), filed, "'FDIC BankFind data'", "published")


NH = Spec((rel("cms"),), "(SELECT max(p.processed) FROM cms.nh_providers p)", "'CMS Care Compare nursing home data'", "processed by CMS")


def openfda(name: str, what: str) -> Spec:
    return Spec((rel("fda_device"),), f"(SELECT l.source_date::date FROM fdadevice.loads l WHERE l.name = {lit(name)})",
                lit(what), "published")


ORANGE = Spec((rel("orangebook"),), http_date("orangebook"), "'FDA Orange Book'", "published")
TRIALS = Spec((rel("clinicaltrials"),), "(SELECT nullif(split_part(l.source_date, '|', 2), '')::timestamp::date FROM ct.loads l WHERE l.name = 'studies')",
              "'ClinicalTrials.gov'", "published")
UCMR = Spec((rel("ucmr"),), http_date("ucmr", "results"), "'EPA UCMR results'", "published")
FCC = Spec((rel("fcc_uls"),), http_date("fcc"), "'FCC license database'", "published")
SBIR = Spec((rel("sbir"),), http_date("sbir"), "'SBIR.gov awards file'", "published")
NHTSA = Spec((rel("nhtsa"),), http_date("nhtsa"), "'NHTSA data files'", "published")


def lda(key: str) -> Spec:
    return Spec((rel("lobbying"),), f"(SELECT max(l.dt_posted)::date FROM lda_filings l WHERE l.{key} = v.subject_key::int AND l.filing_year = v.tax_year)",
                "'Lobbying Disclosure Act filings, the latest'")


F5500 = Spec((rel("form5500"),), "(SELECT max(f.date_received) FROM form5500_filings f WHERE f.sponsor_ein = v.subject_key)",
             "'DOL Form 5500 filings, the latest'")
F5500_YEAR = Spec((rel("form5500"),), "(SELECT max(f.date_received) FROM form5500_filings f WHERE f.sponsor_ein = v.subject_key AND f.plan_year = v.fin_year)",
                  "'DOL Form 5500 filings for the plan year, the latest'")
PATENTS = Spec((rel("patents"),), "(SELECT a.src_date::date FROM pat_assignee_orgs a WHERE a.assignee_id = v.subject_key)",
               "'USPTO patent data'", "published")

# --- UK -----------------------------------------------------------------------------------------

UK_END = "(SELECT c.fin_end FROM uk.charity_main c WHERE c.reg_number = v.subject_key::bigint LIMIT 1)"
UK_FILED = ("(SELECT max(greatest(h.ar_received, h.accounts_received)) FROM uk.charity_main c JOIN uk.return_history h "
            "ON h.organisation_number = c.organisation_number AND h.fin_end = c.fin_end WHERE c.reg_number = v.subject_key::bigint)")
UK_CHECK = ("uk", {"charity": "subject_key", "fin_end": "fin_end"})
UK = Spec((UK_CHECK,), UK_FILED, "'Charity Commission annual return'", extra={"fin_end": UK_END})
UK_US = Spec((UK_CHECK, ("irs990", {"eins": "chk_eins", "object_ids": "chk_oids"})), UK_FILED,
             f"'Charity Commission annual return (US counterpart: IRS return filed ' || {latest990('filed_date', 'v.us_key')} || '), UK'",
             extra={"fin_end": UK_END, "chk_eins": "ARRAY[v.us_key]", "chk_oids": f"ARRAY[{latest990('object_id', 'v.us_key')}]"})
UK_SNAPSHOT = Spec((("uk", {"snapshot": True}),),
                   "(SELECT substring(m.name FROM '20[0-9]{2}-[0-9]{2}-[0-9]{2}')::date FROM uk_companies.meta m WHERE m.key = 'table:company')",
                   "'Companies House company data file'", "published")


def _same(spec: Spec, *slugs: str) -> dict[str, Spec]:
    return {s: spec for s in slugs}


EVENTS = ["event-spending", "event-cost-per-dollar", "biggest-events", "event-food-drink", "event-net", "beyond-spending",
          "beyond-cost-per-dollar", "beyond-biggest", "beyond-food-drink", "beyond-net"]
USA = rel("usaspending")
FEC = rel("fec")
CENSUS = rel("census_acs")

SPECS: dict[str, Spec] = {
    **_same(ONE_990, "top-paid", *EVENTS, "top-vendors", "dragon-hoard", "expensive-dollar", "fundraising-expenses", "small-org-big-check",
            "phantom-staff", "insider-loans", "contractor-insiders", "family-plan"),
    "daf-sponsors": DAF, "biggest-swings": SWINGS, "lookalikes": LOOKALIKES, "shared-vendors": SHARED_VENDORS,
    "hugging-the-floor": FLOOR, "funding-loops": LOOPS, "revolving-door": REVOLVING,
    "schools": held(COMPOSITE, ("irs990", {}), rel("payroll", "ipeds")),
    **_same(PAYROLL, "uni-top-paid", "uni-athletics", "uni-pay-jump"),
    "uni-admin-faculty": held(NO_RELEASE, rel("payroll", "ipeds")),
    "coaches": COACHES,
    "student-loan-largest": SL_YEAR, "student-loan-delinquency": SL_LATEST, "student-loan-deterioration": SL_YEAR,
    "student-loan-defaults": SL_YEAR, "student-loan-chargeoffs": SL_YEAR,
    **_same(held(NO_RELEASE, FEC), "politics-donors", "politics-committees"),
    "politics-990-people": held(COMPOSITE, FEC),
    **_same(held(NO_RELEASE, USA), "fed-nonprofit-grants", "fed-nonprofit-contracts", "fed-top-recipients",
            "usasub-biggest-recipients", "usasub-nonprofit-recipients", "usasub-passthrough-primes", "usasub-agencies"),
    "sec-insider-sales": edgar(FORM_4, "(SELECT max(f.filing_date) FROM sec_insider_sales s JOIN sec_insider_filings f "
                               "ON f.accession = s.last_accession WHERE s.owner_cik = v.subject_key AND s.year = v.tax_year AND s.sold = v.value)",
                               "SEC Form 4, the latest of the year", period=YEAR_END, through=True, loaded="form4"),
    "sec-formd-raises": edgar(FORM_D, "(SELECT d.filing_date FROM sec_formd d WHERE d.accession = v.subject_key LIMIT 1)",
                              "SEC Form D", "(SELECT d.cik FROM sec_formd d WHERE d.accession = v.subject_key LIMIT 1)",
                              accession="v.subject_key"),
    **_same(OFFERING, "sec-formd-oversubscribed", "sec-formd-undersubscribed", "sec-formd-on-target",
            "sec-formd-filed-once", "sec-formd-indefinite"),
    **_same(BUYBACK, "sec-buyback-spenders", "sec-buybacks-over-profits"),
    **_same(SELLERS, "sec-buyback-insider-sellers", "sec-buyback-announcement-sellers"),
    **_same(pension("v.org_name || ' private equity report'"), "pension-commitments", "pension-best-irr", "pension-worst-irr"),
    "sec-formd-unregistered-managers": held(COMPOSITE, ("edgar", {}), rel("sec_adv")),
    # Executive pay comes from a proxy statement whose filing date is not loaded: no date, so held.
    "sec-ceo-pay": held("the proxy statement's own filing date is not loaded yet", ("edgar", {})),
    "sec-990-insiders": held(COMPOSITE, ("edgar", {}), ("irs990", {})),
    **_same(adv(), "sec-adv-biggest-funds", "sec-adv-most-investors", "sec-adv-highest-minimum", "sec-adv-top-advisers"),
    "sec-adv-fastest-growing": adv("'SEC Form ADV (first value filed ' || v.first_filed || '), latest'"),
    "sec-adv-shrinking": adv("'SEC Form ADV (peak filed ' || v.peak_filed || ', low filed ' || v.low_filed || '), latest'"),
    "sec-adv-pension-backed": adv("'SEC Form ADV (pension report as of ' || v.pension_as_of || '), fund'", rel("pension_commitments")),
    **_same(lda("client_id"), "lobby-spenders", "lobby-nonprofits"),
    "lobby-firms": lda("registrant_id"),
    **_same(held(COMPOSITE, rel("fda_food", "fsis", "usaspending", "lobbying", "fec")), "recalls-most", "recalls-class1",
            "recalls-connected", "recalls-repeat-years", "recalls-federal-food", "recalls-lobbying"),
    "patents-universities": held(COMPOSITE, rel("patents", "ipeds")),
    **_same(PATENTS, "patents-no-formd", "patents-security-interests"),
    **_same(held(COMPOSITE, CENSUS), "census-revenue-per-resident", "census-nonprofits-per-10k", "census-pay-vs-income",
            "census-poor-counties-rich-nonprofits", "census-places-revenue-per-resident", "census-federal-per-resident"),
    **_same(held(COMPOSITE, rel("census_acs", "fred")), "fred-income-down-nonprofits-up",
            "fred-unemployment-big-nonprofits", "fred-pay-vs-county-income"),
    "wikipedia-nonprofit-leaders": ONE_990,
    "wikipedia-notable-boards": latest_org_990("IRS Form 990 (article list: Wikipedia), latest return"),
    "wikipedia-big-nonprofits": latest_org_990("IRS Form 990, latest return"),
    **_same(IPO, "ipo-most-amended", "ipo-longest-withdrawn", "ipo-serial-registrants"),
    **_same(held(COMPOSITE, ("edgar", {})), "ipo-federal-awards", "ipo-lobbying", "ipo-nonprofit-insiders", "ipo-benefit-plans"),
    "ipo-busiest-underwriters": UNDERWRITERS,
    **_same(IPO_PRICED, "ipo-biggest", "ipo-priced-below-range", "ipo-priced-above-range"),
    **_same(fdic("institutions"), "banks-largest", "banks-most-offices", "banks-most-profitable"),
    "banks-costliest-failures": fdic("failures"),
    **_same(NH, "care-nh-largest-fines", "care-nh-most-citations"),
    "care-companies-most-homes": held(COMPOSITE, rel("cms")),
    "care-hospitals-readmissions": held(NO_RELEASE, rel("cms")),
    "devices-most-clearances": held(COMPOSITE, rel("fda_device")),
    "devices-most-class1-recalls": held(COMPOSITE, rel("fda_device")),
    "devices-most-recalled-types": openfda("classification", "openFDA device classification"),
    "devices-longest-reviews": openfda("510k", "openFDA 510(k) file"),
    **_same(ORANGE, "orangebook-most-patents", "orangebook-longest-protection", "orangebook-companies-most-patents",
            "orangebook-companies-most-products"),
    **_same(TRIALS, "trials-sponsors-most-studies", "trials-sponsors-missing-results", "trials-sponsors-most-terminated",
            "trials-largest"),
    **_same(UCMR, "water-highest-pfoa", "water-highest-pfos", "water-most-pfas-compounds", "water-highest-total-pfas"),
    **_same(FCC, "spectrum-most-licenses", "spectrum-most-land-mobile", "spectrum-most-microwave", "spectrum-newest-grants"),
    **_same(SBIR, "sbir-biggest-firms", "sbir-phase2-firms", "sbir-defense-firms", "sbir-recent-firms", "sbir-most-awards"),
    **_same(held(COMPOSITE, rel("sam", "usaspending")), "sam-biggest-registrants", "sam-8a-biggest", "sam-hubzone-biggest",
            "sam-woman-owned-biggest", "sam-veteran-biggest"),
    **_same(NHTSA, "nhtsa-manufacturers-most-recalls", "nhtsa-recalls-most-vehicles", "nhtsa-models-most-complaints",
            "nhtsa-models-most-deaths"),
    **_same(F5500, "f5500-most-plans", "f5500-gone-quiet"),
    **_same(F5500_YEAR, "f5500-biggest-plans", "f5500-admin-costs"),
    **_same(held(COMPOSITE, rel("form5500")), "f5500-top-providers", "f5500-widest-providers", "f5500-nonprofit-plans",
            "f5500-federal-awards", "f5500-lobbying"),
    **_same(UK, "uk-largest-income", "uk-most-trustees", "uk-fastest-growing", "uk-staff-over-60k"),
    "uk-with-us-counterpart": UK_US,
    "uk-us-grants": held(COMPOSITE, ("uk", {}), ("irs990", {})),
    "uk-income-by-region": held(COMPOSITE, ("uk", {})),
    **_same(UK_SNAPSHOT, "uk-companies-new-by-sic", "uk-company-status-by-region"),
    "uk-psc-networks": held(PSC_HOLD, ("uk", {})),
    **_same(held(COMPOSITE, ("uk", {})), "uk-officers-most-appointments", "uk-officers-also-trustees", "uk-officers-also-us"),
}

# The /top hub lists (app/top.py) are rankings too: their figures pass the same gate.
TOP_SPECS: dict[str, Spec] = {
    "top-org": Spec((("irs990", {"eins": "chk_eins", "object_ids": "chk_oids"}),), latest990("filed_date", "v.ident"),
                    "'IRS Form 990, latest return'",
                    extra={"chk_eins": "ARRAY[v.ident]", "chk_oids": f"ARRAY[{latest990('object_id', 'v.ident')}]"}),
    "top-person": Spec((("irs990", {"eins": "chk_eins", "object_ids": "chk_oids"}),), None, "'IRS Form 990'"),
    "top-funder": held(COMPOSITE, ("irs990", {})),
}
_TOP_PAY = ("SELECT {what} FROM person_cluster_members m JOIN people p ON p.id = m.person_id JOIN filings f ON f.id = p.filing_id "
            "WHERE m.cluster_id = v.ident::bigint AND NOT f.superseded AND v.figure IN (p.comp_org, coalesce(p.comp_org, 0) + "
            "coalesce(p.comp_related, 0) + coalesce(p.other_comp, 0)) ORDER BY f.filed_date DESC LIMIT 1")
TOP_SPECS["top-person"] = Spec((("irs990", {"eins": "chk_eins", "object_ids": "chk_oids"}),),
                               f"({_TOP_PAY.format(what='f.filed_date')})", "'IRS Form 990'",
                               extra={"chk_eins": f"ARRAY({_TOP_PAY.format(what='f.ein')})",
                                      "chk_oids": f"ARRAY({_TOP_PAY.format(what='f.object_id')})"})


# --- reading (what pages use: database only, never the outside world) ---------------------------

NOTICE = ("FURP updates constantly, but public filings change. Some figures here may be out of date. Each board shows "
          "the date of its data; check the original filing before relying on a number.")
NO_AS_OF = "Data date: not yet recorded for this board; open a row's filing for its date."


def notice(slug: str) -> dict:
    """What a board page prints above its rows: the notice (until every row of the board has passed a recent check)
    and the date of its data. Boards are never blanked and no row is hidden (owner, 2026-12-22). Never raises."""
    out = {"text": NOTICE, "as_of": NO_AS_OF}
    try:
        with db.conn() as conn:
            r = conn.execute("SELECT label FROM board_as_of WHERE board = %s", (slug,)).fetchone()
            if r:
                out["as_of"] = r["label"]
            n = conn.execute(f"""SELECT count(*) FILTER (WHERE ok AND checked > now() - interval '{MAX_AGE_HOURS} hours') AS ok,
                                 count(*) AS all, (SELECT n_rows FROM board_meta m WHERE m.slug = %s) AS rows
                                 FROM freshness_boards WHERE board = %s""", (slug, slug)).fetchone()
            if n["rows"] and n["ok"] == n["all"] and n["ok"] >= n["rows"]:
                out["text"] = None                          # checked: the notice comes off this board
    except Exception:  # noqa: BLE001 - the tables may not exist yet; the notice then stays
        log.warning("board notice for %s unavailable", slug, exc_info=True)
    return out


def long_date(d: dt.date) -> str:
    return f"{d:%B} {d.day}, {d.year}"


# Boards with neither a filing date per row nor a year: the newest date in the publisher's own records.
AS_OF_SQL = {"care-companies-most-homes": "SELECT max(processed)::date AS d FROM cms.nh_providers",
             "usasub-agencies": "SELECT max(action_date) AS d FROM usasub.awards WHERE action_date <= current_date"}


def as_of_label(conn, board) -> tuple[dt.date | None, str]:
    """The date of a board's data: the newest filing or release date among its leading rows, or, where rows combine
    several filings, the latest year they cover. Never the day the board was built or the data downloaded."""
    if board.slug in AS_OF_SQL:
        d = conn.execute(AS_OF_SQL[board.slug]).fetchone()["d"]
        if d:
            return d, f"Data as of {long_date(d)}: the newest date in the publisher's records."
    spec = SPECS.get(board.slug)
    if spec and spec.filed and not spec.hold:
        r = conn.execute(f"SELECT max(filed)::date AS d FROM (SELECT {spec.filed} AS filed FROM "
                         f"(SELECT * FROM {board.view} ORDER BY pos LIMIT 500) v) q WHERE filed::date <= current_date").fetchone()
        if r["d"]:
            return r["d"], f"Data as of {long_date(r['d'])}: the newest {'date' if spec.verb != 'filed' else 'filing'} behind the leading rows."
    m = conn.execute("SELECT year_max FROM board_meta WHERE slug = %s", (board.slug,)).fetchone()
    if m and m["year_max"]:
        return None, f"Data as of {board.year_label.lower()} {m['year_max']}, the latest on this board."
    return None, NO_AS_OF


def record_as_of(slugs: list[str] | None = None, say=print) -> list[str]:
    """Stores each board's data date; returns the boards that have none."""
    from app import boards as B
    db.pool.open()
    setup()
    missing = []
    for slug in slugs or [b.slug for b in B.visible()] + list(TOP_SPECS):
        try:
            with db.conn(timeout="300s") as conn:
                if slug in TOP_SPECS:
                    d = conn.execute("SELECT max(filed_date) AS d FROM filings WHERE filed_date <= current_date").fetchone()["d"]
                    label = f"Data as of {long_date(d)}: the newest IRS filing loaded." if d else NO_AS_OF
                else:
                    d, label = as_of_label(conn, B.BY_SLUG[slug])
                conn.execute("""INSERT INTO board_as_of (board, as_of, label) VALUES (%s, %s, %s) ON CONFLICT (board)
                                DO UPDATE SET as_of = excluded.as_of, label = excluded.label, updated = now()""", (slug, d, label))
            if label == NO_AS_OF:
                missing.append(slug)
        except Exception as e:  # noqa: BLE001 - one board failing keeps its old date
            say(f"{slug}: data date not recorded ({type(e).__name__}: {str(e)[:200]})")
            missing.append(slug)
    return missing


def plain_reason(reason: str) -> str:
    """A reason without the identifiers of the held row, so like reasons count together."""
    s = re.sub(r"\bEIN \d+: ", "", reason or NOT_CHECKED)
    s = re.sub(r"\s*\((tax period|to )[^)]*\)", "", s)
    s = re.sub(r"\b(adviser|charity|company|CIK) (?=\w*\d)\w+", r"the \1", s)
    s = re.sub(r" (on|from) \d{4}-\d\d-\d\d", "", s)
    return s


def key_sql(a: str = "v") -> str:
    """One verdict per row: the row's identity AND its figure, so it never carries over to a changed figure."""
    parts = [f"{a}.subject_kind", f"{a}.subject_key"] + [f"coalesce({a}.{c}::text, '')" for c in
                                                        ("tax_year", "filing_id", "value", "subject_name", "org_name")]
    return f"md5(concat_ws(chr(31), {', '.join(parts)}))"


def top_key(r) -> str:
    return f"{r['ident']}|{r['figure']}"


# --- the checking job (the only part that calls the sources) ------------------------------------

def setup() -> None:
    with db.conn() as conn:
        for sql in SCHEMA:
            conn.execute(sql)


def _select(spec: Spec, inner: str, key: str) -> str:
    cols = [f"{spec.filed or 'NULL::date'} AS filed", f"{spec.source or 'NULL::text'} AS chk_source",
            f"{key} AS chk_key"] + [f"{sql} AS {name}" for name, sql in spec.extra.items()]
    return f"SELECT v.*, {', '.join(cols)} FROM ({inner}) v"


def candidates(conn, board, spec: Spec, top: int) -> list[dict]:
    """The rows the pages serve first: the head of each default order."""
    inners = [f"SELECT * FROM {board.view} ORDER BY pos LIMIT {int(top)}"]          # job read: nothing is shown
    if board.per_org:
        inners.append(f"SELECT * FROM {board.view} WHERE org_pos IS NOT NULL ORDER BY org_pos LIMIT {int(top)}")   # job read
    out: dict = {}
    for inner in inners:
        sql = _select(spec, inner, key_sql()) if not spec.hold else f"SELECT v.*, {key_sql()} AS chk_key FROM ({inner}) v"
        for r in conn.execute(sql).fetchall():
            r = dict(r)
            if spec.hold:
                r["filed"] = None
            out[r["chk_key"]] = r
    return list(out.values())


def judge(rows: list[dict], spec: Spec | None) -> list[str | None]:
    """The reason against each row, or None when it may be shown."""
    if spec is None:
        return [NO_MAPPING] * len(rows)
    if spec.hold:
        return [spec.hold] * len(rows)
    out: list[str | None] = [None if as_date(r.get("filed")) and r.get("chk_source") else NO_DATE for r in rows]
    need = [i for i, why in enumerate(out) if not why]
    if need:
        asked = [{**rows[i], "filed": as_date(rows[i]["filed"])} for i in need]
        for i, why in zip(need, family_check(asked, list(spec.checks))):
            out[i] = why
    return out


def _save(conn, slug: str, rows: list[dict], verdicts: list[str | None], verb: str) -> None:
    with conn.cursor() as cur:
        cur.executemany(
            """INSERT INTO freshness_boards (board, row_key, subject_kind, subject_key, rank, ok, reason, source, filed, verb, checked)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,now()) ON CONFLICT (board, row_key) DO UPDATE SET rank = excluded.rank,
               ok = excluded.ok, reason = excluded.reason, source = excluded.source, filed = excluded.filed, verb = excluded.verb,
               subject_kind = excluded.subject_kind, subject_key = excluded.subject_key, checked = now()""",
            [(slug, r["chk_key"], r.get("subject_kind"), r.get("subject_key"), r.get("rank"), why is None,
              why[:400] if why else None, r.get("chk_source"), as_date(r.get("filed")), verb)
             for r, why in zip(rows, verdicts)])
    conn.execute("DELETE FROM freshness_boards WHERE board = %s AND checked < now() - interval '7 days'", (slug,))


def _rebuild_adv(board) -> None:
    """A newer Form ADV was read into adv_current: bring the views up to it before checking again."""
    from loader import adv_current, boards as LB, db as ldb
    adv_current.refresh_views()
    with ldb.connect() as conn:
        LB._prepare(conn)
        LB.refresh_board(conn, board)


def check_board(board, top: int = TOP_N, dry_run: bool = False) -> tuple[int, collections.Counter]:
    """(rows cleared, Counter of hold reasons) for one board."""
    spec = SPECS.get(board.slug)
    for attempt in (1, 2):
        with db.conn(timeout="600s") as conn:
            rows = candidates(conn, board, spec or held(NO_MAPPING), top)
        if dry_run:
            verdicts = [NO_MAPPING if spec is None else spec.hold or (None if as_date(r.get("filed")) else NO_DATE) for r in rows]
        else:
            verdicts = judge(rows, spec)
        newer = any("newer Form ADV" in (w or "") for w in verdicts)
        if dry_run or attempt == 2 or not newer or not (board.view_name or "").endswith("_now"):
            break
        _rebuild_adv(board)
    if not dry_run:
        with db.conn() as conn:
            _save(conn, board.slug, rows, verdicts, spec.verb if spec else "filed")
    return sum(1 for w in verdicts if not w), collections.Counter(plain_reason(w) for w in verdicts if w)


def check_top(kind: str, dry_run: bool = False) -> tuple[int, collections.Counter]:
    slug = f"top-{kind}"
    spec = TOP_SPECS[slug]
    inner = f"SELECT * FROM priority_pages WHERE kind = '{kind}' AND why <> 'traffic' ORDER BY rank LIMIT {TOP_LIST_N}"
    with db.conn(timeout="600s") as conn:
        if spec.hold:
            rows = [dict(r, filed=None) for r in conn.execute(inner).fetchall()]
        else:
            rows = [dict(r) for r in conn.execute(_select(spec, inner, "v.ident || '|' || v.figure::text")).fetchall()]
    for r in rows:
        r.setdefault("chk_key", top_key(r))
    if dry_run:
        verdicts = [spec.hold or (None if as_date(r.get("filed")) else NO_DATE) for r in rows]
    else:
        verdicts = judge(rows, spec)
        with db.conn() as conn:
            _save(conn, slug, rows, verdicts, spec.verb)
    return sum(1 for w in verdicts if not w), collections.Counter(plain_reason(w) for w in verdicts if w)


def run(slugs: list[str] | None = None, top: int = TOP_N, dry_run: bool = False, say=print) -> dict:
    from app import boards as B
    db.pool.open()
    if not dry_run:
        setup()
    wanted = slugs or [b.slug for b in B.visible()] + list(TOP_SPECS)
    out = {}
    for slug in wanted:
        try:
            if slug in TOP_SPECS:
                ok, why = check_top(slug[4:], dry_run)
            else:
                ok, why = check_board(B.BY_SLUG[slug], top, dry_run)
        except Exception as e:  # noqa: BLE001 - one board failing leaves it held; the others are still checked
            log.exception("check %s", slug)
            say(f"{slug}: NOT CHECKED, stays held ({type(e).__name__}: {str(e)[:200]})")
            out[slug] = None
            continue
        out[slug] = (ok, why)
        say(f"{slug}: {ok} cleared, {sum(why.values())} held" + "".join(f"\n    {n} x {w}" for w, n in why.most_common(5)))
    return out


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="python -m app.freshness.boards")
    ap.add_argument("command", choices=["setup", "asof", "check", "status"])
    ap.add_argument("slugs", nargs="*")
    ap.add_argument("--top", type=int, default=TOP_N)
    ap.add_argument("--dry-run", action="store_true", help="no source calls, nothing written: holds and missing dates only")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(message)s")
    if a.command == "setup":
        db.pool.open()
        setup()
    elif a.command == "asof":
        print("no data date:", record_as_of(a.slugs or None))
    elif a.command == "check":
        run(a.slugs or None, a.top, a.dry_run, say=lambda m: print(f"{dt.datetime.now():%H:%M:%S} {m}", flush=True))
    else:
        db.pool.open()
        with db.conn() as conn:
            if not ready(conn):
                print("freshness_boards does not exist: every board row is held")
                return
            for r in conn.execute("""SELECT board, count(*) FILTER (WHERE ok) AS ok, count(*) FILTER (WHERE NOT ok) AS held,
                                     max(checked) AS checked FROM freshness_boards GROUP BY 1 ORDER BY 1""").fetchall():
                print(f"{r['board']}: {r['ok']} cleared, {r['held']} held, checked {r['checked']:%Y-%m-%d %H:%M}")


if __name__ == "__main__":
    main()
