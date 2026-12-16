"""Leaderboards for CMS Care Compare (app/cms.py, loader/cms.py): nursing homes with the largest fines and the most citations,
the owners with the most nursing homes, and hospitals with the most readmission measures above expected.
Shown unless CMS_PUBLIC=0 (owner, 2026-12-16 data queue #3)."""

from __future__ import annotations

GROUP_NAME = "care"
GROUP = {"title": "Nursing homes and hospitals (CMS)", "subtitle": "Care Compare",
         "definition": "Nursing homes with the largest fines and the most inspection citations, the companies that own the most "
                       "nursing homes, and hospitals with the most readmission measures above expected, from CMS Care Compare."}
SOURCE = ("From the Centers for Medicare & Medicaid Services' Care Compare and Medicare enrollment data "
          "(https://data.cms.gov/provider-data/), public data of the U.S. government.")


def _nh(value: str, where: str, extra: str = "") -> str:
    from app.boards import _ranked_by_org, norm_sql
    inner = f"""
        SELECT 'cms_nh'::text AS subject_kind, p.ccn AS subject_key, p.name AS subject_name, {norm_sql('p.name')} AS subject_norm,
               '/care/nursing-homes/' || p.ccn AS subject_url, NULL::text AS match, NULL::text AS ein, p.chain_name AS org_name, p.state,
               'CMS'::text AS form_type, extract(year FROM p.processed)::int AS tax_year, NULL::bigint AS filing_id, NULL::bigint AS object_id,
               ({value})::numeric AS value, NULL::text AS org_url, 'https://www.medicare.gov/care-compare/details/nursing-home/' || p.ccn AS source_url,
               p.city, p.beds, p.overall_rating, p.fines, p.fines_total AS fines_d {extra}
        FROM cms.nh_providers p WHERE ({where})"""
    return _ranked_by_org(inner, "value DESC NULLS LAST, subject_key")


def _companies() -> str:
    from app.boards import _ranked_by_org, norm_sql
    inner = f"""
        SELECT 'cms_company'::text AS subject_kind, c.key AS subject_key, c.name AS subject_name, {norm_sql('c.name')} AS subject_norm,
               '/care/company/' || c.key AS subject_url, NULL::text AS match, NULL::text AS ein, NULL::text AS org_name, NULL::text AS state,
               'CMS'::text AS form_type, NULL::int AS tax_year, NULL::bigint AS filing_id, NULL::bigint AS object_id,
               c.nursing_homes::numeric AS value, NULL::text AS org_url, 'https://data.cms.gov/provider-data/dataset/y2hd-n93e' AS source_url,
               c.beds, c.fines_total AS fines_d, c.hospitals, c.states
        FROM cms.companies c WHERE c.nursing_homes >= 2"""
    return _ranked_by_org(inner, "value DESC, subject_key")


def _hospitals() -> str:
    from app.boards import _ranked_by_org, norm_sql
    inner = f"""
        SELECT 'cms_hospital'::text AS subject_kind, h.ccn AS subject_key, h.name AS subject_name, {norm_sql('h.name')} AS subject_norm,
               '/care/hospitals/' || h.ccn AS subject_url, NULL::text AS match, NULL::text AS ein, h.legal_name AS org_name, h.state,
               'CMS'::text AS form_type, h.hac_year::int AS tax_year, NULL::bigint AS filing_id, NULL::bigint AS object_id,
               h.readm_penalized::numeric AS value, NULL::text AS org_url, 'https://www.medicare.gov/care-compare/details/hospital/' || h.ccn AS source_url,
               h.city, h.overall_rating, h.hospital_type
        FROM cms.hospitals h WHERE h.readm_penalized > 0"""
    return _ranked_by_org(inner, "value DESC, subject_key")


def cms_boards() -> list:
    from app.boards import Board, Column
    from app.cms import PUBLIC
    if not PUBLIC:
        return []
    kw = dict(per_org=True, forms=(), group=GROUP_NAME, kind="cms", year_label="Data year", org_label="Chain or legal entity",
              source_label="CMS Care Compare data", search=True, unit="facility")
    return [
        Board("care-nh-largest-fines", "Nursing homes with the largest fines", "Fined Care",
              "Nursing homes ranked by the total fines CMS has imposed on them.",
              f"Value = total fines in dollars in the current Care Compare penalties file. {SOURCE}",
              _nh("p.fines_total", "p.fines_total > 0"), Column("value", "Fines", "money"),
              [Column("fines", "Number of fines", "num?"), Column("overall_rating", "Stars", "num?"), Column("beds", "Beds", "num?"), Column("city", "City")],
              ["Fines are what CMS imposed; some are reduced or contested."], **kw),
        Board("care-nh-most-citations", "Nursing homes with the most inspection citations", "Cited Care",
              "Nursing homes ranked by the number of health inspection citations on record.",
              f"Value = health inspection citations in the current Care Compare deficiencies file (the last three inspection cycles). {SOURCE}",
              _nh("(SELECT count(*) FROM cms.nh_deficiencies d WHERE d.ccn = p.ccn)", "true"), Column("value", "Citations", "num"),
              [Column("fines_d", "Fines", "money?"), Column("overall_rating", "Stars", "num?"), Column("beds", "Beds", "num?"), Column("city", "City")],
              [], **kw),
        Board("care-companies-most-homes", "The owners of the most nursing homes", "Care Chains",
              "Companies listed as owners or managers of the most nursing homes.",
              f"Value = nursing homes in which the company is named as an owner or manager in CMS ownership records (exact normalized name). {SOURCE}",
              _companies(), Column("value", "Nursing homes", "num"),
              [Column("beds", "Beds", "num?"), Column("fines_d", "Fines", "money?"), Column("hospitals", "Hospitals", "num?"), Column("states", "States", "num?")],
              ["A company that owns through several named entities appears once per name."], **{**kw, "org_label": "Company"}),
        Board("care-hospitals-readmissions", "Hospitals with the most readmission measures above expected", "Back Again",
              "Hospitals ranked by how many Readmissions Reduction Program measures show more readmissions than expected.",
              f"Value = measures with an excess readmission ratio above 1 in the current Hospital Readmissions Reduction Program file. {SOURCE}",
              _hospitals(), Column("value", "Measures above expected", "num"),
              [Column("overall_rating", "Stars", "num?"), Column("hospital_type", "Type"), Column("city", "City")],
              ["The program covers six conditions and procedures, so the most a hospital can show is six."], **kw),
    ]


ALTERNATIVES = {
    "care-nh-largest-fines": ["Fined Care", "The Penalty Ward", "Nursing Home Fines"],
    "care-nh-most-citations": ["Cited Care", "Inspection Failures", "Citation Count"],
    "care-companies-most-homes": ["Care Chains", "Who Owns the Homes", "Chain of Care"],
    "care-hospitals-readmissions": ["Back Again", "Revolving Door", "Readmission Watch"],
}
