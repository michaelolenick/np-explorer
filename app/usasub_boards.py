"""Leaderboards for USAspending subawards (app/usasub.py, loader/usasub.py): the biggest subaward recipients, nonprofit recipients, prime awardees passing the
most money on, and the awarding agencies. Refreshed Sundays with the subaward load (owner request, 2026-12-17)."""

from __future__ import annotations

GROUP_NAME = "usasub"
GROUP = {"title": "Federal subawards", "subtitle": "Passed along",
         "definition": "Who receives the federal money that prime awardees pass on as subcontracts and subgrants, and who passes the most on. From USAspending.gov subaward data."}
SOURCE = ("From USAspending.gov subaward data (https://www.usaspending.gov/download_center/custom_award_data), reported by prime awardees through the FFATA Subaward Reporting "
          "System on SAM.gov. Amounts are as the prime awardee reported them (self-reported, often late), not payments by the agency; amounts over $10 billion and amounts larger than their prime award (almost always typing errors) are left out of the totals. A subaward can be reported more than once, so totals can overstate.")
SRC_URL = "https://www.usaspending.gov/download_center/custom_award_data"


def _recipients(where: str) -> str:
    from app.boards import _ranked_by_org, norm_sql
    inner = f"""
        SELECT 'usasub_recipient'::text AS subject_kind, r.rkey AS subject_key, r.name AS subject_name, {norm_sql('r.name')} AS subject_norm,
               '/federal-spending/subawards/recipient/' || r.rkey AS subject_url, NULL::text AS match, r.ein AS ein, r.top_agency AS org_name, r.state,
               'USA'::text AS form_type, r.last_fy::int AS tax_year, NULL::bigint AS filing_id, NULL::bigint AS object_id, r.total AS value, NULL::text AS org_url,
               '{SRC_URL}' AS source_url, r.city, r.subawards, r.n_primes
        FROM usasub.recipients r WHERE ({where}) AND r.total > 0"""
    return _ranked_by_org(inner, "value DESC NULLS LAST, subject_key")


def _primes() -> str:
    from app.boards import _ranked_by_org, norm_sql
    inner = f"""
        SELECT 'usasub_prime'::text AS subject_kind, p.pkey AS subject_key, p.name AS subject_name, {norm_sql('p.name')} AS subject_norm,
               '/federal-spending/subawards/prime/' || p.pkey AS subject_url, NULL::text AS match, NULL::text AS ein, p.top_agency AS org_name, p.state,
               'USA'::text AS form_type, p.last_fy::int AS tax_year, NULL::bigint AS filing_id, NULL::bigint AS object_id, p.total AS value, NULL::text AS org_url,
               '{SRC_URL}' AS source_url, NULL::text AS city, p.subawards, p.n_recipients
        FROM usasub.primes p WHERE p.total > 0"""
    return _ranked_by_org(inner, "value DESC NULLS LAST, subject_key")


def _agencies() -> str:
    from app.boards import _ranked_by_org, norm_sql
    inner = f"""
        SELECT 'usasub_agency'::text AS subject_kind, a.agency AS subject_key, a.agency AS subject_name, {norm_sql('a.agency')} AS subject_norm,
               '/federal-spending/subawards?agency=' || replace(a.agency, ' ', '%20') AS subject_url, NULL::text AS match, NULL::text AS ein, a.top_recipient AS org_name,
               NULL::text AS state, 'USA'::text AS form_type, NULL::int AS tax_year, NULL::bigint AS filing_id, NULL::bigint AS object_id, a.total AS value,
               NULL::text AS org_url, '{SRC_URL}' AS source_url, NULL::text AS city, a.subawards, a.n_recipients
        FROM usasub.agencies a WHERE a.total > 0"""
    return _ranked_by_org(inner, "value DESC NULLS LAST, subject_key")


def usasub_boards() -> list:
    from app.boards import Board, Column
    from app.usasub import PUBLIC
    if not PUBLIC:
        return []
    kw = dict(per_org=True, forms=(), group=GROUP_NAME, kind="usa", year_label="Latest fiscal year", source_label="USAspending subawards", search=True)
    cols = [Column("subawards", "Subawards", "num?"), Column("n_primes", "Prime awardees", "num?"), Column("city", "City")]
    return [
        Board("usasub-biggest-recipients", "The organizations receiving the most federal subaward money", "Passed Along",
              "Organizations ranked by the total federal money prime awardees reported passing to them as subcontracts and subgrants, fiscal 2008 to now.",
              f"Value = the sum of the subaward amounts reported for the recipient (grouped by Unique Entity ID, or exact normalized name and state where none was reported). {SOURCE}",
              _recipients("true"), Column("value", "Received as subawards", "money"), cols,
              ["A subaward is often one slice of a prime award that a university or contractor passes on; the prime award itself is counted separately in Federal grants and contracts."],
              org_label="Main awarding agency", unit="recipient", **kw),
        Board("usasub-nonprofit-recipients", "The nonprofits and universities receiving the most federal subaward money", "Pass-Through Charities",
              "Nonprofits, universities and hospitals ranked by federal subawards received.",
              f"Value = reported subaward amounts to recipients whose business types include nonprofit, educational or hospital. {SOURCE}",
              _recipients("r.nonprofit"), Column("value", "Received as subawards", "money"), cols,
              ["Business types are as the prime awardee reported the recipient in SAM.gov."],
              org_label="Main awarding agency", unit="recipient", **kw),
        Board("usasub-passthrough-primes", "The prime awardees passing the most federal money on to others", "The Middlemen",
              "Prime awardees ranked by the total they reported passing on as subcontracts and subgrants.",
              f"Value = the sum of subaward amounts reported under the prime awardee. {SOURCE}",
              _primes(), Column("value", "Passed on", "money"),
              [Column("subawards", "Subawards", "num?"), Column("n_recipients", "Recipients", "num?")],
              ["A prime awardee can appear under several names when it has no Unique Entity ID on record."],
              org_label="Main awarding agency", unit="prime awardee", **kw),
        Board("usasub-agencies", "The federal agencies whose awards pass on the most money as subawards", "Agency Pass-Through",
              "Awarding agencies ranked by the total subaward money reported under their prime awards.",
              f"Value = the sum of subaward amounts reported under the agency's prime awards. {SOURCE}",
              _agencies(), Column("value", "Passed on as subawards", "money"),
              [Column("subawards", "Subawards", "num?"), Column("n_recipients", "Recipients", "num?")],
              ["Click an agency to see its biggest subaward recipients."],
              org_label="Biggest recipient", unit="agency", **kw),
    ]


ALTERNATIVES = {
    "usasub-biggest-recipients": ["Passed Along", "Second-Tier Takers", "Subaward Kings"],
    "usasub-nonprofit-recipients": ["Pass-Through Charities", "Sub-Grant Scholars", "Downstream Nonprofits"],
    "usasub-passthrough-primes": ["The Middlemen", "Pass-Through Powers", "Sub-Award Brokers"],
    "usasub-agencies": ["Agency Pass-Through", "Downstream Dollars", "Subaward Spenders"],
}
