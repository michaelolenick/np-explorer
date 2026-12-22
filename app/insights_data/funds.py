"""Insights about funds: SEC Form ADV private funds and advisers, Form D offerings, private foundations, DAFs."""

# one row per fund from its adviser's current Form ADV (loader/adv_current.py), only where no newer filing is known
_LF = "(SELECT * FROM adv_funds_now WHERE verified) f"
_ADV = {"source": "Form ADV", "fresh": [("adv", {"crd": "crd", "funds": True})]}
_ADVISER = {"source": "Form ADV", "fresh": [("adv", {"crd": "crd"})]}
_DAY = "'FMMonth FMDD, YYYY'"
# latest filing per adviser
_LA = ("(SELECT DISTINCT ON (crd) * FROM adv_filings WHERE kind = 'IA' ORDER BY crd, submitted DESC NULLS LAST) a")
_CORP = r"(LLC|L\.?L\.?C|L\.?P\.?|INC|LTD|CORP|TRUST|FUND|HOLDINGS|PARTNERS|DAO|SCSP|PLC|CAPITAL|GROUP|\bCO\b)"

INSIGHTS = [
    {
        "slug": "fund-master-few-owners",
        "theme": "Funds and fees",
        "hook": "{fund_name} reports {gav_m} in gross assets and just {owners} owners",
        "title": "Billions in gross assets, a handful of owners",
        "why": "These private funds report at least $5 billion in gross assets to the SEC but list three or fewer beneficial owners, which usually means a master fund sitting behind feeder funds.",
        **_ADV,
        "sql": f"""SELECT f.fund_name, f.fund_id, f.gav, f.owners, f.fund_type, f.min_investment, f.crd, f.filed
                  FROM {_LF} WHERE f.gav >= 5e9 AND f.owners BETWEEN 1 AND 3
                  AND f.fund_type IN ('Hedge Fund','Private Equity Fund','Real Estate Fund','Other Private Fund')
                  ORDER BY f.gav DESC LIMIT 25""",
        "cols": [("fund_name", "Fund", "text", "/corporate/fund/{fund_id}"), ("fund_type", "Type", "text", None),
                 ("gav", "Gross assets", "money", None), ("owners", "Owners", "int", None),
                 ("min_investment", "Minimum investment", "money", None)],
        "min_rows": 5,
    },
    {
        "slug": "fund-both-master-and-feeder",
        "theme": "Funds and fees",
        "hook": "{fund_name} checks both boxes: master fund and feeder fund, {gav_m} in assets",
        "title": "Funds that call themselves both master and feeder",
        "why": "In Form ADV a feeder pours money into a master. These funds report being both at once, so they sit in the middle of a chain.",
        **_ADV,
        "sql": f"""SELECT f.fund_name, f.fund_id, f.gav, f.owners, f.fund_type, f.crd, f.filed
                  FROM {_LF} WHERE f.master_fund AND f.feeder_fund AND f.gav >= 5e8
                  ORDER BY f.gav DESC LIMIT 25""",
        "cols": [("fund_name", "Fund", "text", "/corporate/fund/{fund_id}"), ("fund_type", "Type", "text", None),
                 ("gav", "Gross assets", "money", None), ("owners", "Owners", "int", None)],
        "min_rows": 5,
    },
    {
        "slug": "fund-adviser-many-funds-zero-assets",
        "theme": "Funds and fees",
        "hook": "{legal_name} lists {funds} private funds with about $0 in gross assets",
        "title": "Advisers with dozens of funds that report next to nothing",
        "why": "Each adviser here lists at least 25 private funds in its latest Form ADV, yet the combined gross assets of those funds are under $2,000.",
        **_ADV,
        "sql": f"""SELECT a.legal_name, a.crd, a.city, a.state, count(*) AS funds, sum(f.gav) AS gav, sum(f.owners) AS owners,
                          max(f.filed) AS filed
                  FROM {_LF} JOIN {_LA} ON a.crd = f.crd
                  WHERE f.gav <= 1000 GROUP BY 1,2,3,4 HAVING count(*) >= 25 AND sum(f.gav) <= 2000
                  ORDER BY count(*) DESC LIMIT 25""",
        "cols": [("legal_name", "Adviser", "text", None), ("city", "City", "text", None), ("state", "State", "text", None),
                 ("funds", "Funds listed", "int", None), ("gav", "Combined gross assets", "money", None),
                 ("owners", "Owners", "int", None)],
        "min_rows": 5,
    },
    {
        "slug": "fund-adviser-funds-no-aum",
        "theme": "Funds and fees",
        "hook": "{legal_name} files for {private_funds} private funds but reports no assets under management",
        "title": "Hundreds of funds, no reported AUM",
        "why": "These exempt reporting advisers list at least 100 private funds holding tens of millions or more, yet report no regulatory AUM, typical of platforms that spin up one fund per deal.",
        **_ADVISER,
        "sql": f"""SELECT a.legal_name, a.crd, a.city, a.state, a.private_funds, a.private_fund_assets, a.aum, a.submitted AS filed
                  FROM (SELECT DISTINCT ON (crd) * FROM adv_filings WHERE kind = 'ERA' ORDER BY crd, submitted DESC NULLS LAST) a
                  WHERE a.year >= 2025 AND a.private_funds >= 100 AND coalesce(a.aum,0) < 1e6
                  AND a.private_fund_assets >= 5e7 ORDER BY a.private_funds DESC LIMIT 25""",
        "cols": [("legal_name", "Adviser", "text", None), ("city", "City", "text", None), ("state", "State", "text", None),
                 ("private_funds", "Private funds", "int", None), ("private_fund_assets", "Private fund assets", "money", None),
                 ("aum", "Reported AUM", "money", None)],
        "min_rows": 5,
    },
    {
        "slug": "fund-adviser-assets-per-employee",
        "theme": "Funds and fees",
        "hook": "{legal_name} reports {aum_m} in assets managed by {employees} employees",
        "title": "Billions managed by a skeleton staff",
        "why": "Form ADV asks advisers for AUM and staff. These report $10 billion or more with five or fewer employees, which can be real leverage or a typo.",
        **_ADVISER,
        "sql": f"""SELECT a.legal_name, a.crd, a.city, a.state, a.aum, a.employees, round(a.aum / a.employees) AS per_employee,
                          a.submitted AS filed
                  FROM {_LA} WHERE a.year >= 2026 AND a.employees BETWEEN 1 AND 5 AND a.aum >= 1e10
                  ORDER BY a.aum DESC LIMIT 25""",
        "cols": [("legal_name", "Adviser", "text", None), ("city", "City", "text", None), ("state", "State", "text", None),
                 ("aum", "AUM", "money", None), ("employees", "Employees", "int", None),
                 ("per_employee", "AUM per employee", "money", None)],
        "min_rows": 5,
    },
    {
        "slug": "fund-adviser-aum-collapse",
        "theme": "Funds and fees",
        "hook": "{legal_name} reports AUM down from {prev_m} to {cur_m} in one year",
        "title": "Advisers whose assets shrank by 90% or more in a year",
        "why": "Comparing each adviser's 2026 Form ADV with its 2025 one: assets under management that fell by at least 90%, from at least $1 billion.",
        **_ADVISER,
        "sql": """WITH a AS (SELECT DISTINCT ON (crd) crd, legal_name, aum, submitted FROM adv_filings WHERE kind='IA' AND year=2026 ORDER BY crd, submitted DESC),
                      b AS (SELECT DISTINCT ON (crd) crd, aum, submitted FROM adv_filings WHERE kind='IA' AND year=2025 ORDER BY crd, submitted DESC)
                 SELECT a.legal_name, a.crd, b.aum AS prev, a.aum AS cur, round(100.0 * (b.aum - a.aum) / b.aum) AS drop_pct,
                        a.submitted AS filed,
                        'Form ADV (prior-year figure filed ' || to_char(b.submitted, 'FMMonth FMDD, YYYY') || ')' AS source
                 FROM a JOIN b USING (crd) WHERE b.aum >= 1e9 AND a.aum > 0 AND a.aum < 0.1 * b.aum
                 ORDER BY b.aum - a.aum DESC LIMIT 25""",
        "cols": [("legal_name", "Adviser", "text", None), ("prev", "Prior year AUM", "money", None),
                 ("cur", "Latest AUM", "money", None), ("drop_pct", "Drop", "pct", None)],
        "min_rows": 5,
    },
    {
        "slug": "fund-adviser-address-crowd",
        "theme": "Funds and fees",
        "hook": "{street}, {city} is home to {advisers} SEC advisers running {pf} private funds",
        "title": "One street address, a crowd of fund managers",
        "why": "Counting registered investment advisers by their listed office address, these buildings host the most, along with the private funds they report.",
        "source": "Form ADV", "verb": "latest filed", "fresh": [("adv", {"pairs": "pairs"})],
        "sql": f"""SELECT a.street, a.city, a.state, a.postal, count(*) AS advisers, sum(a.private_funds) AS pf, sum(a.aum) AS aum,
                          max(a.submitted) AS filed, array_agg(a.crd || '|' || a.submitted) AS pairs
                  FROM {_LA} WHERE a.year >= 2025 AND length(a.street) > 5 AND a.street !~* 'suite|ste\\.|floor'
                  GROUP BY 1,2,3,4 HAVING count(*) >= 10 ORDER BY count(*) DESC LIMIT 25""",
        "cols": [("street", "Street", "text", None), ("city", "City", "text", None), ("state", "State", "text", None),
                 ("advisers", "Advisers", "int", None), ("pf", "Private funds", "int", None), ("aum", "Combined AUM", "money", None)],
        "min_rows": 5,
    },
    {
        "slug": "fund-formd-billions-zero-sold",
        "theme": "Funds and fees",
        "hook": "{issuer_name} filed a Form D for {latest_offering_m} and reports $0 sold",
        "title": "Gigantic offerings, nothing sold yet",
        "why": "Recent SEC Form D notices that announce an offering of $2 billion or more while reporting zero dollars sold and zero investors so far.",
        "source": "SEC Form D", "fresh": [("edgar", {"cik": "cik", "accession": "latest_accession", "forms": ["D", "D/A"]})],
        "sql": f"""SELECT latest_accession, latest_date AS filed, issuer_name, cik, state, latest_date, latest_offering, latest_sold, investors, filings
                  FROM sec_formd_offerings WHERE latest_date >= '2025-04-01' AND latest_offering >= 2e9 AND latest_offering < 1e12
                  AND coalesce(latest_sold,0) = 0 AND NOT coalesce(indefinite,false)
                  AND issuer_name ~* '{_CORP}' ORDER BY latest_offering DESC LIMIT 25""",
        "cols": [("issuer_name", "Issuer", "text", "/corporate/form-d/cik/{cik}"), ("latest_date", "Filed", "date", None),
                 ("latest_offering", "Offering", "money", None), ("latest_sold", "Sold", "money", None),
                 ("investors", "Investors", "int", None)],
        "min_rows": 5,
    },
    {
        "slug": "fund-formd-target-vs-sold",
        "theme": "Funds and fees",
        "hook": "{issuer_name} targets {latest_offering_m} and reports {latest_sold_m} sold",
        "title": "Big ambitions, small checks",
        "why": "Form D issuers that have refiled several times, name an offering of $100 million or more, and have sold under 1% of it.",
        "source": "SEC Form D", "fresh": [("edgar", {"cik": "cik", "accession": "latest_accession", "forms": ["D", "D/A"]})],
        "sql": """SELECT latest_accession, latest_date AS filed, issuer_name, cik, first_date, latest_date, filings, latest_offering, latest_sold, investors,
                         round(100.0 * latest_sold / latest_offering, 2) AS pct
                  FROM sec_formd_offerings WHERE latest_offering >= 1e8 AND latest_offering < 1e11
                  AND latest_sold > 0 AND latest_sold < 0.01 * latest_offering AND latest_date >= '2025-06-01' AND filings >= 3
                  ORDER BY latest_offering DESC LIMIT 25""",
        "cols": [("issuer_name", "Issuer", "text", "/corporate/form-d/cik/{cik}"), ("first_date", "First filed", "date", None),
                 ("latest_offering", "Offering target", "money", None), ("latest_sold", "Sold", "money", None),
                 ("pct", "Share sold %", "pct", None), ("investors", "Investors", "int", None)],
        "min_rows": 5,
    },
    {
        "slug": "fund-formd-billion-one-investor",
        "theme": "Funds and fees",
        "hook": "{issuer_name} reports {latest_sold_m} sold, investor count: {investors}",
        "title": "A billion-dollar raise from one or two investors",
        "why": "Recent Form D filings that report at least $1 billion sold to three or fewer investors, usually a single institution behind a fund vehicle.",
        "source": "SEC Form D", "fresh": [("edgar", {"cik": "cik", "accession": "latest_accession", "forms": ["D", "D/A"]})],
        "sql": """SELECT latest_accession, latest_date AS filed, issuer_name, cik, state, latest_date, latest_offering, latest_sold, investors
                  FROM sec_formd_offerings WHERE latest_date >= '2025-06-01' AND latest_sold >= 1e9 AND latest_sold < 1e11
                  AND investors BETWEEN 1 AND 3 ORDER BY latest_sold DESC LIMIT 25""",
        "cols": [("issuer_name", "Issuer", "text", "/corporate/form-d/cik/{cik}"), ("latest_date", "Filed", "date", None),
                 ("latest_sold", "Sold", "money", None), ("investors", "Investors", "int", None)],
        "min_rows": 5,
    },
    {
        "slug": "fund-formd-endless-refiling",
        "theme": "Funds and fees",
        "hook": "{issuer_name} has filed {filings} Form Ds since {first_year} and still reports $0 sold",
        "title": "Serial Form D filers with nothing sold",
        "why": "Issuers that have filed ten or more Form D notices and amendments, recently, while reporting zero sold in the latest one.",
        "source": "SEC Form D", "fresh": [("edgar", {"cik": "cik", "accession": "latest_accession", "forms": ["D", "D/A"]})],
        "sql": """SELECT latest_accession, latest_date AS filed, issuer_name, cik, industry, first_date, extract(year from first_date)::int AS first_year, latest_date, filings, latest_sold
                  FROM sec_formd_offerings WHERE filings >= 10 AND coalesce(latest_sold,0) = 0 AND latest_date >= '2026-01-01'
                  ORDER BY filings DESC, first_date LIMIT 25""",
        "cols": [("issuer_name", "Issuer", "text", "/corporate/form-d/cik/{cik}"), ("industry", "Industry", "text", None),
                 ("first_date", "First filed", "date", None), ("latest_date", "Latest", "date", None),
                 ("filings", "Form D filings", "int", None), ("latest_sold", "Sold", "money", None)],
        "min_rows": 5,
    },
    {
        "slug": "fund-formd-spv-factories",
        "theme": "Funds and fees",
        "hook": "'{family}' has filed {offerings} separate Form D offerings since 2025",
        "title": "SPV factories: one name, hundreds of offerings",
        "why": "Special purpose vehicles are filed one at a time. These families have registered the most separate offerings since 2025, along with what they report raising.",
        "source": "SEC Form D", "verb": "latest filed", "fresh": [("edgar", {"current": "formd"})],
        "sql": """SELECT family, count(*) AS offerings, sum(latest_sold) AS sold, sum(investors) AS investors, max(latest_date) AS last_date, max(latest_date) AS filed,
                         (array_agg(cik ORDER BY latest_date DESC))[1] AS cik
                  FROM sec_formd_offerings WHERE family IS NOT NULL AND length(family) >= 8 AND family !~* '^(fund|series|llc)$'
                  AND latest_date >= '2025-01-01' GROUP BY 1 HAVING count(*) >= 20 ORDER BY count(*) DESC LIMIT 25""",
        "cols": [("family", "Family", "text", "/corporate/form-d/cik/{cik}"), ("offerings", "Offerings", "int", None),
                 ("sold", "Reported sold", "money", None), ("investors", "Investors", "int", None), ("last_date", "Latest", "date", None)],
        "min_rows": 5,
    },
    {
        "slug": "fund-foundation-underpayout",
        "theme": "Nonprofit oddities",
        "hook": "{name} holds {assets_m} but reported only {paid_m} in qualifying distributions",
        "title": "Big endowments, small payouts",
        "why": "Private foundations must generally pay out about 5% of their assets. These report $100 million or more yet distributed less than a fifth of that minimum in 2024 (shortfalls can be carried or made up later).",
        "sql": """SELECT o.name, p.ein, p.noncharitable_assets AS assets, p.min_investment_return AS required,
                         p.qualifying_distributions AS paid, round(100.0 * p.qualifying_distributions / p.min_investment_return) AS pct
                  FROM pf_payout p JOIN organizations o USING (ein)
                  WHERE p.tax_year = 2024 AND p.noncharitable_assets >= 1e8 AND p.min_investment_return > 0
                  AND p.qualifying_distributions < 0.2 * p.min_investment_return ORDER BY p.noncharitable_assets DESC LIMIT 25""",
        "cols": [("name", "Foundation", "text", "/org/{ein}"), ("assets", "Investment assets", "money", None),
                 ("required", "5% minimum", "money", None), ("paid", "Paid out", "money", None), ("pct", "Of minimum", "pct", None)],
        "min_rows": 5,
    },
    {
        "slug": "fund-foundation-assets-vanish",
        "theme": "Nonprofit oddities",
        "hook": "{org_name} went from {prev_m} in assets to {cur_m} in one year",
        "title": "Foundations whose assets all but disappeared",
        "why": "Comparing 990-PF returns for 2023 and 2024: foundations that held $50 million or more and report less than a third of it a year later (spend-downs, transfers and mergers all look like this).",
        "sql": """WITH a AS (SELECT DISTINCT ON (ein) ein, org_name, total_assets_eoy x FROM filings WHERE form_type='990PF' AND tax_year=2024 AND NOT superseded ORDER BY ein, filed_date DESC),
                      b AS (SELECT DISTINCT ON (ein) ein, total_assets_eoy y FROM filings WHERE form_type='990PF' AND tax_year=2023 AND NOT superseded ORDER BY ein, filed_date DESC)
                 SELECT a.org_name, a.ein, b.y AS prev, a.x AS cur FROM a JOIN b USING (ein)
                 WHERE b.y >= 5e7 AND a.x < b.y / 3.0 ORDER BY b.y - a.x DESC LIMIT 25""",
        "cols": [("org_name", "Foundation", "text", "/org/{ein}"), ("prev", "Assets, 2023", "money", None), ("cur", "Assets, 2024", "money", None)],
        "min_rows": 5,
    },
    {
        "slug": "fund-foundation-assets-explode",
        "theme": "Nonprofit oddities",
        "hook": "{org_name} grew from {prev_m} to {cur_m} in assets in one year",
        "title": "Foundations whose assets multiplied overnight",
        "why": "Comparing 990-PF returns for 2023 and 2024: foundations that report more than ten times the assets they had a year earlier, usually after one giant gift.",
        "sql": """WITH a AS (SELECT DISTINCT ON (ein) ein, org_name, total_assets_eoy x FROM filings WHERE form_type='990PF' AND tax_year=2024 AND NOT superseded ORDER BY ein, filed_date DESC),
                      b AS (SELECT DISTINCT ON (ein) ein, total_assets_eoy y FROM filings WHERE form_type='990PF' AND tax_year=2023 AND NOT superseded ORDER BY ein, filed_date DESC)
                 SELECT a.org_name, a.ein, b.y AS prev, a.x AS cur, round(a.x::numeric / b.y) AS mult FROM a JOIN b USING (ein)
                 WHERE b.y >= 1e6 AND a.x > 10 * b.y AND a.x >= 1e8 ORDER BY a.x - b.y DESC LIMIT 25""",
        "cols": [("org_name", "Foundation", "text", "/org/{ein}"), ("prev", "Assets, 2023", "money", None),
                 ("cur", "Assets, 2024", "money", None), ("mult", "Multiple", "int", None)],
        "min_rows": 5,
    },
    {
        "slug": "fund-daf-gifts-in-grants-out",
        "theme": "Nonprofit oddities",
        "hook": "{name} took in {daf_contributions_m} for donor-advised funds but granted out {daf_grants_m}",
        "title": "Donor-advised money in, very little out",
        "why": "Schedule D of the 2024 return: organizations that received $5 million or more into donor-advised funds in the year and made grants of less than 15% of that from them.",
        "sql": """SELECT o.name, d.ein, d.daf_count, d.daf_contributions, d.daf_grants, d.daf_value_eoy,
                         round(100.0 * d.daf_grants / d.daf_contributions) AS pct
                  FROM daf_stats d JOIN organizations o USING (ein)
                  WHERE d.tax_year = 2024 AND d.daf_contributions >= 5e6 AND d.daf_grants >= 0 AND d.daf_grants < 0.15 * d.daf_contributions
                  ORDER BY d.daf_contributions DESC LIMIT 25""",
        "cols": [("name", "Sponsor", "text", "/org/{ein}"), ("daf_count", "DAFs", "int", None),
                 ("daf_contributions", "Contributions in", "money", None), ("daf_grants", "Grants out", "money", None),
                 ("pct", "Out vs in", "pct", None), ("daf_value_eoy", "Held at year end", "money", None)],
        "min_rows": 5,
    },
    {
        "slug": "fund-daf-one-fund-huge",
        "theme": "Nonprofit oddities",
        "hook": "{name} reports a single donor-advised fund worth {daf_value_eoy_m}",
        "title": "One donor-advised fund, tens of millions",
        "why": "Organizations whose 2024 return reports exactly one donor-advised fund holding $20 million or more.",
        "sql": """SELECT o.name, d.ein, d.daf_count, d.daf_contributions, d.daf_grants, d.daf_value_eoy
                  FROM daf_stats d JOIN organizations o USING (ein)
                  WHERE d.tax_year = 2024 AND d.daf_count = 1 AND d.daf_value_eoy >= 2e7 ORDER BY d.daf_value_eoy DESC LIMIT 25""",
        "cols": [("name", "Organization", "text", "/org/{ein}"), ("daf_value_eoy", "Fund value", "money", None),
                 ("daf_contributions", "Contributions in", "money", None), ("daf_grants", "Grants out", "money", None)],
        "min_rows": 5,
    },
    {
        "slug": "fund-nonprofit-billions-no-staff",
        "theme": "Nonprofit oddities",
        "hook": "{name} reports {assets_m} in assets, {expenses_m} in expenses and no employees",
        "title": "Tax-exempt, billions in assets, no payroll",
        "why": "Charities (501(c)(3)) with $1 billion or more in assets, no employees, and annual expenses below 0.1% of assets, typically holding companies and pass-through vehicles.",
        "sql": """SELECT o.name, o.ein, o.latest_total_assets AS assets, o.latest_total_revenue AS revenue,
                         o.latest_total_expenses AS expenses, o.latest_filing_year AS year
                  FROM organizations o WHERE o.latest_filing_year >= 2023 AND o.latest_total_assets >= 1e9
                  AND o.latest_total_assets < 1e12 AND o.latest_total_expenses > 0 AND o.latest_total_revenue > 0
                  AND o.latest_total_expenses <= 0.001 * o.latest_total_assets AND o.subsection = '03'
                  AND coalesce(o.latest_num_employees,0) = 0 ORDER BY o.latest_total_assets DESC LIMIT 25""",
        "cols": [("name", "Organization", "text", "/org/{ein}"), ("assets", "Assets", "money", None),
                 ("revenue", "Revenue", "money", None), ("expenses", "Expenses", "money", None), ("year", "Year", "year", None)],
        "min_rows": 5,
    },
]


