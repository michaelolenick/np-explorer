"""Leaderboards for the FDA Orange Book (app/orangebook.py, loader/orangebook.py): drugs with the most listed patents and the longest remaining
protection, and the companies with the most listed patents and products. Shown unless ORANGEBOOK_PUBLIC=0 (owner, 2026-12-17 data queue #5)."""

from __future__ import annotations

GROUP_NAME = "orangebook"
GROUP = {"title": "Drug patents (FDA Orange Book)", "subtitle": "Orange Book",
         "definition": "Drugs with the most patents listed for them, the drugs protected longest, and the companies holding the most listed "
                       "patents and drug products, from the FDA Orange Book."}
SOURCE = ("From the FDA Orange Book data files (https://www.fda.gov/drugs/drug-approvals-and-databases/orange-book-data-files), public data of the "
          "U.S. government. Listings are submitted by the application holders and are not verified by the FDA.")


def _apps(value: str, where: str, order: str = "value DESC NULLS LAST, subject_key") -> str:
    from app.boards import _ranked_by_org, norm_sql
    inner = f"""
        SELECT 'ob_application'::text AS subject_kind, a.key AS subject_key, coalesce(a.trade_name, a.key) AS subject_name,
               {norm_sql('coalesce(a.trade_name, a.key)')} AS subject_norm, '/orangebook/application/' || a.key AS subject_url, NULL::text AS match,
               NULL::text AS ein, a.applicant_full AS org_name, NULL::text AS state, 'FDA'::text AS form_type,
               extract(year FROM a.last_patent_expiry)::int AS tax_year, NULL::bigint AS filing_id, NULL::bigint AS object_id, ({value})::numeric AS value,
               NULL::text AS org_url, 'https://www.accessdata.fda.gov/scripts/cder/ob/results_product.cfm?Appl_Type=' || a.appl_type || '&Appl_No=' || a.appl_no AS source_url,
               a.ingredient, a.patents, a.last_patent_expiry, a.active_products
        FROM orangebook.applications a WHERE ({where})"""
    return _ranked_by_org(inner, order)


def _companies(value: str, where: str) -> str:
    from app.boards import _ranked_by_org, norm_sql
    inner = f"""
        SELECT 'ob_applicant'::text AS subject_kind, c.key AS subject_key, c.name AS subject_name, {norm_sql('c.name')} AS subject_norm,
               '/orangebook/company/' || c.key AS subject_url, NULL::text AS match, NULL::text AS ein, NULL::text AS org_name, NULL::text AS state,
               'FDA'::text AS form_type, extract(year FROM c.last_patent_expiry)::int AS tax_year, NULL::bigint AS filing_id, NULL::bigint AS object_id,
               ({value})::numeric AS value, NULL::text AS org_url, 'https://www.fda.gov/drugs/drug-approvals-and-databases/orange-book-data-files' AS source_url,
               c.applications, c.products, c.active_products, c.patents, c.last_patent_expiry
        FROM orangebook.applicants c WHERE ({where})"""
    return _ranked_by_org(inner, "value DESC, subject_key")


def orangebook_boards() -> list:
    from app.boards import Board, Column
    from app.orangebook import PUBLIC
    if not PUBLIC:
        return []
    kw = dict(per_org=True, forms=(), group=GROUP_NAME, kind="orangebook", year_label="Last patent expires", org_label="Application holder",
              source_label="FDA Orange Book", search=True, unit="record")
    return [
        Board("orangebook-most-patents", "The drugs with the most listed patents", "Patent Thickets",
              "Drug applications ranked by the number of distinct patents listed in the Orange Book.",
              f"Value = distinct patent numbers listed for the application's products. {SOURCE}",
              _apps("a.patents", "a.patents > 0"), Column("value", "Listed patents", "num"),
              [Column("ingredient", "Ingredient"), Column("last_patent_expiry", "Last patent expires"), Column("active_products", "Products on the market", "num?")],
              ["More patents does not mean a stronger monopoly: a listing is the holder's claim and many are never litigated."], **kw),
        Board("orangebook-longest-protection", "The drugs with the most years of patent protection left", "Locked Up",
              "Marketed drugs ranked by the years until their last listed patent expires.",
              f"Value = years from today to the latest expiration date among the application's listed patents, for applications with a product still marketed and a patent that has not yet expired. {SOURCE}",
              _apps("round(((a.last_patent_expiry - current_date) / 365.25)::numeric, 1)", "a.active_products > 0 AND a.last_patent_expiry > current_date"),
              Column("value", "Years left", "years"),
              [Column("patents", "Listed patents", "num?"), Column("ingredient", "Ingredient"), Column("last_patent_expiry", "Last patent expires")],
              ["Exclusivity periods and later-listed patents can change the date; the value is recomputed when the boards are rebuilt."], **kw),
        Board("orangebook-companies-most-patents", "The companies with the most listed drug patents", "Patent Holders",
              "Application holders ranked by the number of patents listed for their drugs in the Orange Book.",
              f"Value = patent listings across the company's applications (exact normalized name), counting a patent once per application. {SOURCE}",
              _companies("c.patents", "c.patents > 0"), Column("value", "Listed patents", "num"),
              [Column("applications", "Applications", "num?"), Column("active_products", "Products on the market", "num?"), Column("last_patent_expiry", "Last patent expires")],
              ["A patent shared by several drugs counts once for each application."], **{**kw, "org_label": "Company"}),
        Board("orangebook-companies-most-products", "The companies with the most drug products on the market", "Product Portfolios",
              "Application holders ranked by the number of products in the Orange Book that are not discontinued.",
              f"Value = products of the company's applications with type RX or OTC (not discontinued). {SOURCE}",
              _companies("c.active_products", "c.active_products > 0"), Column("value", "Products", "num"),
              [Column("applications", "Applications", "num?"), Column("patents", "Listed patents", "num?"), Column("products", "All products", "num?")],
              ["A product is one strength and dosage form of one application."], **{**kw, "org_label": "Company"}),
    ]


ALTERNATIVES = {
    "orangebook-most-patents": ["Patent Thickets", "Wall of Patents", "Patent Pile-Up"],
    "orangebook-longest-protection": ["Locked Up", "Years of Monopoly", "Protected Longest"],
    "orangebook-companies-most-patents": ["Patent Holders", "Pharma Patent Portfolios", "Who Holds the Patents"],
    "orangebook-companies-most-products": ["Product Portfolios", "Pharma Shelves", "Most Products"],
}
