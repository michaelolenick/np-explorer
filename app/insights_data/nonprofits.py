"""Nonprofit and cross-table insights: power, pay and oddities (owner, 2026-11-28).

Every query is read-only, one SELECT, latest filing per EIN (superseded = false), at most 25 rows. Entities only in
hooks and columns (no individuals' names).
"""

ORG = "/org/{ein}"

INSIGHTS = [
    {
        "slug": "np-zero-staff-pass-through",
        "theme": "Nonprofit oddities",
        "hook": "{org_name} reports {rev_m} in revenue, zero employees and almost no payroll",
        "title": "Billions in revenue, nobody on the payroll",
        "why": "These filers report no employees and next to nothing in salaries, yet move hundreds of millions through the books.",
        "sql": """
SELECT * FROM (
  SELECT DISTINCT ON (f.ein) f.ein, f.org_name, f.state, f.tax_year, f.total_revenue AS rev, f.total_expenses AS spent,
         coalesce(e.pay_total, 0) AS pay
  FROM filings f
  JOIN organizations o ON o.ein = f.ein
  LEFT JOIN expense_breakdown e ON e.filing_id = f.id
  WHERE f.tax_year = 2024 AND f.superseded = false AND f.form_type = '990' AND f.num_employees = 0
    AND f.total_revenue > 100000000 AND coalesce(o.daf_sponsor, false) = false
    AND coalesce(e.pay_total, 0) < 0.01 * greatest(f.total_expenses, 1)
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
        "sql": """
SELECT * FROM (
  SELECT DISTINCT ON (f.ein) f.ein, f.org_name, f.state, e.pay_total AS pay, e.total_expenses AS spent,
         round(e.pay_total * 100.0 / e.total_expenses)::int AS pct
  FROM expense_breakdown e JOIN filings f ON f.id = e.filing_id AND f.superseded = false
  WHERE e.tax_year = 2024 AND f.form_type = '990' AND f.num_employees = 0 AND e.pay_total > 100000000 AND e.total_expenses > 0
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
        "sql": """
SELECT * FROM (
  SELECT DISTINCT ON (f.ein) f.ein, f.org_name, f.state, f.contributions AS contrib, f.fundraising_expenses AS fund,
         round(f.fundraising_expenses * 100.0 / f.contributions)::int AS pct, f.total_revenue AS rev
  FROM filings f
  WHERE f.tax_year = 2024 AND f.superseded = false AND f.form_type = '990' AND f.contributions > 100000
    AND f.fundraising_expenses > 1000000 AND f.fundraising_expenses > 1.2 * f.contributions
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
        "sql": """
WITH d AS (
  SELECT DISTINCT ON (l.ein) l.ein, l.tax_year, l.filing_id,
         sum(l.balance_due) OVER (PARTITION BY l.filing_id) AS bal, count(*) OVER (PARTITION BY l.filing_id) AS n
  FROM insider_loans l
  WHERE l.tax_year >= 2022 AND l.in_default AND l.balance_due > 0
  ORDER BY l.ein, l.tax_year DESC)
SELECT d.ein, f.org_name, f.state, d.tax_year, d.bal, d.n, f.total_revenue AS rev,
       round(d.bal * 100.0 / f.total_revenue)::int AS pct
FROM d JOIN filings f ON f.id = d.filing_id AND f.superseded = false
WHERE f.total_revenue > 0 AND d.bal >= 500000
ORDER BY d.bal / f.total_revenue DESC LIMIT 25""",
        "cols": [("org_name", "Organization", "text", ORG), ("state", "State", "text", None), ("tax_year", "Tax year", "year", None),
                 ("bal", "Loan balance in default", "money", None), ("n", "Loans", "int", None), ("rev", "Revenue", "money", None),
                 ("pct", "Balance as % of revenue", "pct", None)],
        "min_rows": 5,
    },
    {
        "slug": "np-revenue-jump",
        "theme": "Nonprofit oddities",
        "hook": "{org_name} went from {r23_m} in revenue to {r24_m} in a single year",
        "title": "From small to enormous in one tax year",
        "why": "Mostly gifts: each of these reported under $50M for two years running, then a 2024 return with at least 20 times the prior year, nearly all of it contributions.",
        "sql": """
SELECT a.ein, a.org_name, a.state, c.total_revenue AS r22, b.total_revenue AS r23, a.total_revenue AS r24,
       a.total_assets_eoy AS assets, a.num_employees AS emp
FROM filings a
JOIN filings b ON b.ein = a.ein AND b.tax_year = 2023 AND b.superseded = false AND b.form_type = '990'
JOIN filings c ON c.ein = a.ein AND c.tax_year = 2022 AND c.superseded = false AND c.form_type = '990'
WHERE a.tax_year = 2024 AND a.superseded = false AND a.form_type = '990'
  AND b.total_revenue BETWEEN 300000 AND 50000000 AND c.total_revenue BETWEEN 300000 AND 50000000
  AND a.total_revenue > 20 * b.total_revenue AND a.contributions > 0.5 * a.total_revenue
ORDER BY a.total_revenue DESC LIMIT 25""",
        "cols": [("org_name", "Organization", "text", ORG), ("state", "State", "text", None), ("r22", "2022 revenue", "money", None),
                 ("r23", "2023 revenue", "money", None), ("r24", "2024 revenue", "money", None), ("assets", "Assets end of 2024", "money", None),
                 ("emp", "Employees", "int", None)],
        "min_rows": 5,
    },
    {
        "slug": "np-revenue-collapse",
        "theme": "Nonprofit oddities",
        "hook": "{org_name} reported {r23_m} in 2023 revenue, then {r24_m} in 2024",
        "title": "Nine-figure years that did not repeat",
        "why": "Organizations that took in over $50M in 2023 and less than a tenth of that in 2024, while still spending: typically a one-time endowment gift.",
        "sql": """
SELECT a.ein, a.org_name, a.state, b.total_revenue AS r23, a.total_revenue AS r24, a.total_expenses AS spent, a.num_employees AS emp
FROM filings a
JOIN filings b ON b.ein = a.ein AND b.tax_year = 2023 AND b.superseded = false AND b.form_type = '990'
WHERE a.tax_year = 2024 AND a.superseded = false AND a.form_type = '990'
  AND b.total_revenue > 50000000 AND a.total_revenue > 0 AND a.total_revenue < 0.1 * b.total_revenue
  AND a.total_expenses > 0.3 * b.total_expenses
ORDER BY b.total_revenue DESC LIMIT 25""",
        "cols": [("org_name", "Organization", "text", ORG), ("state", "State", "text", None), ("r23", "2023 revenue", "money", None),
                 ("r24", "2024 revenue", "money", None), ("spent", "2024 expenses", "money", None), ("emp", "Employees", "int", None)],
        "min_rows": 5,
    },
    {
        "slug": "np-revoked-still-filing",
        "theme": "Nonprofit oddities",
        "hook": "The IRS list says {legal_name} lost its exemption in {rev_year}, yet it filed a return reporting {rev_m}",
        "title": "Revoked on the IRS list, still filing big returns",
        "why": "Organizations on the IRS auto-revocation list, with no reinstatement date, that filed a 2023 or later return with over $20M in revenue.",
        "sql": """
SELECT * FROM (
  SELECT DISTINCT ON (r.ein) r.ein, r.legal_name, r.state, r.revocation_date, extract(year FROM r.revocation_date)::int AS rev_year,
         f.tax_year, f.total_revenue AS rev, f.total_assets_eoy AS assets
  FROM irs_revocations r JOIN filings f ON f.ein = r.ein AND f.superseded = false AND f.tax_year >= 2023
  WHERE r.reinstatement_date IS NULL AND r.revocation_date < '2020-01-01' AND f.total_revenue > 20000000
    AND coalesce(r.state, '') <> ''
  ORDER BY r.ein, f.tax_year DESC) t
ORDER BY rev DESC LIMIT 25""",
        "cols": [("legal_name", "Organization", "text", ORG), ("state", "State", "text", None), ("revocation_date", "Revocation date", "date", None),
                 ("tax_year", "Latest return", "year", None), ("rev", "Revenue reported", "money", None), ("assets", "Assets", "money", None)],
        "min_rows": 5,
    },
    {
        "slug": "np-small-org-big-federal-awards",
        "theme": "Power and politics",
        "hook": "{name} reports {rev_m} in revenue but received {total_m} in federal awards in {fy}",
        "title": "Tiny filers, huge federal awards",
        "why": "Nonprofits whose latest return shows under $1M of revenue, matched by EIN and state to a federal award recipient with at least ten times that in 2024 awards.",
        "sql": """
SELECT u.recipient_ein AS ein, o.name, o.state, u.fiscal_year AS fy, u.total, u.top_agency AS agency, o.latest_total_revenue AS rev,
       o.latest_filing_year AS ly, round(u.total / o.latest_total_revenue) AS x
FROM usa_recipient_totals u JOIN organizations o ON o.ein = u.recipient_ein
WHERE u.fiscal_year = 2024 AND u.kind = 'assistance' AND u.total > 2000000 AND u.nonprofit AND u.state = o.state
  AND o.latest_total_revenue BETWEEN 10000 AND 1000000 AND o.latest_filing_year >= 2023
  AND u.total >= 5 * o.latest_total_revenue
  AND o.name !~* 'UNIVERSITY|TRIBE|COLLEGE|SCHOOL|COUNTY|CITY OF|HOUSING AUTH'
ORDER BY u.total / o.latest_total_revenue DESC LIMIT 25""",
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
        "sql": """
SELECT * FROM (
  SELECT DISTINCT ON (l.client_ein) l.client_ein AS ein, o.name, o.state, l.year, l.spent, l.client_id, l.firms,
         o.latest_total_revenue AS rev, round(l.spent * 100 / o.latest_total_revenue)::int AS pct
  FROM lda_client_years l JOIN organizations o ON o.ein = l.client_ein
  WHERE l.year = 2024 AND l.spent >= 200000 AND o.latest_total_revenue >= 50000 AND o.latest_filing_year >= 2023
    AND o.latest_total_revenue < l.spent
  ORDER BY l.client_ein, l.spent DESC) t
ORDER BY spent / rev DESC LIMIT 25""",
        "cols": [("name", "Organization", "text", ORG), ("state", "State", "text", None), ("spent", "Lobbying spend, 2024", "money", "/lobbying/client/{client_id}"),
                 ("rev", "Revenue (latest return)", "money", None), ("pct", "Spend as % of revenue", "pct", None), ("firms", "Firms", "int", None)],
        "min_rows": 5,
    },
    {
        "slug": "np-nonprofits-foreign-agents",
        "theme": "Power and politics",
        "hook": "{registrant}, a US nonprofit with {rev_m} in revenue, registered as a foreign agent",
        "title": "Nonprofits that registered as foreign agents",
        "why": "Foreign Agents Registration Act registrants that are also IRS-registered nonprofits, with the countries of their principals.",
        "sql": """
SELECT * FROM (SELECT DISTINCT ON (l.reg_number) l.reg_number, r.name AS registrant, l.key AS ein, o.latest_total_revenue AS rev, o.latest_filing_year AS ly,
       r.registration_date, r.termination_date, r.n_principals AS principals,
       (SELECT string_agg(DISTINCT initcap(p.country), ', ') FROM fara_principals p WHERE p.reg_number = r.reg_number) AS countries
FROM fara_org_links l
JOIN fara_registrants r ON r.reg_number = l.reg_number
JOIN organizations o ON o.ein = l.key
WHERE l.kind = 'org' AND o.latest_total_revenue > 0
ORDER BY l.reg_number, o.latest_total_revenue DESC) t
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
        "sql": """
SELECT * FROM (
  SELECT DISTINCT ON (o.ein) o.ein, o.name AS org_name, o.state, o.latest_total_revenue AS rev, a.n_patents, a.first_grant, a.last_grant
  FROM ip_links l
  JOIN pat_assignee_orgs a ON a.assignee_id::text = l.src_key
  JOIN organizations o ON o.ein = l.target_key
  WHERE l.src_kind = 'assignee' AND l.target_kind = 'org' AND l.match = 'EXACT' AND o.ntee ~ '^(B|U|H)'
    AND o.latest_total_revenue > 0 AND o.latest_total_revenue < 10000000 AND o.latest_filing_year >= 2022 AND a.n_patents >= 20
  ORDER BY o.ein, a.n_patents DESC) t
ORDER BY n_patents DESC LIMIT 25""",
        "cols": [("org_name", "Organization", "text", ORG), ("state", "State", "text", None), ("n_patents", "Patents", "int", None),
                 ("rev", "Revenue (latest return)", "money", None), ("first_grant", "First patent", "date", None), ("last_grant", "Latest patent", "date", None)],
        "min_rows": 5,
    },
    {
        "slug": "np-address-pileup",
        "theme": "Nonprofit oddities",
        "hook": "{orgs_txt} nonprofits list {street}, {city} as their address",
        "title": "One street address, thousands of nonprofits",
        "why": "Non-PO-box addresses shared by 100 or more filing nonprofits, often a trustee, bank or family-foundation administrator doing the paperwork.",
        "sql": """
SELECT initcap(min(street)) AS street, city, state, count(*) AS orgs, to_char(count(*), 'FM999,999,999') AS orgs_txt, sum(latest_total_revenue) AS rev, min(ein) AS ein,
       (SELECT o2.name FROM organizations o2 WHERE o2.ein = min(o.ein)) AS example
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
        "sql": """
SELECT * FROM (
  SELECT DISTINCT ON (p.ein) p.ein, f.org_name, f.state, p.noncharitable_assets AS nca, p.qualifying_distributions AS qd,
         round(p.qualifying_distributions * 100.0 / p.noncharitable_assets, 1) AS pct
  FROM pf_payout p JOIN filings f ON f.id = p.filing_id AND f.superseded = false
  WHERE p.tax_year = 2024 AND p.noncharitable_assets > 300000000 AND p.qualifying_distributions < 0.02 * p.noncharitable_assets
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
        "sql": """
SELECT * FROM (
  SELECT DISTINCT ON (g.recipient_ein) g.recipient_ein AS ein, o.name, o.state, g.grantor_ein, g.grantor_name, g.last_amount AS amt,
         o.latest_total_revenue AS rev, round(g.last_amount * 100 / o.latest_total_revenue)::int AS pct, g.n_grants AS grants
  FROM org_funders g JOIN organizations o ON o.ein = g.recipient_ein
  WHERE g.last_year = 2024 AND g.last_amount >= 5000000 AND o.latest_filing_year = 2024 AND o.latest_total_revenue > 1000000
    AND g.last_amount BETWEEN 0.8 * o.latest_total_revenue AND 1.1 * o.latest_total_revenue
    AND g.match = 'EXACT' AND g.grantor_name !~* 'GOOD360|GOODWILL|FEEDING AMERICA'
  ORDER BY g.recipient_ein, g.last_amount DESC) t
ORDER BY amt DESC LIMIT 25""",
        "cols": [("name", "Recipient", "text", ORG), ("grantor_name", "Funder", "text", "/org/{grantor_ein}"), ("amt", "Grants in 2024", "money", None),
                 ("rev", "Recipient's revenue", "money", None), ("pct", "Share of revenue", "pct", None), ("grants", "Years of grants", "int", None)],
        "min_rows": 5,
    },
    {
        "slug": "np-coach-top-paid-person",
        "theme": "Pay and schools",
        "hook": "At {name}, the highest-paid person on the public payroll is a coach, at {pay_m}",
        "title": "Universities where the top salary belongs to a coach",
        "why": "Matching state payroll records to coach job titles: at these public universities the single highest total pay on the payroll is a coach's.",
        "sql": """
SELECT * FROM (
  SELECT DISTINCT ON (p.unitid) p.unitid, c.name, c.state, p.title, p.total_pay AS pay, p.fiscal_year AS fy, y.headcount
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
        "why": "Schedule J compensation: count of people with at least $1M in reportable pay from the organization on its 2024 return.",
        "sql": """
SELECT s.ein, f.org_name, f.state, count(*) AS n_over, sum(s.total_org) AS tot, f.total_revenue AS rev
FROM schedule_j s JOIN filings f ON f.id = s.filing_id AND f.superseded = false
WHERE s.tax_year = 2024 AND s.total_org >= 1000000 AND f.form_type = '990'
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
        "why": "Named special events on 2024 returns where direct expenses exceed gross receipts by 20% or more (benefits to donors and sponsors are often the reason).",
        "sql": """
SELECT * FROM (
  SELECT DISTINCT ON (e.ein, e.name) e.ein, f.org_name, f.state, e.name AS evname, e.gross_receipts AS gross, e.contributions AS gifts,
         e.direct_expenses AS direct, e.net_income AS net
  FROM fundraising_events e JOIN filings f ON f.id = e.filing_id AND f.superseded = false
  WHERE e.tax_year = 2024 AND e.name IS NOT NULL AND e.name <> '' AND e.gross_receipts >= 1000000
    AND e.direct_expenses > 1.2 * e.gross_receipts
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
        "sql": """
SELECT * FROM (
  SELECT DISTINCT ON (f.ein) f.ein, f.org_name, f.state, f.total_revenue AS rev, e.special_event_gross AS gross,
         e.special_event_expenses AS cost, round(e.special_event_gross * 100.0 / f.total_revenue)::int AS pct
  FROM expense_breakdown e JOIN filings f ON f.id = e.filing_id AND f.superseded = false
  WHERE e.tax_year = 2024 AND e.special_event_gross > 5000000 AND e.special_event_expenses > 100000
    AND e.special_event_gross BETWEEN 0.6 * f.total_revenue AND 1.5 * f.total_revenue AND f.total_revenue > 0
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
        "why": "Organizations whose 2024 grants paid out are at least three times their reported revenue: pass-throughs, spend-downs and funds fed by affiliates.",
        "sql": """
SELECT * FROM (
  SELECT DISTINCT ON (f.ein) f.ein, f.org_name, f.state, e.grants_total AS grants, f.total_revenue AS rev, f.contributions AS gifts, f.num_employees AS emp
  FROM expense_breakdown e JOIN filings f ON f.id = e.filing_id AND f.superseded = false
  WHERE e.tax_year = 2024 AND e.grants_total > 50000000 AND e.grants_total > 3 * f.total_revenue AND f.form_type = '990'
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
        "sql": """
SELECT * FROM (
  SELECT DISTINCT ON (f.ein) f.ein, f.org_name, f.state, to_char(f.num_volunteers, 'FM999,999,999') AS vol, f.num_volunteers AS volunteers,
         f.num_employees AS emp, f.total_revenue AS rev
  FROM filings f
  WHERE f.tax_year = 2024 AND f.superseded = false AND f.form_type = '990' AND f.num_volunteers > 20000 AND f.num_volunteers <= 10000000
    AND f.num_employees <= 3 AND f.total_revenue > 0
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
        "why": "The 2024 expense lines for conferences, conventions and meetings make up 40% or more of everything these organizations spent.",
        "sql": """
SELECT * FROM (
  SELECT DISTINCT ON (f.ein) f.ein, f.org_name, f.state, e.conferences_total AS conf, e.total_expenses AS spent,
         round(e.conferences_total * 100.0 / e.total_expenses)::int AS pct, f.num_employees AS emp
  FROM expense_breakdown e JOIN filings f ON f.id = e.filing_id AND f.superseded = false
  WHERE e.tax_year = 2024 AND e.conferences_total > 3000000 AND e.total_expenses > 0 AND e.conferences_total > 0.4 * e.total_expenses
    AND f.form_type = '990'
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
        "sql": """
SELECT c.reg_number, c.name, '$' || to_char(sum(g.total) / 1e6, 'FM999,990.0') || 'M' AS tot_txt, sum(g.total) AS tot,
       '£' || to_char(c.income / 1e6, 'FM999,990.0') || 'M' AS income_txt, count(*) AS funders, max(g.last_year) AS ly,
       round(sum(g.total) / c.income) AS x
FROM uk.us_grant g JOIN uk.charity_main c ON c.reg_number = g.uk_reg::int
WHERE g.last_year >= 2022 AND c.status ILIKE 'registered%' AND c.income >= 100000
GROUP BY c.reg_number, c.name, c.income HAVING sum(g.total) > 5000000 AND sum(g.total) > 2 * c.income
ORDER BY sum(g.total) / c.income DESC LIMIT 25""",
        "cols": [("name", "UK charity", "text", "/uk/charity/{reg_number}"), ("tot_txt", "US grants since 2022", "text", None),
                 ("income_txt", "UK annual income", "text", None), ("funders", "US funders", "int", None), ("x", "Grants as multiple of income", "int", None)],
        "min_rows": 5,
    },
    {
        "slug": "np-uk-fundraising-costs",
        "theme": "Funds and fees",
        "hook": "{name} reports {raise_txt} spent on raising funds against {don_txt} in donations",
        "title": "UK charities whose fundraising bill tops their donations",
        "why": "Latest annual accounts: spending on raising funds (including trading and shops) larger than donations income.",
        "sql": """
SELECT c.reg_number, c.name, c.income, b.fin_end,
       '£' || to_char(b.exp_raising_funds / 1e6, 'FM999,990.0') || 'M' AS raise_txt,
       '£' || to_char(b.inc_donations / 1e6, 'FM999,990.0') || 'M' AS don_txt, b.exp_raising_funds AS raise_exp, b.inc_donations AS donations,
       round(b.exp_raising_funds * 100.0 / b.inc_donations)::int AS pct
FROM uk.partb b JOIN uk.charity_main c ON c.organisation_number = b.organisation_number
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
        "sql": """
SELECT c.reg_number, c.name, '£' || to_char(c.income / 1e6, 'FM999,990.0') || 'M' AS income_txt, c.income, k.status AS co_status,
       k.company_number, c.fin_end
FROM uk.charity_main c JOIN uk_companies.company k ON k.company_number = lpad(c.company_number, 8, '0')
WHERE c.status ILIKE 'registered%' AND k.status <> 'Active' AND c.income > 1000000 AND c.fin_end >= '2024-06-01'
ORDER BY c.income DESC LIMIT 25""",
        "cols": [("name", "UK charity", "text", "/uk/charity/{reg_number}"), ("income_txt", "Income", "text", None),
                 ("co_status", "Company status", "text", "/uk/company/{company_number}"), ("fin_end", "Latest accounts to", "date", None)],
        "min_rows": 5,
    },
    {
        "slug": "np-uk-company-address-pileup",
        "theme": "Nonprofit oddities",
        "hook": "{n_txt} active UK companies share one registered office: {address1}, {town}",
        "title": "One London address, tens of thousands of companies",
        "why": "Active Companies House records grouped by registered-office address; the biggest are company-formation and agent addresses.",
        "sql": """
SELECT address1, town, postcode, count(*) AS n, to_char(count(*), 'FM999,999,999') AS n_txt, min(company_number) AS ex,
       (SELECT name FROM uk_companies.company c2 WHERE c2.company_number = min(c.company_number)) AS exname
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
        "sql": """
SELECT c.reg_number, c.name, '£' || to_char(c.income / 1e3, 'FM999,990') || 'K' AS income_txt, c.income, p.staff_over_60k_n AS staff_n, p.fin_end
FROM uk.parta p JOIN uk.charity_main c ON c.organisation_number = p.organisation_number
WHERE p.latest AND p.fin_end >= '2024-06-01' AND c.income < 1000000 AND c.income > 0 AND p.staff_over_60k_n >= 3
  AND c.status ILIKE 'registered%'
ORDER BY p.staff_over_60k_n DESC, c.income ASC LIMIT 25""",
        "cols": [("name", "UK charity", "text", "/uk/charity/{reg_number}"), ("income_txt", "Income", "text", None),
                 ("staff_n", "Staff over £60k", "int", None), ("fin_end", "Year ended", "date", None)],
        "min_rows": 5,
    },
]
