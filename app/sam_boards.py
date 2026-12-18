"""Leaderboards for SAM.gov registered organizations (app/sam.py, loader/sam.py), ranked by the federal prime awards (USAspending, matched by UEI) they received:
all registered organizations, 8(a) firms, HUBZone firms, woman-owned small businesses and service-disabled veteran-owned businesses. Shown unless SAM_PUBLIC=0."""

from __future__ import annotations

GROUP_NAME = "sam"
GROUP = {"title": "Federal contractor registry (SAM)", "subtitle": "SAM.gov",
         "definition": "Organizations registered in SAM.gov ranked by the federal grants and contracts they have received, overall and by certification: 8(a), HUBZone, woman-owned and service-disabled veteran-owned."}
SOURCE = ("From the SAM.gov public entity extract (https://sam.gov/data-services/Entity%20Registration/Public%20V2, U.S. General Services Administration) joined by Unique "
          "Entity ID to USAspending prime awards (obligations since fiscal 2007, grants, loans, other assistance and contracts together). Business types are self-reported in SAM.gov.")


def _entities(where: str) -> str:
    from app.boards import _ranked_by_org, norm_sql
    inner = f"""
        SELECT 'sam_entity'::text AS subject_kind, e.uei AS subject_key, e.name AS subject_name, {norm_sql('e.name')} AS subject_norm,
               '/federal-contractors/' || e.uei AS subject_url, NULL::text AS match, NULL::text AS ein, e.cage AS org_name, e.state, 'SAM'::text AS form_type,
               t.last_fy::int AS tax_year, NULL::bigint AS filing_id, NULL::bigint AS object_id, t.total AS value, NULL::text AS org_url,
               'https://sam.gov/entity/' || e.uei || '/coreData' AS source_url, e.city, t.n_awards, t.total_3y, e.status
        FROM sam.entities e JOIN sam.fed_totals t ON t.uei = e.uei WHERE e.status = 'A' AND t.total > 0 AND ({where})"""
    return _ranked_by_org(inner, "value DESC NULLS LAST, subject_key")


def sam_boards() -> list:
    from app.boards import Board, Column
    from app.sam import PUBLIC
    if not PUBLIC:
        return []
    kw = dict(per_org=True, forms=(), group=GROUP_NAME, kind="sam", year_label="Last award year", org_label="CAGE code",
              source_label="SAM.gov and USAspending", search=True, unit="organization")
    cols = [Column("n_awards", "Awards", "num?"), Column("total_3y", "Last 3 fiscal years", "money?"), Column("city", "City")]
    spec = [
        ("sam-biggest-registrants", "The registered organizations that have received the most federal money", "Federal Fortune 500",
         "Active SAM.gov registrants ranked by all federal grants, loans and contracts received since fiscal 2007.", "true", "Federal awards"),
        ("sam-8a-biggest", "The biggest federal award recipients among 8(a) program firms", "Eight-A Giants",
         "Active registrants certified in the SBA 8(a) business development program, ranked by federal money received.", "position('A6' in e.biz_types) > 0", "Federal awards"),
        ("sam-hubzone-biggest", "The biggest federal award recipients among HUBZone firms", "HUBZone Heavyweights",
         "Active registrants certified as SBA HUBZone firms, ranked by federal money received.", "position('XX' in e.biz_types) > 0", "Federal awards"),
        ("sam-woman-owned-biggest", "The biggest federal award recipients among woman-owned small businesses", "Women at the Top",
         "Active registrants that report being woman-owned small businesses, ranked by federal money received.",
         "position('8W' in e.biz_types) > 0 OR position('8E' in e.biz_types) > 0", "Federal awards"),
        ("sam-veteran-biggest", "The biggest federal award recipients among service-disabled veteran-owned businesses", "Veteran Contractors",
         "Active registrants that report being service-disabled veteran-owned businesses, ranked by federal money received.", "position('QF' in e.biz_types) > 0", "Federal awards"),
    ]
    return [Board(slug, title, sub, d, f"Value = total federal prime award obligations to the UEI since fiscal 2007. {SOURCE}", _entities(w),
                  Column("value", lab, "money"), cols, ["Money is counted where it lands first: a prime contractor shows awards it passes to subcontractors."], **kw)
            for slug, title, sub, d, w, lab in spec]


ALTERNATIVES = {
    "sam-biggest-registrants": ["Federal Fortune 500", "Uncle Sam's Vendors", "Top of the Registry"],
    "sam-8a-biggest": ["Eight-A Giants", "Program Graduates", "8(a) Leaders"],
    "sam-hubzone-biggest": ["HUBZone Heavyweights", "Zone Winners", "Opportunity Zone Contractors"],
    "sam-woman-owned-biggest": ["Women at the Top", "Woman-Owned Winners", "Leading Ladies of Contracting"],
    "sam-veteran-biggest": ["Veteran Contractors", "Service Disabled Winners", "Veteran Vendors"],
}