# Freshness gate (owner, 2026-12-22): these read each organization's latest return (not only tax year 2024), with the
# return's own filing date, and are checked against the IRS index (app/freshness/irs990.py).
from app.insights_data.nonprofits import ONE, latest, latest_return  # noqa: E402

by = {i["slug"]: i for i in INSIGHTS}
PF = {"source": "Form 990-PF", "fresh": [("irs990", ONE)]}
under = """SELECT o.name, p.ein, p.noncharitable_assets AS assets, p.min_investment_return AS required,
        p.qualifying_distributions AS paid, round(100.0 * p.qualifying_distributions / p.min_investment_return) AS pct,
        f.filed_date AS filed, ARRAY[f.object_id] AS object_ids
 FROM pf_payout p JOIN organizations o USING (ein) JOIN filings f ON f.id = p.filing_id AND NOT f.superseded
 WHERE p.tax_year >= 2024 AND p.noncharitable_assets >= 1e8 AND p.min_investment_return > 0
   AND p.qualifying_distributions < 0.2 * p.min_investment_return AND """ + latest("f") + """
 ORDER BY p.noncharitable_assets DESC LIMIT 25"""
def cmp(extra, where, order):
    return ("""SELECT a.org_name, a.ein, a.tax_year AS year, b.total_assets_eoy AS prev, a.total_assets_eoy AS cur""" + extra + """,
        a.filed_date AS filed, ARRAY[a.object_id, b.object_id] AS object_ids
 FROM filings a JOIN filings b ON b.ein = a.ein AND b.tax_year = a.tax_year - 1 AND b.form_type = '990PF' AND NOT b.superseded
 WHERE a.form_type = '990PF' AND a.tax_year >= 2024 AND NOT a.superseded AND """ + where + " AND " + latest("a") + " ORDER BY " + order + " LIMIT 25")
