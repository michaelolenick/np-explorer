"""Leaderboards for NHTSA vehicle safety data (app/nhtsa.py, loader/nhtsa.py): manufacturers with the most recall campaigns, the recalls covering the
most vehicles, and the models with the most owner complaints and the most deaths reported in complaints. Shown unless NHTSA_PUBLIC=0
(owner, 2026-12-17 data queue #7)."""

from __future__ import annotations

GROUP_NAME = "nhtsa"
GROUP = {"title": "Vehicle safety (NHTSA)", "subtitle": "Recalls",
         "definition": "The manufacturers with the most vehicle recall campaigns, the recalls that covered the most vehicles, and the models with the "
                       "most owner complaints and deaths reported in them, from NHTSA's recall, investigation and complaint files."}
SOURCE = ("From the National Highway Traffic Safety Administration's flat files (https://www.nhtsa.gov/nhtsa-datasets-and-apis), public data of the U.S. "
          "government. Complaints are reports from vehicle owners, not findings by NHTSA.")


def _mfrs(value: str, where: str) -> str:
    from app.boards import _ranked_by_org, norm_sql
    inner = f"""
        SELECT 'nhtsa_mfr'::text AS subject_kind, m.key AS subject_key, m.name AS subject_name, {norm_sql('m.name')} AS subject_norm,
               '/nhtsa/manufacturer/' || m.key AS subject_url, NULL::text AS match, NULL::text AS ein, NULL::text AS org_name, NULL::text AS state,
               'NHTSA'::text AS form_type, extract(year FROM m.last_recall)::int AS tax_year, NULL::bigint AS filing_id, NULL::bigint AS object_id,
               ({value})::numeric AS value, NULL::text AS org_url, 'https://www.nhtsa.gov/nhtsa-datasets-and-apis' AS source_url,
               m.campaigns, m.units, m.complaints, m.deaths, m.investigations
        FROM nhtsa.manufacturers m WHERE ({where})"""
    return _ranked_by_org(inner, "value DESC NULLS LAST, subject_key")


def _recalls() -> str:
    from app.boards import _ranked_by_org, norm_sql
    inner = f"""
        SELECT 'nhtsa_recall'::text AS subject_kind, c.campno AS subject_key, c.campno || ' ' || coalesce(left(c.defect, 90), '') AS subject_name,
               {norm_sql('c.campno')} AS subject_norm, '/nhtsa/recall/' || c.campno AS subject_url, NULL::text AS match, NULL::text AS ein, c.mfr_name AS org_name,
               NULL::text AS state, 'NHTSA'::text AS form_type, extract(year FROM c.received)::int AS tax_year, NULL::bigint AS filing_id, NULL::bigint AS object_id,
               c.units::numeric AS value, NULL::text AS org_url, 'https://www.nhtsa.gov/recalls?nhtsaId=' || c.campno AS source_url,
               c.received, c.year_min, c.year_max
        FROM nhtsa.campaigns c WHERE c.units > 0"""
    return _ranked_by_org(inner, "value DESC, subject_key")


def _models(value: str, where: str) -> str:
    from app.boards import _ranked_by_org, norm_sql
    inner = f"""
        SELECT 'nhtsa_model'::text AS subject_kind, m.make || '/' || m.model AS subject_key, m.make || ' ' || m.model AS subject_name,
               {norm_sql("m.make || ' ' || m.model")} AS subject_norm, '/nhtsa/model/' || replace(m.make, '/', '%2F') || '/' || m.model AS subject_url, NULL::text AS match,
               NULL::text AS ein, NULL::text AS org_name, NULL::text AS state, 'NHTSA'::text AS form_type, m.year_max AS tax_year, NULL::bigint AS filing_id,
               NULL::bigint AS object_id, ({value})::numeric AS value, NULL::text AS org_url, 'https://www.nhtsa.gov/nhtsa-datasets-and-apis' AS source_url,
               m.complaints, m.crashes, m.fires, m.injuries, m.deaths, m.recalls, m.year_min
        FROM nhtsa.models m WHERE ({where})"""
    return _ranked_by_org(inner, "value DESC, subject_key")


def nhtsa_boards() -> list:
    from app.boards import Board, Column
    from app.nhtsa import PUBLIC
    if not PUBLIC:
        return []
    kw = dict(per_org=True, forms=(), group=GROUP_NAME, kind="nhtsa", year_label="Latest year", org_label="Manufacturer",
              source_label="NHTSA data", search=True, unit="record")
    return [
        Board("nhtsa-manufacturers-most-recalls", "The manufacturers with the most vehicle recall campaigns", "Recall Kings",
              "Vehicle, equipment and tire makers ranked by the number of safety recall campaigns filed with NHTSA since 1967.",
              f"Value = recall campaigns whose Part 573 report was filed by the manufacturer (exact normalized name). {SOURCE}",
              _mfrs("m.campaigns", "m.campaigns > 0"), Column("value", "Recall campaigns", "num"),
              [Column("units", "Potential units affected", "num?"), Column("complaints", "Complaints", "num?"), Column("investigations", "Investigations", "num?")],
              ["A manufacturer under several names appears once per name; one recall can cover millions of vehicles or only a few."], **kw),
        Board("nhtsa-recalls-most-vehicles", "The recalls that covered the most vehicles", "Millions Recalled",
              "Recall campaigns ranked by the potential number of vehicles or parts affected.",
              f"Value = potential number of units affected, as reported in the manufacturer's Part 573 report. {SOURCE}",
              _recalls(), Column("value", "Units affected", "num"),
              [Column("received", "Report received"), Column("year_min", "First model year", "num?"), Column("year_max", "Last model year", "num?")],
              ["Parts such as tires or airbags can be counted as units rather than vehicles."], **kw),
        Board("nhtsa-models-most-complaints", "The models with the most owner complaints", "Most Complained About",
              "Makes and models ranked by the number of owner complaints filed with NHTSA.",
              f"Value = complaints in NHTSA's complaint file for the make and model, all model years. {SOURCE}",
              _models("m.complaints", "m.complaints > 0"), Column("value", "Complaints", "num"),
              [Column("deaths", "Deaths", "num?"), Column("injuries", "Injuries", "num?"), Column("recalls", "Recalls", "num?"), Column("fires", "Fires", "num?")],
              ["Popular models have more owners to complain; the count is not a rate."], **{**kw, "org_label": "Make"}),
        Board("nhtsa-models-most-deaths", "The models with the most deaths reported in complaints", "Deadly Reports",
              "Makes and models ranked by the deaths owners reported in their complaints to NHTSA.",
              f"Value = deaths reported in the complaint file for the make and model, all model years; a death in a complaint is the complainant's report, not a finding that the vehicle caused it. {SOURCE}",
              _models("m.deaths", "m.deaths > 0"), Column("value", "Deaths reported", "num"),
              [Column("complaints", "Complaints", "num?"), Column("crashes", "Crashes", "num?"), Column("recalls", "Recalls", "num?")],
              ["Complaints do not establish cause, and one crash can be reported by several people."], **{**kw, "org_label": "Make"}),
    ]


ALTERNATIVES = {
    "nhtsa-manufacturers-most-recalls": ["Recall Kings", "Serial Recallers", "Most Recalls"],
    "nhtsa-recalls-most-vehicles": ["Millions Recalled", "Biggest Recalls", "Recall Giants"],
    "nhtsa-models-most-complaints": ["Most Complained About", "Lemon List", "Complaint Magnets"],
    "nhtsa-models-most-deaths": ["Deadly Reports", "Fatal Complaints", "Death Reports"],
}
