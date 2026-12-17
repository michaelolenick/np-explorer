"""Leaderboards for FCC radio licenses held by organizations (app/spectrum.py, loader/fcculs.py): the licensees with the most active licenses overall, in
private land mobile, in fixed microwave and the most granted in the last two years. Shown unless FCC_PUBLIC=0 (owner, 2026-12-17 data queue #10)."""

from __future__ import annotations

GROUP_NAME = "spectrum"
GROUP = {"title": "Radio licenses (FCC)", "subtitle": "Licenses",
         "definition": "Organizations ranked by the active FCC radio licenses they hold: all services, private land mobile and fixed microwave, and by new grants in the last two years."}
SOURCE = ("From the FCC's Universal Licensing System complete license databases (https://www.fcc.gov/wireless/data/public-access-files-database-downloads), public data of the U.S. "
          "government. Organizations only: licenses held by individuals are not loaded.")


def _licensees(value: str, where: str) -> str:
    from app.boards import _ranked_by_org, norm_sql
    inner = f"""
        SELECT 'fcc_licensee'::text AS subject_kind, e.ekey AS subject_key, e.name AS subject_name, {norm_sql('e.name')} AS subject_norm,
               '/spectrum/licensee/' || e.ekey AS subject_url, NULL::text AS match, NULL::text AS ein, e.frn AS org_name, e.state, 'FCC'::text AS form_type,
               extract(year FROM e.last_grant)::int AS tax_year, NULL::bigint AS filing_id, NULL::bigint AS object_id, ({value})::numeric AS value, NULL::text AS org_url,
               'https://www.fcc.gov/wireless/data/public-access-files-database-downloads' AS source_url,
               e.city, e.active, e.licenses, e.priv, e.micro, e.comm, e.cell, e.grants_2y
        FROM fcc.licensees e WHERE ({where})"""
    return _ranked_by_org(inner, "value DESC NULLS LAST, subject_key")


def spectrum_boards() -> list:
    from app.boards import Board, Column
    from app.spectrum import PUBLIC
    if not PUBLIC:
        return []
    kw = dict(per_org=True, forms=(), group=GROUP_NAME, kind="fcc", year_label="Latest grant", org_label="FRN",
              source_label="FCC ULS", search=True, unit="licensee")
    return [
        Board("spectrum-most-licenses", "The organizations holding the most active FCC radio licenses", "Spectrum Holders",
              "Organizations ranked by active FCC licenses across land mobile, cellular, microwave, paging and broadcast auxiliary services.",
              f"Value = licenses with status Active held by the licensee (grouped by FCC Registration Number). {SOURCE}",
              _licensees("e.active", "e.active > 0"), Column("value", "Active licenses", "num"),
              [Column("licenses", "All licenses", "num?"), Column("micro", "Microwave", "num?"), Column("priv", "Private land mobile", "num?"), Column("city", "City")],
              ["A licensee can appear under several FCC Registration Numbers; call-sign counts also reflect how a company chooses to license (one per site or one per system)."], **kw),
        Board("spectrum-most-land-mobile", "The organizations with the most private land mobile licenses", "Two-Way Radio Kings",
              "Organizations ranked by active private land mobile radio licenses, the two-way radio systems of utilities, railroads, schools and businesses.",
              f"Value = active licenses in the Private Land Mobile group. {SOURCE}",
              _licensees("e.priv", "e.priv > 0"), Column("value", "Private land mobile licenses", "num"),
              [Column("active", "All active licenses", "num?"), Column("comm", "Commercial land mobile", "num?"), Column("city", "City")],
              ["One system can be licensed as many call signs."], **kw),
        Board("spectrum-most-microwave", "The organizations with the most fixed microwave licenses", "Microwave Mavens",
              "Organizations ranked by active fixed microwave licenses, the point-to-point links that carry data and voice between towers and buildings.",
              f"Value = active licenses in the Fixed Microwave group. {SOURCE}",
              _licensees("e.micro", "e.micro > 0"), Column("value", "Microwave licenses", "num"),
              [Column("active", "All active licenses", "num?"), Column("cell", "Cellular", "num?"), Column("city", "City")],
              ["A license can cover several paths."], **kw),
        Board("spectrum-newest-grants", "The organizations granted the most FCC licenses in the last two years", "Fresh Licenses",
              "Organizations ranked by FCC licenses granted in the two years before the data was loaded.",
              f"Value = licenses with a grant date in the last 730 days, in the groups loaded. {SOURCE}",
              _licensees("e.grants_2y", "e.grants_2y > 0"), Column("value", "Licenses granted (2 years)", "num"),
              [Column("active", "Active licenses", "num?"), Column("licenses", "All licenses", "num?"), Column("city", "City")],
              ["Renewals do not count as grants."], **kw),
    ]


ALTERNATIVES = {
    "spectrum-most-licenses": ["Spectrum Holders", "License Hoarders", "Airwave Owners"],
    "spectrum-most-land-mobile": ["Two-Way Radio Kings", "Radio Network Giants", "Walkie-Talkie Titans"],
    "spectrum-most-microwave": ["Microwave Mavens", "Link Builders", "Point-to-Point Powers"],
    "spectrum-newest-grants": ["Fresh Licenses", "New Grants", "Recent Licensees"],
}