vanish = cmp("", "b.total_assets_eoy >= 5e7 AND a.total_assets_eoy < b.total_assets_eoy / 3.0", "b.total_assets_eoy - a.total_assets_eoy DESC")
explode = cmp(", round(a.total_assets_eoy::numeric / b.total_assets_eoy) AS mult",
              "b.total_assets_eoy >= 1e6 AND a.total_assets_eoy > 10 * b.total_assets_eoy AND a.total_assets_eoy >= 1e8", "a.total_assets_eoy - b.total_assets_eoy DESC")
def daf(sql):
    return (sql.replace("d.daf_value_eoy,\n", "d.daf_value_eoy, f.filed_date AS filed, ARRAY[f.object_id] AS object_ids,\n", 1)
               .replace("d.daf_value_eoy\n", "d.daf_value_eoy, f.filed_date AS filed, ARRAY[f.object_id] AS object_ids\n", 1)
               .replace("JOIN organizations o USING (ein)", "JOIN organizations o USING (ein) JOIN filings f ON f.id = d.filing_id AND NOT f.superseded")
               .replace("d.tax_year = 2024", "d.tax_year >= 2024 AND " + latest("f")))
nostaff = """SELECT o.name, o.ein, f.total_assets_eoy AS assets, f.total_revenue AS revenue, f.total_expenses AS expenses, f.tax_year AS year,
        f.filed_date AS filed, ARRAY[f.object_id] AS object_ids,
        CASE f.form_type WHEN '990PF' THEN 'Form 990-PF' WHEN '990EZ' THEN 'Form 990-EZ' ELSE 'Form 990' END AS source
 FROM organizations o """ + latest_return("o") + """
 WHERE o.latest_total_assets >= 1e9 AND o.subsection = '03' AND f.tax_year >= 2023 AND f.total_assets_eoy >= 1e9 AND f.total_assets_eoy < 1e12
   AND f.total_expenses > 0 AND f.total_revenue > 0 AND f.total_expenses <= 0.001 * f.total_assets_eoy AND coalesce(f.num_employees,0) = 0
 ORDER BY f.total_assets_eoy DESC LIMIT 25"""
