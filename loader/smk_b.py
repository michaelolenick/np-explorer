"""Sitemap kinds, group B: politics, lobbying, FARA, energy, EPA, GLEIF, MAIB, recalls, property, press, business registry.

Every record page of these types, final canonical URL only (see loader/smkind.py for the contract). People-named
pages (FEC donors, lobbyists, FARA registrants with short-form people, ...) leave out anything on the suppression
list (suppressed_people, by normalized name and by person id).
"""

from __future__ import annotations

from urllib.parse import quote

from app import slugs
from loader.smkind import Kind

# Normalized names on the suppression list; `{col}` is a normalized-name expression in the kind's SQL.
SUPP = "(SELECT name_norm FROM suppressed_people WHERE active)"
SUPP_IDS = "(SELECT person_id FROM suppressed_people WHERE active AND person_id IS NOT NULL)"


def _alnum(col: str) -> str:
    """A name column reduced to lower-case words, comparable to suppressed_people.name_norm (best effort)."""
    return f"btrim(regexp_replace(lower({col}), '[^a-z0-9]+', ' ', 'g'))"


def _q(s: str) -> str:
    return quote(str(s), safe="")


def _lit(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def _date(sql: str) -> str:
    return sql


FEC_LOADED = "SELECT max(finished)::date FROM fec_runs WHERE status = 'done'"
LDA_LOADED = "SELECT max(dt_posted)::date FROM lda_filings WHERE dt_posted <= now()"
FARA_LOADED = "SELECT max(loaded)::date FROM fara_registrants"
FERC_LOADED = "SELECT max(last_filed) FROM ferc.dockets WHERE last_filed <= current_date"
PUC_LOADED = "SELECT max(fetched)::date FROM puc.dockets"
EPA_LOADED = "SELECT max(status_date) FROM epa.cases WHERE status_date <= current_date"
GLEIF_LOADED = "SELECT max(updated)::date FROM gleif.entities WHERE updated ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}'"
MAIB_LOADED = "SELECT max(fetched)::date FROM maib.documents"
RECALL_LOADED = "SELECT max(last_recall) FROM food_recall_firms WHERE last_recall <= current_date"
PROPERTY_LOADED = "SELECT max(computed)::date FROM property.cluster_summary"
PRESS_LOADED = "SELECT max(first_seen)::date FROM press.releases"
BIZ_LOADED = "SELECT max(loaded)::date FROM biz_entities"

try:
    from loader.maib_reasons import REASONS as _REASONS
    _REASON_SLUGS = [r[0] for r in _REASONS]
except Exception:  # noqa: BLE001 - module not there: no reason pages
    _REASON_SLUGS = []
_REASON_ARRAY = "ARRAY[" + ",".join(_lit(s) for s in _REASON_SLUGS) + "]::text[]" if _REASON_SLUGS else "ARRAY[]::text[]"

N_CLIENT = _alnum("coalesce(client_name, '')")
N_FIRM = _alnum("coalesce(registrant_name, '')")
N_NAME = _alnum("coalesce(name, '')")
N_FARA = _alnum("coalesce(s.first_name, '') || ' ' || coalesce(s.last_name, '')")

KINDS = [
    # ---- politics (FEC)
    Kind("politics-committee",
         f"""SELECT DISTINCT ON (c.cmte_id) c.cmte_id, c.name, c.cmte_id AS xkey, NULL::date AS moddate, c.cmte_id AS sk
             FROM fec_committees c WHERE c.cmte_id ~ '^C[0-9]{{8}}$' ORDER BY c.cmte_id, c.cycle DESC""",
         lambda r: slugs.canonical("committee", r[0], r[1]), requires=("fec_committees",), xkind="fec_committee",
         fallback=FEC_LOADED),
    Kind("politics-donor",
         f"""SELECT coalesce(t.zip5, '00000') AS zip5, t.name_norm, coalesce(t.zip5, '00000') || ':' || t.name_norm AS xkey,
                    NULL::date AS moddate, coalesce(t.zip5, '00000') || ':' || t.name_norm AS sk
             FROM (SELECT DISTINCT name_norm, zip5 FROM fec_donor_totals) t
             WHERE t.name_norm ~ '^[a-z0-9]+( [a-z0-9]+)*$' AND length(t.name_norm) BETWEEN 3 AND 120
               AND (t.zip5 IS NULL OR t.zip5 ~ '^[0-9]{{5}}$') AND t.name_norm NOT IN {SUPP}""",
         lambda r: "/politics/donor/{}/{}".format(r[0], r[1].replace(" ", "-")), requires=("fec_donor_totals",),
         xkind="fec_donor", fallback=FEC_LOADED),

    # ---- lobbying (LDA)
    Kind("lobbying-client",
         f"""SELECT client_id, client_name, client_id::text AS xkey, dt_posted::date AS moddate, client_id AS sk
             FROM (SELECT DISTINCT ON (client_id) client_id, client_name, dt_posted FROM lda_filings
                   WHERE client_id IS NOT NULL ORDER BY client_id, dt_posted DESC NULLS LAST) x
             WHERE {N_CLIENT} NOT IN {SUPP}""",
         lambda r: slugs.canonical("client", r[0], r[1]), requires=("lda_filings",), xkind="lda_client", fallback=LDA_LOADED),
    Kind("lobbying-firm",
         f"""SELECT registrant_id, registrant_name, registrant_id::text AS xkey, dt_posted::date AS moddate, registrant_id AS sk
             FROM (SELECT DISTINCT ON (registrant_id) registrant_id, registrant_name, dt_posted FROM lda_filings
                   WHERE registrant_id IS NOT NULL ORDER BY registrant_id, dt_posted DESC NULLS LAST) x
             WHERE {N_FIRM} NOT IN {SUPP}""",
         lambda r: slugs.canonical("firm", r[0], r[1]), requires=("lda_filings",), xkind="lda_registrant", fallback=LDA_LOADED),
    Kind("lobbying-lobbyist",
         f"""SELECT lobbyist_id, name, lobbyist_id::text AS xkey, dt_posted::date AS moddate, lobbyist_id AS sk
             FROM (SELECT DISTINCT ON (x.lobbyist_id) x.lobbyist_id, x.name, f.dt_posted
                   FROM lda_activity_lobbyists x JOIN lda_filings f ON f.filing_uuid = x.filing_uuid
                   ORDER BY x.lobbyist_id, f.dt_posted DESC NULLS LAST) y
             WHERE lobbyist_id NOT IN (SELECT lobbyist_id FROM lda_activity_lobbyists WHERE name_norm IN {SUPP})
               AND {N_NAME} NOT IN {SUPP}
               AND lobbyist_id NOT IN (SELECT l.lobbyist_id FROM lda_person_links l
                                       JOIN suppressed_people s ON s.active AND s.person_id = l.cluster_id)""",
         lambda r: slugs.canonical("lobbyist", r[0], r[1]), requires=("lda_activity_lobbyists", "lda_filings", "lda_person_links"),
         xkind="lda_lobbyist", fallback=LDA_LOADED),

    # ---- FARA (the registrant page is the only FARA record page; its short-form people are checked against the list)
    Kind("fara-registrant",
         f"""SELECT r.reg_number, r.reg_number AS xkey, coalesce(r.termination_date, r.registration_date) AS moddate,
                    lpad(r.reg_number, 8, '0') AS sk
             FROM fara_registrants r
             WHERE r.reg_number ~ '^[0-9]{{1,8}}$'
               AND NOT EXISTS (SELECT 1 FROM fara_short_forms s
                               WHERE s.reg_number = r.reg_number
                                 AND {N_FARA} IN {SUPP})""",
         lambda r: f"/fara/registrant/{r[0]}", requires=("fara_registrants", "fara_short_forms"), xkind="fara_registrant",
         fallback=FARA_LOADED),

    # ---- energy: FERC dockets and parties, state PUC dockets
    Kind("energy-docket",
         """SELECT base, base AS xkey, last_filed AS moddate, base AS sk FROM ferc.dockets
            WHERE base ~ '^[A-Za-z0-9._-]{2,30}$'""",
         lambda r: f"/energy/docket/{_q(r[0])}", requires=("ferc.dockets",), fallback=FERC_LOADED),
    Kind("energy-party",
         f"""SELECT norm, norm AS xkey, last_filed AS moddate, norm AS sk FROM ferc.parties
             WHERE norm IS NOT NULL AND norm <> '' AND length(norm) <= 300 AND norm !~ '[/%?#\\\\]'
               AND norm NOT IN {SUPP}""",
         lambda r: f"/energy/party/{_q(r[0])}", requires=("ferc.parties",), xkind="ferc_party", fallback=FERC_LOADED),
    Kind("energy-puc-state",
         """SELECT upper(state), NULL::text AS xkey, loaded::date AS moddate, upper(state) AS sk FROM puc.sources
            WHERE state ~ '^[A-Za-z]{2}$'""",
         lambda r: f"/energy/puc/{r[0]}", requires=("puc.sources", "puc.dockets"), fallback=PUC_LOADED),
    Kind("energy-puc-docket",
         """SELECT d.state, d.docket, NULL::text AS xkey, coalesce(d.closed, d.filed, d.fetched::date) AS moddate,
                   d.state || '/' || d.docket AS sk
            FROM puc.dockets d JOIN puc.sources s USING (state)
            WHERE d.state ~ '^[A-Z]{2}$' AND d.docket ~ '^[A-Za-z0-9._-]{1,40}$'""",
         lambda r: f"/energy/puc/{r[0]}/{_q(r[1])}", requires=("puc.dockets", "puc.sources"), fallback=PUC_LOADED),

    # ---- EPA enforcement
    Kind("epa-case",
         """SELECT activity_id, NULL::text AS xkey, status_date AS moddate, activity_id AS sk FROM epa.cases
            WHERE activity_id ~ '^[0-9A-Za-z_.-]{1,40}$'""",
         lambda r: f"/epa/case/{_q(r[0])}", requires=("epa.cases",), fallback=EPA_LOADED),
    Kind("epa-company",
         f"""SELECT name_norm, name_norm AS xkey, greatest(make_date(last_year, 1, 1), NULL) AS moddate, name_norm AS sk
             FROM epa.defendant_totals
             WHERE name_norm IS NOT NULL AND name_norm <> '' AND length(name_norm) <= 200 AND name_norm !~ '[/%?#\\\\]'
               AND name_norm NOT IN {SUPP}""",
         lambda r: f"/epa/company/{_q(r[0])}", requires=("epa.defendant_totals",), xkind="epa_defendant", fallback=EPA_LOADED),
    Kind("epa-facility",
         """SELECT registry_id, registry_id AS xkey,
                   nullif(greatest(last_inspection, last_informal, last_formal, last_penalty), NULL) AS moddate, registry_id AS sk
            FROM epa.facilities WHERE registry_id ~ '^[0-9]{6,15}$'""",
         lambda r: f"/epa/facility/{r[0]}", requires=("epa.facilities",), xkind="epa_facility", fallback=EPA_LOADED),

    # ---- GLEIF legal entities
    Kind("gleif-lei",
         """SELECT lei, lei AS xkey, CASE WHEN updated ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}' THEN left(updated, 10)::date END AS moddate,
                   lei AS sk
            FROM gleif.entities WHERE lei ~ '^[0-9A-Z]{20}$'""",
         lambda r: f"/gleif/lei/{r[0]}", requires=("gleif.entities",), xkind="gleif", fallback=GLEIF_LOADED),

    # ---- MAIB marine accidents
    Kind("maib-occurrence",
         """SELECT occurrence_id, NULL::text AS xkey, coalesce(occurrence_record_modified_on, last_updated_at, local_date_main_event)::date AS moddate,
                   occurrence_id AS sk
            FROM maib.occurrences WHERE occurrence_id ~ '^[0-9a-f-]{36}$'""",
         lambda r: f"/maib/occurrence/{r[0]}", requires=("maib.occurrences",), fallback=MAIB_LOADED),
    Kind("maib-report",
         """SELECT slug, slug AS xkey, coalesce(published::date, date_of_occurrence) AS moddate, slug AS sk FROM maib.documents
            WHERE slug ~ '^[a-z0-9-]+$' AND length(slug) <= 300""",
         lambda r: f"/maib/report/{r[0]}", requires=("maib.documents",), xkind="maib_report", fallback=MAIB_LOADED),
    Kind("maib-reason",
         f"""SELECT r.reason, NULL::text AS xkey, max(coalesce(d.published::date, d.date_of_occurrence)) AS moddate, r.reason AS sk
             FROM maib.document_reasons r JOIN maib.documents d USING (link)
             WHERE d.slug IS NOT NULL AND r.reason = ANY({_REASON_ARRAY}) GROUP BY r.reason""",
         lambda r: f"/maib/reason/{r[0]}", requires=("maib.document_reasons", "maib.documents"), fallback=MAIB_LOADED),
    Kind("maib-entity",
         """SELECT e.kind, e.name_key, NULL::text AS xkey, max(coalesce(d.published::date, d.date_of_occurrence)) AS moddate,
                   e.kind || '/' || e.name_key AS sk
            FROM maib.entities e JOIN maib.documents d USING (link)
            WHERE e.kind IN ('vessel', 'company') AND e.name_key IS NOT NULL AND e.name_key <> ''
            GROUP BY e.kind, e.name_key""",
         lambda r: f"/maib/entity/{r[0]}/{quote(r[1], safe='/')}", requires=("maib.entities", "maib.documents"),
         fallback=MAIB_LOADED),

    # ---- food recalls: every recalling firm
    Kind("recall-firm",
         """SELECT firm_id, name, firm_id AS xkey, last_recall AS moddate, firm_id AS sk FROM food_recall_firms
            WHERE firm_id ~ '^[0-9a-f]{10}$'""",
         lambda r: slugs.canonical("recallfirm", r[0], r[1]), requires=("food_recall_firms",), xkind="recallfirm",
         fallback=RECALL_LOADED),

    # ---- property (LLC buyers, networks, counties)
    Kind("property-llc",
         """SELECT grantee_norm, grantee_norm AS xkey, max(sale_date) AS moddate, grantee_norm AS sk FROM property.deals
            WHERE grantee_kind IN ('llc', 'corp', 'lp') AND grantee_norm IS NOT NULL AND grantee_norm <> ''
              AND grantee_norm = upper(btrim(regexp_replace(grantee_norm, '\\s+', ' ', 'g'))) AND length(grantee_norm) <= 200
              AND grantee_norm !~ '[/%?#\\\\]'
            GROUP BY grantee_norm""",
         lambda r: f"/property/llc/{_q(r[0])}", requires=("property.deals",), xkind="property_llc", fallback=PROPERTY_LOADED),
    Kind("property-network",
         """SELECT cluster_id, NULL::text AS xkey, last_sale AS moddate, cluster_id AS sk FROM property.cluster_summary
            WHERE cluster_id ~ '^[0-9a-f]{12}$'""",
         lambda r: f"/property/network/{r[0]}", requires=("property.cluster_summary",), fallback=PROPERTY_LOADED),
    Kind("property-county",
         """SELECT county, NULL::text AS xkey, max(sale_date) AS moddate, county AS sk FROM property.deals
            WHERE county IS NOT NULL AND county <> '' AND sale_date >= '2020-01-01'
              AND ((grantee_kind IN ('llc','corp','lp') AND ptype ILIKE 'Vacant%')
                   OR grantee_norm ~ '(GOOGLE|META PLATFORMS|AMAZON|MICROSOFT|ORACLE)')
            GROUP BY county""",
         lambda r: f"/property/county/{_q(r[0])}", requires=("property.deals",), fallback=PROPERTY_LOADED),

    # ---- press releases
    Kind("press-org",
         """SELECT org_norm, NULL::text AS xkey, max(coalesce(published, first_seen))::date AS moddate, org_norm AS sk
            FROM press.releases WHERE NOT hidden AND org_norm IS NOT NULL AND org_norm <> '' AND org_norm !~ '[/%?#\\\\]'
            GROUP BY org_norm""",
         lambda r: f"/press/org/{_q(r[0])}", requires=("press.releases",), fallback=PRESS_LOADED),
    Kind("press-release",
         """SELECT id, NULL::text AS xkey, coalesce(published, first_seen)::date AS moddate, id AS sk FROM press.releases
            WHERE NOT hidden""",
         lambda r: f"/press/release/{r[0]}", requires=("press.releases",), fallback=PRESS_LOADED),

    # ---- state business registries (33 million entities); entities with a suppressed person are left out
    Kind("business",
         f"""SELECT e.state, e.entity_id, e.state || ':' || e.entity_id AS xkey, e.loaded::date AS moddate,
                    e.state || ':' || e.entity_id AS sk
             FROM biz_entities e
             WHERE e.state ~ '^[A-Z]{{2}}$' AND e.entity_id !~ '[/%?#\\\\]' AND e.entity_id <> '' AND e.entity_id !~ '^\\s|\\s$'
               AND NOT EXISTS (SELECT 1 FROM biz_people p WHERE p.state = e.state AND p.entity_id = e.entity_id
                               AND p.name_norm IN {SUPP})""",
         lambda r: f"/business/{r[0]}/{_q(r[1])}", requires=("biz_entities", "biz_people"), xkind="biz", fallback=BIZ_LOADED),
]


def _static() -> list[str]:
    out = []
    try:
        from app.recalls import CATEGORIES
        out += [f"/recalls/{s}" for s in CATEGORIES]
    except Exception:  # noqa: BLE001
        pass
    out += ["/politics", "/politics/donors", "/lobbying", "/maib", "/maib/occurrences", "/maib/entities", "/maib/reports",
            "/maib/reasons", "/property", "/property/buyers", "/property/networks", "/press", "/press/sources", "/business"]
    return out


STATIC = _static()
