"""Nonprofit and cross-table insights: power, pay and oddities (owner, 2026-11-28).

Every query is read-only, one SELECT, latest filing per EIN (superseded = false), at most 25 rows. Entities only in
hooks and columns (no individuals' names).

Freshness (owner, 2026-12-22): every row returns `filed` (the filing date of the return its numbers come from) and
`object_ids` (those returns), and each insight names its source and the checks in app/freshness. Queries read only an
organization's latest loaded return (latest()), so a row is never built from a superseded one. A NULL `filed` means no
honest date exists for the figure and the insight is held.
"""

ORG = "/org/{ein}"

ONE = {"ein": "ein", "object_ids": "object_ids"}
MANY = {"eins": "eins", "object_ids": "object_ids"}


def latest(a: str) -> str:
    """SQL: filings row `a` has no newer tax period and no later return for its period."""
    return (f"NOT EXISTS (SELECT 1 FROM filings n WHERE n.ein = {a}.ein AND (n.tax_period_end > {a}.tax_period_end "
            f"OR (n.tax_period_end = {a}.tax_period_end AND n.object_id > {a}.object_id)))")


def latest_return(org: str) -> str:
    """SQL: join the latest loaded return of organizations row `org`, as f."""
    return (f"CROSS JOIN LATERAL (SELECT * FROM filings x WHERE x.ein = {org}.ein AND NOT x.superseded "
            "ORDER BY x.tax_period_end DESC NULLS LAST, x.object_id DESC LIMIT 1) f")


def name_key(x: str) -> str:
    """SQL: a name without case, punctuation, a leading "the" or a trailing Ltd/Inc (loader/recalls.core)."""
    words = "inc|incorporated|llc|co|corp|corporation|company|ltd|limited|lp|llp|plc|pllc|the"
    plain = f"btrim(regexp_replace(replace(lower({x}), '&', ' and '), '[^a-z0-9]+', ' ', 'g'))"
    return f"btrim(regexp_replace(regexp_replace(' ' || {plain} || ' ', '( ({words}))+ $', ' '), '^( the)+ ', ' '))"


# the label of the return a row comes from
FORM = "CASE f.form_type WHEN '990PF' THEN 'Form 990-PF' WHEN '990EZ' THEN 'Form 990-EZ' ELSE 'Form 990' END"
UK_STATES = ("'UK','GB','ENGLAND','WALES','GREAT BRITAIN','GREAT BRITAN','UNITED KINGDOM','ENG','SCOTLAND','U.K.',"
             "'NORTHERN IRELAND','ENGLAND, UK','UNITED KINGDO','G.B.','U K','UNITED KINGD','GBR','ENGLAND UK','BRITAIN'")