new = {"fund-foundation-underpayout": (under, PF), "fund-foundation-assets-vanish": (vanish, PF), "fund-foundation-assets-explode": (explode, PF),
       "fund-daf-gifts-in-grants-out": (daf(by["fund-daf-gifts-in-grants-out"]["sql"]), {"source": "Form 990", "fresh": [("irs990", ONE)]}),
       "fund-daf-one-fund-huge": (daf(by["fund-daf-one-fund-huge"]["sql"]), {"source": "Form 990", "fresh": [("irs990", ONE)]}),
       "fund-nonprofit-billions-no-staff": (nostaff, {"source": "Form 990", "fresh": [("irs990", ONE)]})}
for _slug, (_sql, _spec) in new.items():
    by[_slug].update(_spec, sql=_sql)
for _slug in ("fund-foundation-assets-vanish", "fund-foundation-assets-explode"):
    by[_slug]["cols"] = [(k, {"prev": "Year before", "cur": "Latest"}.get(k, label), f, u) for k, label, f, u in by[_slug]["cols"]]
    by[_slug]["why"] = by[_slug]["why"].replace("Comparing 990-PF returns for 2023 and 2024", "Comparing each foundation's latest 990-PF with the year before")
for _slug in ("fund-foundation-underpayout", "fund-daf-gifts-in-grants-out", "fund-daf-one-fund-huge"):
    by[_slug]["why"] = (by[_slug]["why"].replace("in 2024 (", "in the latest year (").replace("Schedule D of the 2024 return", "Schedule D of the latest return")
                        .replace("whose 2024 return", "whose latest return"))
