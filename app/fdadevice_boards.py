"""Leaderboards for FDA medical devices (app/fdadevice.py, loader/fdadevice.py): the firms with the most 510(k) clearances, the most Class I
recall events, the device types with the most recalls and the longest 510(k) reviews. Shown unless FDADEVICE_PUBLIC=0 (owner, 2026-12-17 data queue #4)."""

from __future__ import annotations

GROUP_NAME = "devices"
GROUP = {"title": "Medical devices (FDA)", "subtitle": "Devices",
         "definition": "The firms with the most FDA 510(k) clearances and the most Class I device recalls, the device types recalled most often "
                       "and the longest 510(k) reviews, from the FDA's openFDA device data."}
SOURCE = ("From the U.S. Food and Drug Administration's openFDA device data (https://open.fda.gov/apis/device/): the 510(k) database, the "
          "Medical Device Recall database and the Enforcement Report, public data of the U.S. government.")


def _firms(value: str, where: str, order: str = "value DESC NULLS LAST, subject_key") -> str:
    from app.boards import _ranked_by_org, norm_sql
    inner = f"""
        SELECT 'fda_firm'::text AS subject_kind, f.key AS subject_key, f.name AS subject_name, {norm_sql('f.name')} AS subject_norm,
               '/devices/company/' || f.key AS subject_url, NULL::text AS match, NULL::text AS ein, NULL::text AS org_name, f.state,
               'FDA'::text AS form_type, extract(year FROM coalesce(f.last_recall, f.last_clearance))::int AS tax_year, NULL::bigint AS filing_id,
               NULL::bigint AS object_id, ({value})::numeric AS value, NULL::text AS org_url,
               'https://open.fda.gov/apis/device/' AS source_url,
               f.clearances, f.recall_events, f.class1_events, f.recall_products
        FROM fdadevice.firms f WHERE ({where})"""
    return _ranked_by_org(inner, order)


def _codes() -> str:
    from app.boards import _ranked_by_org, norm_sql
    inner = f"""
        SELECT 'fda_code'::text AS subject_kind, p.code AS subject_key, p.device_name AS subject_name, {norm_sql('p.device_name')} AS subject_norm,
               '/devices/code/' || p.code AS subject_url, NULL::text AS match, NULL::text AS ein, NULL::text AS org_name, NULL::text AS state,
               'FDA'::text AS form_type, NULL::int AS tax_year, NULL::bigint AS filing_id, NULL::bigint AS object_id,
               p.recalls::numeric AS value, NULL::text AS org_url,
               'https://www.accessdata.fda.gov/scripts/cdrh/cfdocs/cfpcd/classification.cfm?search=' || p.code AS source_url,
               p.clearances, p.device_class, p.specialty
        FROM fdadevice.product_codes p WHERE p.recalls > 0"""
    return _ranked_by_org(inner, "value DESC, subject_key")


def _reviews() -> str:
    from app.boards import _ranked_by_org, norm_sql
    inner = f"""
        SELECT 'fda_510k'::text AS subject_kind, c.k_number AS subject_key, c.device_name AS subject_name, {norm_sql('c.device_name')} AS subject_norm,
               '/devices/clearance/' || c.k_number AS subject_url, NULL::text AS match, NULL::text AS ein, c.applicant AS org_name, c.state,
               'FDA'::text AS form_type, extract(year FROM c.decision_date)::int AS tax_year, NULL::bigint AS filing_id, NULL::bigint AS object_id,
               c.review_days::numeric AS value, NULL::text AS org_url,
               'https://www.accessdata.fda.gov/scripts/cdrh/cfdocs/cfpmn/pmn.cfm?ID=' || c.k_number AS source_url,
               c.decision, c.product_code, c.date_received
        FROM fdadevice.clearances c WHERE c.review_days IS NOT NULL AND c.review_days > 0 AND c.decision_code IN ('SESE', 'SESK', 'SESU', 'SEKD')"""
    return _ranked_by_org(inner, "value DESC, subject_key")


def fdadevice_boards() -> list:
    from app.boards import Board, Column
    from app.fdadevice import PUBLIC
    if not PUBLIC:
        return []
    kw = dict(per_org=True, forms=(), group=GROUP_NAME, kind="fdadevice", year_label="Latest year", org_label="Applicant",
              source_label="FDA openFDA device data", search=True, unit="record")
    return [
        Board("devices-most-clearances", "The firms with the most 510(k) clearances", "Cleared and Counting",
              "Firms ranked by the number of 510(k) premarket notifications decided in their name since 1976.",
              f"Value = 510(k) decisions with the firm as applicant (exact normalized name). {SOURCE}",
              _firms("f.clearances", "f.clearances > 0"), Column("value", "Clearances", "num"),
              [Column("recall_events", "Recall events", "num?"), Column("class1_events", "Class I recalls", "num?"), Column("state", "State")],
              ["Every decision counts, including ones that were not substantially equivalent; a company under several names appears once per name."], **kw),
        Board("devices-most-class1-recalls", "The firms with the most Class I device recalls", "Most Serious Recalls",
              "Firms ranked by the number of Class I recall events, the FDA's most serious class: a reasonable chance of serious injury or death.",
              f"Value = distinct recall events in the Enforcement Report classified Class I for the recalling firm (exact normalized name). {SOURCE}",
              _firms("f.class1_events", "f.class1_events > 0"), Column("value", "Class I recall events", "num"),
              [Column("recall_events", "All recall events", "num?"), Column("recall_products", "Recalled products", "num?"), Column("clearances", "Clearances", "num?"), Column("state", "State")],
              ["Classes come from the FDA Enforcement Report; recalls the report does not list have no class and are not counted."], **{**kw, "org_label": "Recalling firm"}),
        Board("devices-most-recalled-types", "The device types recalled most often", "Recalled Again",
              "Device types (FDA product codes) ranked by the number of recall events.",
              f"Value = distinct recall events for products with the product code. {SOURCE}",
              _codes(), Column("value", "Recall events", "num"),
              [Column("clearances", "Clearances", "num?"), Column("device_class", "Device class"), Column("specialty", "Specialty")],
              ["A recall event with several products counts once per product code."], **kw),
        Board("devices-longest-reviews", "The longest 510(k) reviews", "Waiting on the FDA",
              "510(k) clearances that took the most days from receipt to a substantially equivalent decision.",
              f"Value = days from the date received to the decision date for decisions of substantial equivalence. {SOURCE}",
              _reviews(), Column("value", "Days", "num"),
              [Column("decision", "Decision"), Column("product_code", "Product code")],
              ["The clock includes the time the applicant took to answer FDA's requests for more information."], **kw),
    ]


ALTERNATIVES = {
    "devices-most-clearances": ["Cleared and Counting", "The 510(k) Machines", "Serial Clearers"],
    "devices-most-class1-recalls": ["Most Serious Recalls", "Class I Club", "Dangerous Devices"],
    "devices-most-recalled-types": ["Recalled Again", "Repeat Recalls", "Device Type Recalls"],
    "devices-longest-reviews": ["Waiting on the FDA", "Slow Clearance", "Longest Reviews"],
}