INSIGHTS = [
    {
        "slug": "np-zero-staff-pass-through",
        "theme": "Nonprofit oddities",
        "hook": "{org_name} reports {rev_m} in revenue, zero employees and almost no payroll",
        "title": "Billions in revenue, nobody on the payroll",
        "why": "These filers report no employees and next to nothing in salaries, yet move hundreds of millions through the books.",
        "source": "Form 990",
        "fresh": [("irs990", ONE)],
        "sql": """
SELECT * FROM (
  SELECT DISTINCT ON (f.ein) f.ein, f.org_name, f.state, f.tax_year, f.total_revenue AS rev, f.total_expenses AS spent,
         coalesce(e.pay_total, 0) AS pay, f.filed_date AS filed, ARRAY[f.object_id] AS object_ids
  FROM filings f
  JOIN organizations o ON o.ein = f.ein
  LEFT JOIN expense_breakdown e ON e.filing_id = f.id
  WHERE f.tax_year >= 2024 AND f.superseded = false AND f.form_type = '990' AND f.num_employees = 0
    AND f.total_revenue > 100000000 AND coalesce(o.daf_sponsor, false) = false
    AND coalesce(e.pay_total, 0) < 0.01 * greatest(f.total_expenses, 1)
    AND """ + latest("f") + """
  ORDER BY f.ein, f.id DESC) t
ORDER BY rev DESC LIMIT 25""",
        "cols": [("org_name", "Organization", "text", ORG), ("state", "State", "text", None),
                 ("rev", "Revenue", "money", None), ("spent", "Expenses", "money", None), ("pay", "Salaries reported", "money", None)],
        "min_rows": 5,
    },
    {
        "slug": "np-payroll-no-employees",
        "theme": "Nonprofit oddities",
        "hook": "{org_name} reports {pay_m} in salaries and wages, and zero employees",
        "title": "Billions in salaries, zero employees",
        "why": "The return says no one is employed, yet the expense lines show a payroll in the hundreds of millions; usually the staff sit on a parent or group return.",
        "source": "Form 990",
        "fresh": [("irs990", ONE)],
        "sql": """
SELECT * FROM (
  SELECT DISTINCT ON (f.ein) f.ein, f.org_name, f.state, e.pay_total AS pay, e.total_expenses AS spent,
         round(e.pay_total * 100.0 / e.total_expenses)::int AS pct, f.filed_date AS filed, ARRAY[f.object_id] AS object_ids
  FROM expense_breakdown e JOIN filings f ON f.id = e.filing_id AND f.superseded = false
  WHERE e.tax_year >= 2024 AND f.form_type = '990' AND f.num_employees = 0 AND e.pay_total > 100000000 AND e.total_expenses > 0
    AND """ + latest("f") + """
  ORDER BY f.ein, f.id DESC) t
ORDER BY pay DESC LIMIT 25""",
        "cols": [("org_name", "Organization", "text", ORG), ("state", "State", "text", None),
                 ("pay", "Salaries and wages", "money", None), ("spent", "Total expenses", "money", None), ("pct", "Pay share of expenses", "pct", None)],
        "min_rows": 5,
    },
    {
        "slug": "np-fundraising-costs-exceed-gifts",
        "theme": "Nonprofit oddities",
        "hook": "{org_name} reports {fund_m} in fundraising costs against {contrib_m} in contributions",
        "title": "Fundraising that cost more than it raised",
        "why": "Their latest return lists fundraising expenses above the contributions line, a sign the money comes from somewhere other than gifts (often events or sponsorships).",
        "source": "Form 990",
        "fresh": [("irs990", ONE)],
        "sql": """
SELECT * FROM (
  SELECT DISTINCT ON (f.ein) f.ein, f.org_name, f.state, f.contributions AS contrib, f.fundraising_expenses AS fund,
         round(f.fundraising_expenses * 100.0 / f.contributions)::int AS pct, f.total_revenue AS rev, f.filed_date AS filed, ARRAY[f.object_id] AS object_ids
  FROM filings f
  WHERE f.tax_year >= 2024 AND f.superseded = false AND f.form_type = '990' AND f.contributions > 100000
    AND f.fundraising_expenses > 1000000 AND f.fundraising_expenses > 1.2 * f.contributions
    AND """ + latest("f") + """
  ORDER BY f.ein, f.id DESC) t
ORDER BY fund DESC LIMIT 25""",
        "cols": [("org_name", "Organization", "text", ORG), ("state", "State", "text", None), ("contrib", "Contributions", "money", None),
                 ("fund", "Fundraising expenses", "money", None), ("pct", "Costs as % of gifts", "pct", None), ("rev", "Total revenue", "money", None)],
        "min_rows": 5,
    },
    {
        "slug": "np-insider-loans-in-default",
        "theme": "Power and politics",
        "hook": "{org_name} reports {bal_m} in insider loans in default, {pct}% of a year's revenue",
        "title": "Insider loans in default, relative to the whole budget",
        "why": "Schedule L loans to or from insiders flagged as in default, ranked by how large they are next to the organization's yearly revenue.",
        "source": "Form 990",
        "fresh": [("irs990", ONE)],
        "sql": """
WITH d AS (
  SELECT DISTINCT ON (l.ein) l.ein, l.tax_year, l.filing_id,
         sum(l.balance_due) OVER (PARTITION BY l.filing_id) AS bal, count(*) OVER (PARTITION BY l.filing_id) AS n
  FROM insider_loans l
  WHERE l.tax_year >= 2022 AND l.in_default AND l.balance_due > 0
  ORDER BY l.ein, l.tax_year DESC)
SELECT d.ein, f.org_name, f.state, d.tax_year, d.bal, d.n, f.total_revenue AS rev,
       round(d.bal * 100.0 / f.total_revenue)::int AS pct, f.filed_date AS filed, ARRAY[f.object_id] AS object_ids, """ + FORM + """ AS source
FROM d JOIN filings f ON f.id = d.filing_id AND f.superseded = false
WHERE f.total_revenue > 0 AND d.bal >= 500000 AND """ + latest("f") + """
ORDER BY d.bal / f.total_revenue DESC LIMIT 25""",
        "cols": [("org_name", "Organization", "text", ORG), ("state", "State", "text", None), ("tax_year", "Tax year", "year", None),
                 ("bal", "Loan balance in default", "money", None), ("n", "Loans", "int", None), ("rev", "Revenue", "money", None),
                 ("pct", "Balance as % of revenue", "pct", None)],
        "min_rows": 5,
    },
    {
        "slug": "np-revenue-jump",
        "theme": "Nonprofit oddities",
        "hook": "{org_name} went from {r_prev_m} in revenue to {r_last_m} in a single year",
        "title": "From small to enormous in one tax year",
        "why": "Mostly gifts: each of these reported under $50M for two years running, then a latest return with at least 20 times the prior year, nearly all of it contributions.",
        "source": "Form 990",
        "fresh": [("irs990", ONE)],
        "sql": """
SELECT a.ein, a.org_name, a.state, a.tax_year, c.total_revenue AS r_two, b.total_revenue AS r_prev, a.total_revenue AS r_last,
       a.total_assets_eoy AS assets, a.num_employees AS emp,
       a.filed_date AS filed, ARRAY[a.object_id, b.object_id, c.object_id] AS object_ids
FROM filings a
JOIN filings b ON b.ein = a.ein AND b.tax_year = a.tax_year - 1 AND b.superseded = false AND b.form_type = '990'
JOIN filings c ON c.ein = a.ein AND c.tax_year = a.tax_year - 2 AND c.superseded = false AND c.form_type = '990'
WHERE a.tax_year >= 2024 AND a.superseded = false AND a.form_type = '990'
  AND b.total_revenue BETWEEN 300000 AND 50000000 AND c.total_revenue BETWEEN 300000 AND 50000000
  AND a.total_revenue > 20 * b.total_revenue AND a.contributions > 0.5 * a.total_revenue
  AND """ + latest("a") + """
ORDER BY a.total_revenue DESC LIMIT 25""",
        "cols": [("org_name", "Organization", "text", ORG), ("state", "State", "text", None), ("tax_year", "Latest tax year", "year", None), ("r_two", "Revenue two years before", "money", None),
                 ("r_prev", "Revenue the year before", "money", None), ("r_last", "Latest revenue", "money", None), ("assets", "Assets, latest", "money", None),
                 ("emp", "Employees", "int", None)],
        "min_rows": 5,
    },
    {
        "slug": "np-revenue-collapse",
        "theme": "Nonprofit oddities",
        "hook": "{org_name} reported {r_prev_m} in revenue one year, then {r_last_m} the next",
        "title": "Nine-figure years that did not repeat",
        "why": "Organizations that took in over $50M one year and less than a tenth of that in their latest return, while still spending: typically a one-time endowment gift.",
        "source": "Form 990",
        "fresh": [("irs990", ONE)],
        "sql": """
SELECT a.ein, a.org_name, a.state, a.tax_year, b.total_revenue AS r_prev, a.total_revenue AS r_last, a.total_expenses AS spent, a.num_employees AS emp,
       a.filed_date AS filed, ARRAY[a.object_id, b.object_id] AS object_ids
FROM filings a
JOIN filings b ON b.ein = a.ein AND b.tax_year = a.tax_year - 1 AND b.superseded = false AND b.form_type = '990'
WHERE a.tax_year >= 2024 AND a.superseded = false AND a.form_type = '990'
  AND b.total_revenue > 50000000 AND a.total_revenue > 0 AND a.total_revenue < 0.1 * b.total_revenue
  AND a.total_expenses > 0.3 * b.total_expenses
  AND """ + latest("a") + """
ORDER BY b.total_revenue DESC LIMIT 25""",
        "cols": [("org_name", "Organization", "text", ORG), ("state", "State", "text", None), ("tax_year", "Latest tax year", "year", None), ("r_prev", "Revenue the year before", "money", None),
                 ("r_last", "Latest revenue", "money", None), ("spent", "Latest expenses", "money", None), ("emp", "Employees", "int", None)],
        "min_rows": 5,
    },
    {
        "slug": "np-revoked-still-filing",
        "theme": "Nonprofit oddities",
        "hook": "The IRS list says {legal_name} lost its exemption in {rev_year}, yet it filed a return reporting {rev_m}",
        "title": "Revoked on the IRS list, still filing big returns",
        "why": "Organizations on the IRS auto-revocation list, with no reinstatement date, that filed a 2023 or later return with over $20M in revenue.",
        "source": "Form 990",
        "fresh": [("irs990", ONE), ("release", {"sources": ["irs_status"]})],
        "sql": """
SELECT * FROM (
  SELECT DISTINCT ON (r.ein) r.ein, r.legal_name, r.state, r.revocation_date, extract(year FROM r.revocation_date)::int AS rev_year,
         f.tax_year, f.total_revenue AS rev, f.total_assets_eoy AS assets,
         f.filed_date AS filed, ARRAY[f.object_id] AS object_ids, r.posting_date,
         """ + FORM + """ AS source
  FROM irs_revocations r JOIN filings f ON f.ein = r.ein AND f.superseded = false AND f.tax_year >= 2023
  WHERE r.reinstatement_date IS NULL AND r.revocation_date < '2020-01-01' AND f.total_revenue > 20000000
    AND coalesce(r.state, '') <> ''
    AND """ + latest("f") + """
  ORDER BY r.ein, f.tax_year DESC) t
ORDER BY rev DESC LIMIT 25""",
        "cols": [("legal_name", "Organization", "text", ORG), ("state", "State", "text", None), ("revocation_date", "Revocation date", "date", None), ("posting_date", "Revocation posted", "date", None),
                 ("tax_year", "Latest return", "year", None), ("rev", "Revenue reported", "money", None), ("assets", "Assets", "money", None)],
        "min_rows": 5,
    },
    {
        "slug": "np-small-org-big-federal-awards",
        "theme": "Power and politics",
        "hook": "{name} reports {rev_m} in revenue but received {total_m} in federal awards in {fy}",
        "title": "Tiny filers, huge federal awards",
        "why": "Nonprofits whose latest return shows under $1M of revenue, matched by EIN and state to a federal award recipient with at least ten times that in 2024 awards.",
        "source": "Form 990",
        "fresh": [("irs990", ONE), ("release", {"sources": ["usaspending"]})],
        "sql": """
SELECT u.recipient_ein AS ein, o.name, o.state, u.fiscal_year AS fy, u.total, u.top_agency AS agency, f.total_revenue AS rev,
       f.tax_year AS ly, round(u.total / f.total_revenue) AS x, f.filed_date AS filed, ARRAY[f.object_id] AS object_ids, """ + FORM + """ AS source
FROM usa_recipient_totals u JOIN organizations o ON o.ein = u.recipient_ein
""" + latest_return("o") + """
WHERE u.fiscal_year = 2024 AND u.kind = 'assistance' AND u.total > 2000000 AND u.nonprofit AND u.state = o.state
  AND f.total_revenue BETWEEN 10000 AND 1000000 AND f.tax_year >= 2023
  AND u.total >= 5 * f.total_revenue
  AND o.name !~* 'UNIVERSITY|TRIBE|COLLEGE|SCHOOL|COUNTY|CITY OF|HOUSING AUTH'
ORDER BY u.total / f.total_revenue DESC LIMIT 25""",
        "cols": [("name", "Organization", "text", ORG), ("state", "State", "text", None), ("agency", "Top agency", "text", None),
                 ("total", "Federal awards, FY2024", "money", None), ("rev", "Revenue (latest return)", "money", None),
                 ("ly", "Return year", "year", None), ("x", "Awards as multiple of revenue", "int", None)],
        "min_rows": 5,
    },
    {
        "slug": "np-lobbying-exceeds-revenue",
        "theme": "Power and politics",
        "hook": "{name} reports {spent_m} in federal lobbying spending against {rev_m} in revenue",
        "title": "Lobbying bills bigger than the whole budget",
        "why": "Nonprofits that appear as federal lobbying clients in 2024 with more lobbying spend than their latest revenue, usually because a larger funder or member group pays the firm.",
        "source": "Form 990",
        "fresh": [("irs990", ONE), ("release", {"sources": ["lda"]})],
        "sql": """
SELECT * FROM (
  SELECT DISTINCT ON (l.client_ein) l.client_ein AS ein, o.name, o.state, l.year, l.spent, l.client_id, l.firms,
         f.total_revenue AS rev, round(l.spent * 100 / f.total_revenue)::int AS pct,
         f.filed_date AS filed, ARRAY[f.object_id] AS object_ids, """ + FORM + """ AS source,
         (SELECT max(d.dt_posted)::date FROM lda_filings d WHERE d.client_id = l.client_id AND d.filing_year = l.year) AS lda_posted
  FROM lda_client_years l JOIN organizations o ON o.ein = l.client_ein
  """ + latest_return("o") + """
  WHERE l.year = 2024 AND l.spent >= 200000 AND f.total_revenue >= 50000 AND f.tax_year >= 2023
    AND f.total_revenue < l.spent
  ORDER BY l.client_ein, l.spent DESC) t
ORDER BY spent / rev DESC LIMIT 25""",
        "cols": [("name", "Organization", "text", ORG), ("state", "State", "text", None), ("spent", "Lobbying spend, 2024", "money", "/lobbying/client/{client_id}"),
                 ("rev", "Revenue (latest return)", "money", None), ("pct", "Spend as % of revenue", "pct", None), ("firms", "Firms", "int", None), ("lda_posted", "Latest lobbying report posted", "date", None)],
        "min_rows": 5,
    },
    {
        "slug": "np-nonprofits-foreign-agents",
        "theme": "Power and politics",
        "hook": "{registrant}, a US nonprofit with {rev_m} in revenue, registered as a foreign agent",
        "title": "Nonprofits that registered as foreign agents",
        "why": "Foreign Agents Registration Act registrants that are also IRS-registered nonprofits, with the countries of their principals.",
        "source": "Form 990",
        "fresh": [("irs990", ONE), ("release", {"sources": ["fara"]})],
        "sql": """
SELECT * FROM (SELECT DISTINCT ON (l.reg_number) l.reg_number, r.name AS registrant, l.key AS ein, f.total_revenue AS rev, f.tax_year AS ly, f.filed_date AS filed, ARRAY[f.object_id] AS object_ids, """ + FORM + """ AS source,
       r.registration_date, r.termination_date, r.n_principals AS principals,
       (SELECT string_agg(DISTINCT initcap(p.country), ', ') FROM fara_principals p WHERE p.reg_number = r.reg_number) AS countries
FROM fara_org_links l
JOIN fara_registrants r ON r.reg_number = l.reg_number
JOIN organizations o ON o.ein = l.key
""" + latest_return("o") + """
WHERE l.kind = 'org' AND f.total_revenue > 0
ORDER BY l.reg_number, f.total_revenue DESC) t
ORDER BY rev DESC LIMIT 25""",
        "cols": [("registrant", "Registrant", "text", "/fara/registrant/{reg_number}"), ("ein", "Nonprofit EIN", "text", ORG),
                 ("rev", "Nonprofit revenue", "money", None), ("registration_date", "FARA registered", "date", None),
                 ("termination_date", "Terminated", "date", None), ("countries", "Principals' countries", "text", None)],
        "min_rows": 5,
    },
    {
        "slug": "np-research-foundations-patents",
        "theme": "Nonprofit oddities",
        "hook": "{org_name} reports {rev_m} in revenue and holds {n_patents} US patents",
        "title": "Small nonprofits sitting on big patent portfolios",
        "why": "University and research foundations matched by exact name to patent assignees: modest budgets, hundreds of granted patents.",
        "source": "Form 990",
        "fresh": [("irs990", ONE), ("release", {"sources": ["uspto"]})],
        "sql": """
SELECT * FROM (
  SELECT DISTINCT ON (o.ein) o.ein, o.name AS org_name, o.state, f.total_revenue AS rev, a.n_patents, a.first_grant, a.last_grant,
         f.filed_date AS filed, ARRAY[f.object_id] AS object_ids, """ + FORM + """ AS source
  FROM ip_links l
  JOIN pat_assignee_orgs a ON a.assignee_id::text = l.src_key
  JOIN organizations o ON o.ein = l.target_key
  """ + latest_return("o") + """
  WHERE l.src_kind = 'assignee' AND l.target_kind = 'org' AND l.match = 'EXACT' AND o.ntee ~ '^(B|U|H)'
    AND f.total_revenue > 0 AND f.total_revenue < 10000000 AND f.tax_year >= 2022 AND a.n_patents >= 20
  ORDER BY o.ein, a.n_patents DESC) t
ORDER BY n_patents DESC LIMIT 25""",
        "cols": [("org_name", "Organization", "text", ORG), ("state", "State", "text", None), ("n_patents", "Patents", "int", None),
                 ("rev", "Revenue (latest return)", "money", None), ("first_grant", "First patent", "date", None), ("last_grant", "Latest patent", "date", None)],
        "min_rows": 5,
    },
    {
        "slug": "np-address-pileup",
        "held": "held: the count spans thousands of returns, so there is no single filing date to check",
        "theme": "Nonprofit oddities",
        "hook": "{orgs_txt} nonprofits list {street}, {city} as their address",
        "title": "One street address, thousands of nonprofits",
        "why": "Non-PO-box addresses shared by 100 or more filing nonprofits, often a trustee, bank or family-foundation administrator doing the paperwork.",
        # held: the count spans thousands of returns, so there is no filing date to print and check
        "source": "Form 990 returns and the IRS Business Master File",
        "fresh": [],
        "sql": """
SELECT initcap(min(street)) AS street, city, state, count(*) AS orgs, to_char(count(*), 'FM999,999,999') AS orgs_txt, sum(latest_total_revenue) AS rev, min(ein) AS ein,
       (SELECT o2.name FROM organizations o2 WHERE o2.ein = min(o.ein)) AS example, NULL::date AS filed
FROM organizations o
WHERE latest_filing_year >= 2022 AND street IS NOT NULL AND street <> '' AND street !~* 'P ?O BOX|BOX [0-9]'
GROUP BY upper(street), city, state HAVING count(*) >= 100
ORDER BY count(*) DESC LIMIT 25""",
        "cols": [("street", "Address", "text", None), ("city", "City", "text", None), ("state", "State", "text", None),
                 ("orgs", "Nonprofits", "int", None), ("rev", "Combined revenue", "money", None), ("example", "One of them", "text", ORG)],
        "min_rows": 5,
    },
    {
        "slug": "np-foundation-low-payout",
        "theme": "Funds and fees",
        "hook": "{org_name} holds {nca_m} in investable assets and reports {qd_m} in qualifying distributions",
        "title": "Billion-dollar foundations giving away under 2%",
        "why": "Private foundations with over $300M in investable assets whose latest return shows qualifying distributions under 2% of that (the 5% payout rule is applied over time, with carry-forwards).",
        "source": "Form 990-PF",
        "fresh": [("irs990", ONE)],
        "sql": """
SELECT * FROM (
  SELECT DISTINCT ON (p.ein) p.ein, f.org_name, f.state, p.noncharitable_assets AS nca, p.qualifying_distributions AS qd,
         round(p.qualifying_distributions * 100.0 / p.noncharitable_assets, 1) AS pct,
         f.filed_date AS filed, ARRAY[f.object_id] AS object_ids
  FROM pf_payout p JOIN filings f ON f.id = p.filing_id AND f.superseded = false
  WHERE p.tax_year >= 2024 AND p.noncharitable_assets > 300000000 AND p.qualifying_distributions < 0.02 * p.noncharitable_assets
    AND """ + latest("f") + """
  ORDER BY p.ein, p.noncharitable_assets DESC) t
ORDER BY nca DESC LIMIT 25""",
        "cols": [("org_name", "Foundation", "text", ORG), ("state", "State", "text", None), ("nca", "Investable assets", "money", None),
                 ("qd", "Qualifying distributions", "money", None), ("pct", "Payout %", "pct", None)],
        "min_rows": 5,
    },
    {
        "slug": "np-one-funder-is-the-budget",
        "theme": "Power and politics",
        "hook": "{name} got {amt_m} from {grantor_name}, {pct}% of its entire {rev_m} revenue",
        "title": "One funder, essentially the whole budget",
        "why": "A single grantor's 2024 grants (matched by exact EIN) roughly equal the recipient's total revenue; many are networks that pass money between affiliated groups.",
        "source": "Form 990",
        "fresh": [("irs990", MANY)],
        "sql": """
WITH c AS (
  SELECT recipient_ein, grantor_ein, grantor_name, n_grants FROM org_funders
  WHERE last_year = 2024 AND last_amount >= 5000000 AND match = 'EXACT' AND grantor_name !~* 'GOOD360|GOODWILL|FEEDING AMERICA'),
r AS (
  SELECT c.*, f.total_revenue AS rev, f.filed_date AS filed, f.object_id AS r_object
  FROM c JOIN LATERAL (SELECT * FROM filings x WHERE x.ein = c.recipient_ein AND NOT x.superseded
                       ORDER BY x.tax_period_end DESC NULLS LAST, x.object_id DESC LIMIT 1) f ON true
  WHERE f.tax_year = 2024 AND f.total_revenue > 1000000),
g AS (
  SELECT r.*, p.filed_date AS funder_filed, p.object_id AS g_object,
         (SELECT sum(coalesce(k.cash_amount, 0) + coalesce(k.noncash_amount, 0)) FROM grants k
          WHERE k.filing_id = p.id AND k.recipient_ein = r.recipient_ein AND NOT coalesce(k.is_summary, false)) AS amt
  FROM r JOIN LATERAL (SELECT * FROM filings x WHERE x.ein = r.grantor_ein AND NOT x.superseded
                       ORDER BY x.tax_period_end DESC NULLS LAST, x.object_id DESC LIMIT 1) p ON true
  WHERE p.tax_year = 2024)
SELECT * FROM (
  SELECT DISTINCT ON (g.recipient_ein) g.recipient_ein AS ein, o.name, o.state, g.grantor_ein, g.grantor_name, g.amt,
         g.rev, round(g.amt * 100 / g.rev)::int AS pct, g.n_grants AS grants, g.filed, g.funder_filed,
         ARRAY[g.recipient_ein, g.grantor_ein] AS eins, ARRAY[g.r_object, g.g_object] AS object_ids
  FROM g JOIN organizations o ON o.ein = g.recipient_ein
  WHERE g.amt >= 5000000 AND g.amt BETWEEN 0.8 * g.rev AND 1.1 * g.rev
  ORDER BY g.recipient_ein, g.amt DESC) t
ORDER BY amt DESC LIMIT 25""",
        "cols": [("name", "Recipient", "text", ORG), ("grantor_name", "Funder", "text", "/org/{grantor_ein}"), ("amt", "Grants in 2024", "money", None),
                 ("rev", "Recipient's revenue", "money", None), ("pct", "Share of revenue", "pct", None), ("grants", "Grants listed, all years", "int", None),
                 ("funder_filed", "Funder's return filed", "date", None)],
        "min_rows": 5,
    },
    {
        "slug": "np-coach-top-paid-person",
        "theme": "Pay and schools",
        "hook": "At {name}, the highest-paid person on the public payroll is a coach, at {pay_m}",
        "title": "Universities where the top salary belongs to a coach",
        "why": "Matching state payroll records to coach job titles: at these public universities the single highest total pay on the payroll is a coach's.",
        # held: the state payroll files we load carry no publication date
        "source": "state public payroll records",
        "verb": "published",
        "fresh": [("release", {"sources": ["gov_payroll"]})],
        "sql": """
SELECT * FROM (
  SELECT DISTINCT ON (p.unitid) p.unitid, c.name, c.state, p.title, p.total_pay AS pay, p.fiscal_year AS fy, y.headcount, NULL::date AS filed
  FROM payroll_person_years p
  JOIN colleges c ON c.unitid = p.unitid
  JOIN college_payroll_years y ON y.unitid = p.unitid AND y.fiscal_year = p.fiscal_year
  WHERE p.fiscal_year IN (2024, 2025) AND p.total_pay >= y.max_pay * 0.999 AND p.total_pay > 300000 AND y.headcount > 500
    AND EXISTS (SELECT 1 FROM coach_titles t WHERE t.title = p.title AND t.is_coach)
  ORDER BY p.unitid, p.fiscal_year DESC, p.total_pay DESC) t
ORDER BY pay DESC LIMIT 25""",
        "cols": [("name", "Institution", "text", "/institution/{unitid}"), ("state", "State", "text", None), ("title", "Job title", "text", None),
                 ("pay", "Total pay", "money", None), ("fy", "Fiscal year", "year", None), ("headcount", "On payroll", "int", None)],
        "min_rows": 5,
    },
    {
        "slug": "np-many-million-dollar-paychecks",
        "theme": "Pay and schools",
        "hook": "{org_name} lists {n_over} people paid over $1M each on one return",
        "title": "Nonprofits with dozens of seven-figure paychecks",
        "why": "Schedule J compensation: count of people with at least $1M in reportable pay from the organization on its latest return.",
        "source": "Form 990",
        "fresh": [("irs990", ONE)],
        "sql": """
SELECT s.ein, f.org_name, f.state, count(*) AS n_over, sum(s.total_org) AS tot, f.total_revenue AS rev,
       f.filed_date AS filed, ARRAY[f.object_id] AS object_ids
FROM schedule_j s JOIN filings f ON f.id = s.filing_id AND f.superseded = false
WHERE s.tax_year >= 2024 AND s.total_org >= 1000000 AND f.form_type = '990'
  AND """ + latest("f") + """
GROUP BY s.ein, f.id, f.org_name, f.state, f.total_revenue HAVING count(*) >= 10
ORDER BY count(*) DESC, sum(s.total_org) DESC LIMIT 25""",
        "cols": [("org_name", "Organization", "text", ORG), ("state", "State", "text", None), ("n_over", "People over $1M", "int", None),
                 ("tot", "Their combined pay", "money", None), ("rev", "Revenue", "money", None)],
        "min_rows": 5,
    },
    {
        "slug": "np-galas-that-lose-money",
        "theme": "Nonprofit oddities",
        "hook": "{org_name}'s {evname} spent {direct_m} to bring in {gross_m}",
        "title": "Fundraising events that cost more than they brought in",
        "why": "Named special events on latest returns where direct expenses exceed gross receipts by 20% or more (benefits to donors and sponsors are often the reason).",
        "source": "Form 990",
        "fresh": [("irs990", ONE)],
        "sql": """
SELECT * FROM (
  SELECT DISTINCT ON (e.ein, e.name) e.ein, f.org_name, f.state, e.name AS evname, e.gross_receipts AS gross, e.contributions AS gifts,
         e.direct_expenses AS direct, e.net_income AS net, f.filed_date AS filed, ARRAY[f.object_id] AS object_ids
  FROM fundraising_events e JOIN filings f ON f.id = e.filing_id AND f.superseded = false
  WHERE e.tax_year >= 2024 AND e.name IS NOT NULL AND e.name <> '' AND e.gross_receipts >= 1000000
    AND e.direct_expenses > 1.2 * e.gross_receipts
    AND """ + latest("f") + """
  ORDER BY e.ein, e.name, e.id DESC) t
ORDER BY direct DESC LIMIT 25""",
        "cols": [("org_name", "Organization", "text", ORG), ("evname", "Event", "text", None), ("gross", "Gross receipts", "money", None),
                 ("direct", "Direct expenses", "money", None), ("net", "Net", "money", None)],
        "min_rows": 5,
    },
    {
        "slug": "np-run-on-special-events",
        "theme": "Nonprofit oddities",
        "hook": "{org_name} got {pct}% of its revenue from special events, {gross_m} in all",
        "title": "Nonprofits that are mostly an event",
        "why": "Organizations whose special-event gross receipts equal 60% or more of total revenue (and cost real money to stage).",
        "source": "Form 990",
        "fresh": [("irs990", ONE)],
        "sql": """
SELECT * FROM (
  SELECT DISTINCT ON (f.ein) f.ein, f.org_name, f.state, f.total_revenue AS rev, e.special_event_gross AS gross,
         e.special_event_expenses AS cost, round(e.special_event_gross * 100.0 / f.total_revenue)::int AS pct, f.filed_date AS filed, ARRAY[f.object_id] AS object_ids, """ + FORM + """ AS source
  FROM expense_breakdown e JOIN filings f ON f.id = e.filing_id AND f.superseded = false
  WHERE e.tax_year >= 2024 AND e.special_event_gross > 5000000 AND e.special_event_expenses > 100000
    AND e.special_event_gross BETWEEN 0.6 * f.total_revenue AND 1.5 * f.total_revenue AND f.total_revenue > 0
    AND """ + latest("f") + """
  ORDER BY f.ein, f.id DESC) t
ORDER BY gross DESC LIMIT 25""",
        "cols": [("org_name", "Organization", "text", ORG), ("state", "State", "text", None), ("gross", "Special-event receipts", "money", None),
                 ("cost", "Event expenses", "money", None), ("rev", "Total revenue", "money", None), ("pct", "Event share of revenue", "pct", None)],
        "min_rows": 5,
    },
    {
        "slug": "np-grants-out-exceed-revenue",
        "theme": "Funds and fees",
        "hook": "{org_name} reports giving away {grants_m} in grants on {rev_m} of revenue",
        "title": "Giving away several times what came in",
        "why": "Organizations whose latest grants paid out are at least three times their reported revenue: pass-throughs, spend-downs and funds fed by affiliates.",
        "source": "Form 990",
        "fresh": [("irs990", ONE)],
        "sql": """
SELECT * FROM (
  SELECT DISTINCT ON (f.ein) f.ein, f.org_name, f.state, e.grants_total AS grants, f.total_revenue AS rev, f.contributions AS gifts, f.num_employees AS emp, f.filed_date AS filed, ARRAY[f.object_id] AS object_ids
  FROM expense_breakdown e JOIN filings f ON f.id = e.filing_id AND f.superseded = false
  WHERE e.tax_year >= 2024 AND e.grants_total > 50000000 AND e.grants_total > 3 * f.total_revenue AND f.form_type = '990' AND e.grants_total < 1000 * greatest(f.total_revenue, 1)  -- beyond that it is a typo in the return
    AND """ + latest("f") + """
  ORDER BY f.ein, f.id DESC) t
ORDER BY grants DESC LIMIT 25""",
        "cols": [("org_name", "Organization", "text", ORG), ("state", "State", "text", None), ("grants", "Grants paid", "money", None),
                 ("rev", "Revenue", "money", None), ("gifts", "Contributions", "money", None), ("emp", "Employees", "int", None)],
        "min_rows": 5,
    },
    {
        "slug": "np-volunteer-armies",
        "theme": "Nonprofit oddities",
        "hook": "{org_name} reports {vol} volunteers, {emp} employees and {rev_m} in revenue",
        "title": "Huge volunteer counts, almost no staff",
        "why": "Returns that list more than 20,000 volunteers and three or fewer employees (as reported; some counts are clearly estimates).",
        "source": "Form 990",
        "fresh": [("irs990", ONE)],
        "sql": """
SELECT * FROM (
  SELECT DISTINCT ON (f.ein) f.ein, f.org_name, f.state, to_char(f.num_volunteers, 'FM999,999,999') AS vol, f.num_volunteers AS volunteers,
         f.num_employees AS emp, f.total_revenue AS rev, f.filed_date AS filed, ARRAY[f.object_id] AS object_ids
  FROM filings f
  WHERE f.tax_year >= 2024 AND f.superseded = false AND f.form_type = '990' AND f.num_volunteers > 20000 AND f.num_volunteers <= 10000000
    AND f.num_employees <= 3 AND f.total_revenue > 0
    AND """ + latest("f") + """
  ORDER BY f.ein, f.id DESC) t
ORDER BY volunteers DESC LIMIT 25""",
        "cols": [("org_name", "Organization", "text", ORG), ("state", "State", "text", None), ("volunteers", "Volunteers", "int", None),
                 ("emp", "Employees", "int", None), ("rev", "Revenue", "money", None)],
        "min_rows": 5,
    },
    {
        "slug": "np-conference-businesses",
        "theme": "Nonprofit oddities",
        "hook": "{org_name} spent {pct}% of its budget, {conf_m}, on conferences and meetings",
        "title": "Nonprofits that are basically a conference",
        "why": "The latest return's expense lines for conferences, conventions and meetings make up 40% or more of everything these organizations spent.",
        "source": "Form 990",
        "fresh": [("irs990", ONE)],
        "sql": """
SELECT * FROM (
  SELECT DISTINCT ON (f.ein) f.ein, f.org_name, f.state, e.conferences_total AS conf, e.total_expenses AS spent,
         round(e.conferences_total * 100.0 / e.total_expenses)::int AS pct, f.num_employees AS emp, f.filed_date AS filed, ARRAY[f.object_id] AS object_ids
  FROM expense_breakdown e JOIN filings f ON f.id = e.filing_id AND f.superseded = false
  WHERE e.tax_year >= 2024 AND e.conferences_total > 3000000 AND e.total_expenses > 0 AND e.conferences_total > 0.4 * e.total_expenses
    AND f.form_type = '990'
    AND """ + latest("f") + """
  ORDER BY f.ein, f.id DESC) t
ORDER BY conf DESC LIMIT 25""",
        "cols": [("org_name", "Organization", "text", ORG), ("state", "State", "text", None), ("conf", "Conference expenses", "money", None),
                 ("spent", "Total expenses", "money", None), ("pct", "Share of budget", "pct", None), ("emp", "Employees", "int", None)],
        "min_rows": 5,
    },
    {
        "slug": "np-uk-charity-us-money",
        "theme": "Power and politics",
        "hook": "US funders sent {tot_txt} since 2022 to {name}, a UK charity reporting {income_txt} in income",
        "title": "UK charities bankrolled from across the Atlantic",
        "why": "Grants reported on US foundation returns since 2022, set against the UK charity's own latest annual income.",
        "source": "US Form 990 and 990-PF grant lists",
        "verb": "latest filed",
        "fresh": [("irs990", MANY), ("uk", {"charity": "reg_number", "fin_end": "fin_end"})],
        "sql": """
WITH cand AS (
  SELECT c.reg_number, c.organisation_number, c.name, c.income, c.fin_end, g.grantor_ein, g.recipient_name
  FROM uk.us_grant g JOIN uk.charity_main c ON c.reg_number = g.uk_reg
  WHERE g.last_year >= 2022 AND c.status ILIKE 'registered%' AND c.income >= 100000
    AND c.reg_number IN (SELECT uk_reg FROM uk.us_grant GROUP BY uk_reg HAVING sum(total) > 5000000)),
ret AS (
  SELECT DISTINCT ON (f.ein, f.tax_year) f.id, f.ein, f.object_id, f.filed_date
  FROM filings f WHERE f.ein IN (SELECT grantor_ein FROM cand) AND f.tax_year >= 2022 AND NOT f.superseded
  ORDER BY f.ein, f.tax_year, f.amended DESC, f.filed_date DESC NULLS LAST, f.id DESC),
paid AS (
  SELECT cand.reg_number, cand.grantor_ein, sum(coalesce(k.cash_amount, 0) + coalesce(k.noncash_amount, 0)) AS amt
  FROM cand JOIN ret ON ret.ein = cand.grantor_ein
  JOIN grants k ON k.filing_id = ret.id AND NOT coalesce(k.recipient_is_person, false) AND NOT coalesce(k.is_summary, false)
    AND upper(k.state) IN (""" + UK_STATES + """)
    AND """ + name_key("k.recipient_name") + """ IN (""" + name_key("cand.recipient_name") + """, """ + name_key("cand.name") + """)
  GROUP BY 1, 2),
tot AS (
  SELECT p.reg_number, sum(p.amt) AS tot, count(*) AS funders, array_agg(p.grantor_ein) AS eins
  FROM paid p WHERE p.amt > 0 GROUP BY 1)
SELECT c.reg_number, c.name, '$' || to_char(t.tot / 1e6, 'FM999,990.0') || 'M' AS tot_txt, t.tot,
       '£' || to_char(c.income / 1e6, 'FM999,990.0') || 'M' AS income_txt, t.funders, round(t.tot / c.income) AS x,
       c.fin_end, h.accounts_received, t.eins,
       (SELECT array_agg(ret.object_id) FROM ret WHERE ret.ein = ANY(t.eins)) AS object_ids,
       (SELECT max(ret.filed_date) FROM ret WHERE ret.ein = ANY(t.eins)) AS filed
FROM tot t
JOIN (SELECT DISTINCT reg_number, organisation_number, name, income, fin_end FROM cand) c ON c.reg_number = t.reg_number
LEFT JOIN LATERAL (SELECT max(accounts_received) AS accounts_received FROM uk.return_history h
                   WHERE h.organisation_number = c.organisation_number AND h.fin_end = c.fin_end) h ON true
WHERE t.tot > 5000000 AND t.tot > 2 * c.income
ORDER BY t.tot / c.income DESC LIMIT 25""",
        "cols": [("name", "UK charity", "text", "/uk/charity/{reg_number}"), ("tot_txt", "US grants since 2022", "text", None),
                 ("income_txt", "UK annual income", "text", None), ("funders", "US funders", "int", None), ("x", "Grants as multiple of income", "int", None),
                 ("accounts_received", "UK accounts filed", "date", None)],
        "min_rows": 5,
    },
    {
        "slug": "np-uk-fundraising-costs",
        "theme": "Funds and fees",
        "hook": "{name} reports {raise_txt} spent on raising funds against {don_txt} in donations",
        "title": "UK charities whose fundraising bill tops their donations",
        "why": "Latest annual accounts: spending on raising funds (including trading and shops) larger than donations income.",
        "source": "Charity Commission annual return",
        "fresh": [("uk", {"charity": "reg_number", "fin_end": "fin_end"})],
        "sql": """
SELECT c.reg_number, c.name, c.income, b.fin_end,
       '£' || to_char(b.exp_raising_funds / 1e6, 'FM999,990.0') || 'M' AS raise_txt,
       '£' || to_char(b.inc_donations / 1e6, 'FM999,990.0') || 'M' AS don_txt, b.exp_raising_funds AS raise_exp, b.inc_donations AS donations,
       round(b.exp_raising_funds * 100.0 / b.inc_donations)::int AS pct, h.filed
FROM uk.partb b JOIN uk.charity_main c ON c.organisation_number = b.organisation_number
LEFT JOIN LATERAL (SELECT max(coalesce(h.accounts_received, h.ar_received)) AS filed FROM uk.return_history h
              WHERE h.organisation_number = b.organisation_number AND h.fin_end = b.fin_end) h ON true
WHERE b.latest AND b.fin_end >= '2024-06-01' AND b.exp_raising_funds > 5000000 AND b.inc_donations >= 1000000
  AND b.exp_raising_funds > b.inc_donations AND c.status ILIKE 'registered%'
ORDER BY b.exp_raising_funds DESC LIMIT 25""",
        "cols": [("name", "UK charity", "text", "/uk/charity/{reg_number}"), ("raise_txt", "Spent raising funds", "text", None),
                 ("don_txt", "Donations received", "text", None), ("pct", "Cost as % of donations", "pct", None), ("fin_end", "Year ended", "date", None)],
        "min_rows": 5,
    },
    {
        "slug": "np-uk-charity-company-in-trouble",
        "theme": "Nonprofit oddities",
        "hook": "{name} is still on the charity register but its company is in {co_status}",
        "title": "Registered UK charities whose company is in liquidation or administration",
        "why": "Charities with over £1M of income still showing as registered, whose linked Companies House record is in liquidation, administration or proposed for strike-off.",
        "source": "Charity Commission accounts and the Companies House register",
        "fresh": [("uk", {"charity": "reg_number", "fin_end": "fin_end", "company": "company_number", "status": "co_status"})],
        "sql": """
SELECT c.reg_number, c.name, '£' || to_char(c.income / 1e6, 'FM999,990.0') || 'M' AS income_txt, c.income, k.status AS co_status,
       k.company_number, c.fin_end, h.filed,
       (SELECT substring(name FROM '[0-9]{4}-[0-9]{2}-[0-9]{2}')::date FROM uk_companies.meta WHERE key = 'table:company') AS snapshot
FROM uk.charity_main c JOIN uk_companies.company k ON k.company_number = lpad(c.company_number, 8, '0')
LEFT JOIN LATERAL (SELECT max(coalesce(h.accounts_received, h.ar_received)) AS filed FROM uk.return_history h
              WHERE h.organisation_number = c.organisation_number AND h.fin_end = c.fin_end) h ON true
WHERE c.status ILIKE 'registered%' AND k.status <> 'Active' AND c.income > 1000000 AND c.fin_end >= '2024-06-01'
ORDER BY c.income DESC LIMIT 25""",
        "cols": [("name", "UK charity", "text", "/uk/charity/{reg_number}"), ("income_txt", "Income", "text", None),
                 ("co_status", "Company status", "text", "/uk/company/{company_number}"), ("fin_end", "Latest accounts to", "date", None), ("snapshot", "Company status as of", "date", None)],
        "min_rows": 5,
    },
    {
        "slug": "np-uk-company-address-pileup",
        "theme": "Nonprofit oddities",
        "hook": "{n_txt} active UK companies share one registered office: {address1}, {town}",
        "title": "One London address, tens of thousands of companies",
        "why": "Active Companies House records grouped by registered-office address; the biggest are company-formation and agent addresses.",
        "source": "Companies House company data file",
        "verb": "dated",
        "fresh": [("uk", {"snapshot": True})],
        "sql": """
SELECT address1, town, postcode, count(*) AS n, to_char(count(*), 'FM999,999,999') AS n_txt, min(company_number) AS ex,
       (SELECT name FROM uk_companies.company c2 WHERE c2.company_number = min(c.company_number)) AS exname,
       (SELECT substring(name FROM '[0-9]{4}-[0-9]{2}-[0-9]{2}')::date FROM uk_companies.meta WHERE key = 'table:company') AS filed
FROM uk_companies.company c
WHERE status = 'Active' AND address1 IS NOT NULL
GROUP BY address1, town, postcode HAVING count(*) > 5000
ORDER BY count(*) DESC LIMIT 25""",
        "cols": [("address1", "Address", "text", None), ("town", "Town", "text", None), ("postcode", "Postcode", "text", None),
                 ("n", "Active companies", "int", None), ("exname", "One of them", "text", "/uk/company/{ex}")],
        "min_rows": 5,
    },
    {
        "slug": "np-uk-small-charity-many-high-earners",
        "theme": "Pay and schools",
        "hook": "{name} (income {income_txt}) reports {staff_n} staff paid over £60,000",
        "title": "Small UK charities with many £60k+ salaries",
        "why": "Charity Commission annual returns: charities with under £1M income that report at least three employees earning over £60,000.",
        "source": "Charity Commission annual return",
        "fresh": [("uk", {"charity": "reg_number", "fin_end": "fin_end"})],
        "sql": """
SELECT c.reg_number, c.name, '£' || to_char(c.income / 1e3, 'FM999,990') || 'K' AS income_txt, c.income, p.staff_over_60k_n AS staff_n, p.fin_end, h.filed
FROM uk.parta p JOIN uk.charity_main c ON c.organisation_number = p.organisation_number
LEFT JOIN LATERAL (SELECT max(coalesce(h.accounts_received, h.ar_received)) AS filed FROM uk.return_history h
              WHERE h.organisation_number = p.organisation_number AND h.fin_end = p.fin_end) h ON true
WHERE p.latest AND p.fin_end >= '2024-06-01' AND c.income < 1000000 AND c.income > 0 AND p.staff_over_60k_n >= 3
  AND c.status ILIKE 'registered%'
ORDER BY p.staff_over_60k_n DESC, c.income ASC LIMIT 25""",
        "cols": [("name", "UK charity", "text", "/uk/charity/{reg_number}"), ("income_txt", "Income", "text", None),
                 ("staff_n", "Staff over £60k", "int", None), ("fin_end", "Year ended", "date", None)],
        "min_rows": 5,
    },
]
