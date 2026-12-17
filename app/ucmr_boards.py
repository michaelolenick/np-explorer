"""Leaderboards for EPA UCMR drinking water testing (app/ucmr.py, loader/ucmr.py): the water systems with the highest PFOA, PFOS and combined PFAS results
and the most PFAS compounds detected. Shown unless UCMR_PUBLIC=0 (owner, 2026-12-17 data queue #9)."""

from __future__ import annotations

GROUP_NAME = "water"
GROUP = {"title": "Drinking water testing (EPA UCMR)", "subtitle": "PFAS",
         "definition": "Public water systems ranked by the highest PFOA, PFOS and combined PFAS results, and by the number of PFAS compounds detected, "
                       "in EPA's Unregulated Contaminant Monitoring Rule testing."}
SOURCE = ("From the U.S. EPA's Unregulated Contaminant Monitoring Rule occurrence data (https://www.epa.gov/dwucmr/occurrence-data-unregulated-contaminant-monitoring-rule), "
          "public data of the U.S. government. A result is the highest single sample; EPA's 2024 limits are 4 ng/L for PFOA and PFOS, and a sample above one is not a finding of violation.")


def _systems(value: str, where: str) -> str:
    from app.boards import _ranked_by_org, norm_sql
    inner = f"""
        SELECT 'ucmr_system'::text AS subject_kind, s.pwsid AS subject_key, s.name AS subject_name, {norm_sql('s.name')} AS subject_norm,
               '/water/system/' || s.pwsid AS subject_url, NULL::text AS match, NULL::text AS ein, s.pwsid AS org_name, s.state, 'UCMR'::text AS form_type,
               extract(year FROM s.last_sample)::int AS tax_year, NULL::bigint AS filing_id, NULL::bigint AS object_id, ({value})::numeric AS value, NULL::text AS org_url,
               'https://www.epa.gov/dwucmr/occurrence-data-unregulated-contaminant-monitoring-rule' AS source_url,
               round(s.pfoa_max * 1000, 1) AS pfoa_ngl, round(s.pfos_max * 1000, 1) AS pfos_ngl, s.pfas_detected, s.pfas_samples, s.size
        FROM ucmr.systems s WHERE ({where})"""
    return _ranked_by_org(inner, "value DESC NULLS LAST, subject_key")


def ucmr_boards() -> list:
    from app.boards import Board, Column
    from app.ucmr import PUBLIC
    if not PUBLIC:
        return []
    kw = dict(per_org=True, forms=(), group=GROUP_NAME, kind="ucmr", year_label="Latest sample", org_label="PWSID",
              source_label="EPA UCMR", search=True, unit="system")
    return [
        Board("water-highest-pfoa", "The water systems with the highest PFOA result", "Forever Chemical Hot Spots",
              "Public water systems ranked by the highest PFOA result in EPA drinking water testing, in nanograms per liter.",
              f"Value = highest single PFOA sample in UCMR 3, 4 and 5, in ng/L (parts per trillion). {SOURCE}",
              _systems("s.pfoa_max * 1000", "s.pfoa_max > 0"), Column("value", "Highest PFOA (ng/L)", "num"),
              [Column("pfos_ngl", "Highest PFOS (ng/L)", "num?"), Column("pfas_detected", "PFAS compounds detected", "num?"), Column("size", "Size")],
              ["One sample is not an average; EPA's 2024 limit is on a running annual average."], **kw),
        Board("water-highest-pfos", "The water systems with the highest PFOS result", "PFOS Peaks",
              "Public water systems ranked by the highest PFOS result in EPA drinking water testing, in nanograms per liter.",
              f"Value = highest single PFOS sample in UCMR 3, 4 and 5, in ng/L. {SOURCE}",
              _systems("s.pfos_max * 1000", "s.pfos_max > 0"), Column("value", "Highest PFOS (ng/L)", "num"),
              [Column("pfoa_ngl", "Highest PFOA (ng/L)", "num?"), Column("pfas_detected", "PFAS compounds detected", "num?"), Column("size", "Size")],
              ["One sample is not an average."], **kw),
        Board("water-most-pfas-compounds", "The water systems with the most PFAS compounds detected", "Chemical Cocktails",
              "Public water systems ranked by the number of different PFAS compounds detected in EPA testing.",
              f"Value = distinct PFAS compounds with at least one detection across UCMR 3, 4 and 5. {SOURCE}",
              _systems("s.pfas_detected", "s.pfas_detected > 0"), Column("value", "PFAS compounds detected", "num"),
              [Column("pfoa_ngl", "Highest PFOA (ng/L)", "num?"), Column("pfos_ngl", "Highest PFOS (ng/L)", "num?"), Column("size", "Size")],
              ["UCMR 5 tested for 29 PFAS compounds, so the most any system can show is higher than in earlier rounds."], **kw),
        Board("water-highest-total-pfas", "The water systems with the highest combined PFAS", "Total PFAS Leaders",
              "Public water systems ranked by the sum of the highest result for each PFAS compound, in nanograms per liter.",
              f"Value = sum over PFAS compounds of the highest sample result in UCMR 3, 4 and 5, in ng/L; a ceiling, since the compounds' highest samples may be from different days. {SOURCE}",
              _systems("s.pfas_total_max * 1000", "s.pfas_total_max > 0"), Column("value", "Sum of highest PFAS (ng/L)", "num"),
              [Column("pfas_detected", "PFAS compounds detected", "num?"), Column("pfoa_ngl", "Highest PFOA (ng/L)", "num?"), Column("pfos_ngl", "Highest PFOS (ng/L)", "num?")],
              ["Adds the highest result of each compound, which can overstate what one sample showed."], **kw),
    ]


ALTERNATIVES = {
    "water-highest-pfoa": ["Forever Chemical Hot Spots", "PFOA Peaks", "Highest PFOA"],
    "water-highest-pfos": ["PFOS Peaks", "Forever Chemicals: PFOS", "Highest PFOS"],
    "water-most-pfas-compounds": ["Chemical Cocktails", "PFAS Variety", "Most PFAS Detected"],
    "water-highest-total-pfas": ["Total PFAS Leaders", "PFAS Totals", "Highest Combined PFAS"],
}
