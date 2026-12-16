"""Leaderboards for FDIC-insured banks (app/fdic.py, loader/fdic.py): the biggest banks, the most offices, the costliest
failures and the most profitable large banks. Amounts are what the FDIC reports in thousands of dollars, shown in dollars.
Shown unless FDIC_PUBLIC=0 (owner, 2026-12-16 data queue #2)."""

from __future__ import annotations

GROUP_NAME = "banks"
GROUP = {"title": "Banks (FDIC)", "subtitle": "The Banks",
         "definition": "The biggest FDIC-insured banks, the ones with the most offices, the most profitable large banks and "
                       "the costliest bank failures, from the FDIC's BankFind data."}
SOURCE = ("From the FDIC's BankFind Suite (https://banks.data.fdic.gov): institutions, quarterly Call Report highlights and "
          "failures. The FDIC reports amounts in thousands of dollars; they are shown here in dollars.")


def _banks(value: str, where: str, extra: str = "", order: str = "value DESC NULLS LAST, subject_key") -> str:
    from app.boards import _ranked_by_org, norm_sql
    inner = f"""
        SELECT 'fdic_bank'::text AS subject_kind, i.cert::text AS subject_key, i.name AS subject_name,
               {norm_sql('i.name')} AS subject_norm, '/banks/' || i.cert AS subject_url, NULL::text AS match,
               NULL::text AS ein, i.holding_company AS org_name, i.state, 'FDIC'::text AS form_type,
               extract(year FROM i.repdte)::int AS tax_year, NULL::bigint AS filing_id, NULL::bigint AS object_id,
               ({value})::numeric AS value, NULL::text AS org_url, 'https://banks.data.fdic.gov/bankfind-suite/bankfind/details/' || i.cert AS source_url,
               i.city, i.offices, i.asset * 1000 AS assets, i.deposits * 1000 AS deposits_d, i.equity * 1000 AS equity_d,
               i.net_income * 1000 AS net_income_d, i.roa, i.roe {extra}
        FROM fdic.institutions i WHERE i.name IS NOT NULL AND ({where})"""
    return _ranked_by_org(inner, order)


def _failures() -> str:
    from app.boards import _ranked_by_org, norm_sql
    inner = f"""
        SELECT 'fdic_bank'::text AS subject_kind, f.cert::text AS subject_key, f.name AS subject_name,
               {norm_sql('f.name')} AS subject_norm, '/banks/' || f.cert AS subject_url, NULL::text AS match,
               NULL::text AS ein, f.acquirer AS org_name, f.state, 'FDIC'::text AS form_type,
               extract(year FROM f.faildate)::int AS tax_year, NULL::bigint AS filing_id, NULL::bigint AS object_id,
               (f.cost * 1000)::numeric AS value, NULL::text AS org_url,
               'https://banks.data.fdic.gov/bankfind-suite/failures' AS source_url,
               f.city, f.assets * 1000 AS assets, f.deposits * 1000 AS deposits_d, f.faildate
        FROM fdic.failures f WHERE f.cert IS NOT NULL AND f.cost IS NOT NULL AND f.cost > 0
          AND EXISTS (SELECT 1 FROM fdic.institutions i WHERE i.cert = f.cert)"""
    return _ranked_by_org(inner, "value DESC, subject_key")


def fdic_boards() -> list:
    from app.boards import Board, Column
    from app.fdic import PUBLIC
    if not PUBLIC:
        return []
    kw = dict(per_org=True, forms=(), group=GROUP_NAME, kind="fdic", year_label="Report year", org_label="Holding company",
              source_label="FDIC BankFind data", search=True, unit="bank")
    return [
        Board("banks-largest", "The largest banks by assets", "Too Big to Count",
              "Active FDIC-insured institutions ranked by total assets in their latest Call Report.",
              f"Value = total assets in the institution's latest Call Report. {SOURCE}",
              _banks("i.asset * 1000", "i.active AND i.asset IS NOT NULL"), Column("value", "Assets", "money"),
              [Column("deposits_d", "Deposits", "money?"), Column("offices", "Offices", "num?"), Column("net_income_d", "Net income", "money?"),
               Column("roa", "Return on assets (%)", "ratio?"), Column("city", "City")],
              ["A holding company's banks are listed one by one; the holding company is in the Holding company column."], **kw),
        Board("banks-most-offices", "The banks with the most offices", "Branch Out",
              "Active FDIC-insured institutions with the most branches and offices.",
              f"Value = offices (main office plus branches) in the latest institution record. {SOURCE}",
              _banks("i.offices", "i.active AND i.offices > 0"), Column("value", "Offices", "num"),
              [Column("assets", "Assets", "money?"), Column("deposits_d", "Deposits", "money?"), Column("net_income_d", "Net income", "money?"),
               Column("city", "City")], [], **kw),
        Board("banks-most-profitable", "The most profitable large banks", "Return on Bank",
              "Active institutions with at least $1 billion in assets, ranked by return on assets in their latest Call Report.",
              f"Value = return on assets (net income as a percent of average assets), annualized, latest Call Report; institutions with at "
              f"least $1 billion in assets. {SOURCE}",
              _banks("i.roa", "i.active AND i.asset >= 1000000 AND i.roa IS NOT NULL AND i.roa < 100"),
              Column("value", "Return on assets (%)", "ratio"),
              [Column("assets", "Assets", "money?"), Column("net_income_d", "Net income", "money?"), Column("roe", "Return on equity (%)", "ratio?"),
               Column("offices", "Offices", "num?"), Column("city", "City")],
              ["Quarterly figures are annualized, so a single big quarter lifts a bank's rate."], **kw),
        Board("banks-costliest-failures", "The costliest bank failures", "Fail Costs",
              "FDIC-insured institutions whose failure cost the Deposit Insurance Fund the most.",
              f"Value = the FDIC's estimated cost of the failure to the Deposit Insurance Fund. Institutions with a certificate number "
              f"and a page here. {SOURCE}",
              _failures(), Column("value", "Cost to the fund", "money"),
              [Column("assets", "Assets at failure", "money?"), Column("deposits_d", "Deposits at failure", "money?"),
               Column("faildate", "Failed", "date?"), Column("city", "City")],
              ["Cost is revised as the FDIC sells the failed bank's assets."], **{**kw, "org_label": "Acquirer", "year_label": "Year failed"}),
    ]


ALTERNATIVES = {
    "banks-largest": ["Too Big to Count", "Balance Sheet Giants", "Vault Size"],
    "banks-most-offices": ["Branch Out", "A Branch on Every Corner", "Teller Count"],
    "banks-most-profitable": ["Return on Bank", "Best Margins in Banking", "Earning Their Keep"],
    "banks-costliest-failures": ["Fail Costs", "The Insurance Fund Pays", "When Banks Break"],
}
