"""Leaderboards for SBIR and STTR awards (app/sbir.py, loader/sbir.py): the companies with the most SBIR money overall, in Phase II, from the Department of
Defense and in the last three years, and the most awards. Shown unless SBIR_PUBLIC=0 (owner request, 2026-12-17)."""

from __future__ import annotations

GROUP_NAME = "sbir"
GROUP = {"title": "Defense and research awards (SBIR)", "subtitle": "SBIR and STTR",
         "definition": "Companies ranked by the SBIR and STTR awards they have won: all agencies, Phase II development, the Department of Defense and the last three years."}
SOURCE = ("From SBIR.gov award data (https://www.sbir.gov/data-resources), U.S. Small Business Administration, public data of the U.S. government. Amounts are the award "
          "amounts agencies report to SBIR.gov. A company is one UEI, or one normalized name and state where the award lists no UEI.")


def _firms(value: str, where: str) -> str:
    from app.boards import _ranked_by_org, norm_sql
    inner = f"""
        SELECT 'sbir_firm'::text AS subject_kind, f.fkey AS subject_key, f.name AS subject_name, {norm_sql('f.name')} AS subject_norm,
               '/sbir/firm/' || replace(replace(f.fkey, ' ', '%20'), '|', '%7C') AS subject_url, NULL::text AS match, NULL::text AS ein, f.top_agency AS org_name,
               f.state, 'SBIR'::text AS form_type, f.last_year::int AS tax_year, NULL::bigint AS filing_id, NULL::bigint AS object_id, ({value})::numeric AS value,
               NULL::text AS org_url, 'https://www.sbir.gov/awards?keywords=' || replace(f.name, ' ', '+') AS source_url,
               f.city, f.awards, f.phase2, f.total, f.total_3y, f.first_year
        FROM sbir.firms f WHERE ({where})"""
    return _ranked_by_org(inner, "value DESC NULLS LAST, subject_key")


def sbir_boards() -> list:
    from app.boards import Board, Column
    from app.sbir import PUBLIC
    if not PUBLIC:
        return []
    kw = dict(per_org=True, forms=(), group=GROUP_NAME, kind="sbir", year_label="Last award", org_label="Main agency",
              source_label="SBIR.gov", search=True, unit="company")
    return [
        Board("sbir-biggest-firms", "The companies that have won the most SBIR and STTR money", "Small Business, Big Checks",
              "Companies ranked by the total SBIR and STTR award dollars they have won from every participating agency since 1983.",
              f"Value = sum of award amounts, all phases, all agencies. {SOURCE}",
              _firms("f.total", "f.total > 0"), Column("value", "SBIR and STTR awarded", "money"),
              [Column("awards", "Awards", "num?"), Column("phase2", "Phase II awards", "num?"), Column("city", "City")],
              ["Companies that merged or changed names can appear under more than one UEI."], **kw),
        Board("sbir-phase2-firms", "The companies with the most Phase II development money", "Phase II Champions",
              "Companies ranked by the Phase II SBIR and STTR dollars they have won, the larger development awards that follow a Phase I proof of concept.",
              f"Value = sum of Phase II award amounts. {SOURCE}",
              _firms("f.total_p2", "f.total_p2 > 0"), Column("value", "Phase II awarded", "money"),
              [Column("total", "All SBIR and STTR", "money?"), Column("phase2", "Phase II awards", "num?"), Column("city", "City")],
              ["Phase II awards of different agencies are not comparable in size."], **kw),
        Board("sbir-defense-firms", "The companies with the most Department of Defense SBIR and STTR money", "Pentagon Startups",
              "Companies ranked by SBIR and STTR dollars won from the Department of Defense (Air Force, Army, Navy, DARPA, Missile Defense and the other branches).",
              f"Value = sum of award amounts where the agency is the Department of Defense. {SOURCE}",
              _firms("(SELECT coalesce(sum(a.amount), 0) FROM sbir.awards a WHERE a.fkey = f.fkey AND a.agency = 'Department of Defense')",
                     "position('Department of Defense' in f.agencies) > 0"), Column("value", "Defense SBIR and STTR", "money"),
              [Column("total", "All SBIR and STTR", "money?"), Column("awards", "Awards", "num?"), Column("city", "City")],
              ["The branch (AFWERX, SpaceWERX, Army, Navy) is shown on each award; the company pages list them."], **kw),
        Board("sbir-recent-firms", "The companies winning the most SBIR and STTR money lately", "Hot Hands",
              "Companies ranked by SBIR and STTR dollars awarded in the last three calendar years.",
              f"Value = sum of award amounts dated in the current or two previous calendar years. {SOURCE}",
              _firms("f.total_3y", "f.total_3y > 0"), Column("value", "Awarded in last 3 years", "money"),
              [Column("total", "All SBIR and STTR", "money?"), Column("awards", "Awards", "num?"), Column("city", "City")],
              ["Dates are the award year agencies report; recent awards can still be added."], **kw),
        Board("sbir-most-awards", "The companies with the most SBIR and STTR awards", "Serial Winners",
              "Companies ranked by how many SBIR and STTR awards they have won.",
              f"Value = number of awards, Phase I and Phase II. {SOURCE}",
              _firms("f.awards", "f.awards > 0"), Column("value", "Awards", "num"),
              [Column("total", "Total awarded", "money?"), Column("phase2", "Phase II awards", "num?"), Column("city", "City")],
              ["One project can generate several awards."], **kw),
    ]


ALTERNATIVES = {
    "sbir-biggest-firms": ["Small Business, Big Checks", "SBIR Heavyweights", "Research Money Magnets"],
    "sbir-phase2-firms": ["Phase II Champions", "Development Dollars", "Beyond Proof of Concept"],
    "sbir-defense-firms": ["Pentagon Startups", "Defense Tinkerers", "Warfighter Suppliers"],
    "sbir-recent-firms": ["Hot Hands", "Newly Funded", "Fresh Awards"],
    "sbir-most-awards": ["Serial Winners", "Award Collectors", "Repeat Grantees"],
}
