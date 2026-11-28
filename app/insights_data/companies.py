"""Insights: S-1s, IPOs and public companies (slug prefix co-). See app/insights.py for the format."""

from __future__ import annotations

TH = "Companies and rivals"

# Latest S-1 / F-1 / 10-K profile per company (cik without leading zeros), a name for each cik, and every competitor the
# filing names that is itself a company in our database (links.furp = /s1/<cik>).
BASE = r"""
WITH lp AS (SELECT DISTINCT ON (ltrim(cik,'0')) ltrim(cik,'0') AS cik, accession, form, filed, data
            FROM s1_profile ORDER BY ltrim(cik,'0'), filed DESC),
nm AS (SELECT DISTINCT ON (cik) cik, CASE WHEN name = upper(name) THEN initcap(name) ELSE name END AS name FROM (
         SELECT ltrim(cik,'0') AS cik, name, 1 AS p, NULL::date AS f FROM major_companies
         UNION ALL SELECT ltrim(cik,'0'), name, 2, NULL FROM ipo_companies
         UNION ALL SELECT ltrim(cik,'0'), name, 3, filed FROM sec_fin_subs WHERE cik IN (SELECT cik FROM s1_profile)) z
       ORDER BY cik, p, f DESC NULLS LAST),
named AS (SELECT lp.cik AS a, substring(c->'links'->>'furp' from '/s1/0*([0-9]+)') AS b, c->>'name' AS rival,
                 left(c->>'quote',200) AS q, lp.form, lp.filed
          FROM lp, jsonb_array_elements(lp.data->'competitors') c
          WHERE c->'links' ? 'furp' AND c->'links'->>'furp' ~ '^/s1/[0-9]{4,}$')
"""

NONFUND = r"(trust|fund|etf|federal home loan|farm credit|portfolio|l\.?p\.?$|income|bitcoin|ethereum)"

INSIGHTS = [
    {
        "slug": "co-mutual-rivals",
        "theme": TH,
        "hook": "{an} names {bn} as a rival in its latest filing, and {bn} names {an} right back",
        "title": "Rivals that name each other",
        "why": "Two companies each list the other as a competitor in their own annual report or prospectus.",
        "sql": BASE + """
SELECT ca.name AS an, cb.name AS bn, x.a AS acik, x.b AS bcik, x.filed, y.filed AS bfiled
FROM named x JOIN named y ON y.a = x.b AND y.b = x.a AND x.a < x.b
JOIN nm ca ON ca.cik = x.a JOIN nm cb ON cb.cik = x.b
ORDER BY greatest(x.filed, y.filed) DESC LIMIT 25""",
        "cols": [("an", "Company", "text", "/s1/{acik}"), ("bn", "Names as a rival", "text", "/s1/{bcik}"),
                 ("filed", "First filing", "date", None), ("bfiled", "Rival's filing", "date", None)],
        "min_rows": 5,
    },
    {
        "slug": "co-most-named-rival",
        "theme": TH,
        "hook": "{bn} is named as a rival by {n_by} other public filers, including {sample}",
        "title": "Named as a rival by the most other companies",
        "why": "Companies in unrelated industries all say they compete with the same names.",
        "sql": BASE + """
SELECT cb.name AS bn, x.b AS bcik, count(DISTINCT x.a) AS n_by,
       (array_agg(DISTINCT ca.name ORDER BY ca.name))[1] || ', ' || (array_agg(DISTINCT ca.name ORDER BY ca.name))[2] AS sample,
       left(string_agg(DISTINCT ca.name, '; '), 220) AS filers
FROM named x JOIN nm ca ON ca.cik = x.a JOIN nm cb ON cb.cik = x.b
WHERE x.form = '10-K' AND x.b NOT IN ('1288776','1018724','789019','320193','1652044','1326801')
GROUP BY cb.name, x.b HAVING count(DISTINCT x.a) >= 4 ORDER BY n_by DESC LIMIT 25""",
        "cols": [("bn", "Named rival", "text", "/s1/{bcik}"), ("n_by", "Filers naming it", "int", None),
                 ("filers", "Some of them", "text", None)],
        "min_rows": 5,
    },
    {
        "slug": "co-ipo-names-public-rival",
        "theme": TH,
        "hook": "{an}'s IPO filing names {bn} as a rival, and the filing says so in black and white",
        "title": "IPO filers that name a public rival",
        "why": "What a company about to go public says, in its own words, about the incumbents it expects to fight.",
        "sql": """
WITH nm AS (SELECT DISTINCT ON (cik) cik, CASE WHEN name = upper(name) THEN initcap(name) ELSE name END AS name FROM (
         SELECT ltrim(cik,'0') AS cik, name, 1 AS p, NULL::date AS f FROM major_companies
         UNION ALL SELECT ltrim(cik,'0'), name, 2, NULL FROM ipo_companies
         UNION ALL SELECT ltrim(cik,'0'), name, 3, filed FROM sec_fin_subs WHERE cik IN (SELECT cik FROM s1_profile)) z
       ORDER BY cik, p, f DESC NULLS LAST),
r AS (SELECT DISTINCT ON (ltrim(p.cik,'0'), substring(c->'links'->>'furp' from '/s1/0*([0-9]+)'))
             ltrim(p.cik,'0') AS a, substring(c->'links'->>'furp' from '/s1/0*([0-9]+)') AS b,
             c->'links'->>'furp_name' AS bname, left(c->>'quote',200) AS q, p.form, p.filed
      FROM s1_profile p, jsonb_array_elements(p.data->'competitors') c
      WHERE p.form ~ '^(S|F)-1' AND c->'links'->>'furp' ~ '^/s1/[0-9]{4,}$'
      ORDER BY ltrim(p.cik,'0'), substring(c->'links'->>'furp' from '/s1/0*([0-9]+)'), p.filed DESC)
SELECT nm.name AS an, r.a AS acik, r.bname AS bn, r.b AS bcik, r.form, r.filed, r.q
FROM r JOIN nm ON nm.cik = r.a WHERE r.b <> r.a ORDER BY r.filed DESC, nm.name LIMIT 25""",
        "cols": [("an", "IPO filer", "text", "/s1/{acik}"), ("bn", "Rival it names", "text", "/s1/{bcik}"),
                 ("form", "Form", "text", None), ("filed", "Filed", "date", None), ("q", "Its words", "text", None)],
        "min_rows": 5,
    },
    {
        "slug": "co-rival-everywhere",
        "theme": TH,
        "hook": "{rival} is named as a rival by {n_cos} companies in {inds} different industries, from {sample}",
        "title": "The rival that shows up in every industry",
        "why": "Companies as different as a hotel chain and a chip maker list the same competitor in their latest annual reports.",
        "sql": """
WITH r AS (SELECT DISTINCT ltrim(p.cik,'0') AS cik, regexp_replace(c->>'name',' \\(.*$','') AS rival
           FROM s1_profile p, jsonb_array_elements(p.data->'competitors') c
           WHERE p.form = '10-K' AND p.filed >= '2026-01-01' AND length(c->>'name') >= 4),
s AS (SELECT DISTINCT ON (cik) cik, sic, name FROM (
        SELECT ltrim(cik,'0') AS cik, sic, name FROM major_companies WHERE sic IS NOT NULL AND sic <> 'none'
        UNION ALL SELECT ltrim(cik,'0'), sic, name FROM ipo_companies WHERE sic IS NOT NULL) z ORDER BY cik, sic)
SELECT r.rival, count(*) AS n_cos, count(DISTINCT left(s.sic,2)) AS inds,
       (array_agg(s.name ORDER BY s.name))[1] || ' to ' || (array_agg(s.name ORDER BY s.name DESC))[1] AS sample,
       left(string_agg(DISTINCT s.name, '; '), 200) AS filers
FROM r JOIN s USING (cik) GROUP BY r.rival HAVING count(DISTINCT left(s.sic,2)) >= 5
ORDER BY inds DESC, n_cos DESC LIMIT 25""",
        "cols": [("rival", "Named rival", "text", None), ("n_cos", "Companies naming it", "int", None),
                 ("inds", "Industries (2-digit SIC)", "int", None), ("filers", "Some of them", "text", None)],
        "min_rows": 4,
    },
    {
        "slug": "co-risk-names-rival",
        "theme": TH,
        "hook": "{name} names {rival} in its competitor list, then again in a \"{cat}\" risk factor",
        "title": "A rival that shows up in the risk factors",
        "why": "Companies list competitors in one section, then turn up again as a supplier, customer or host in the risk factors.",
        "sql": BASE + """
, rr AS (SELECT DISTINCT ON (lp.cik, c->>'name') lp.cik, lp.form, lp.filed, c->>'name' AS rival, r->>'title' AS title,
                r->>'body' AS body, r->>'category' AS cat
         FROM lp, jsonb_array_elements(lp.data->'competitors') c, jsonb_array_elements(lp.data->'risks') r
         WHERE length(c->>'name') >= 6 AND c->>'name' ~ '^[A-Z]' AND c->>'name' NOT IN ('Target','Total','International','Sally','Microsoft','Amazon','Apple')
           AND r->>'body' LIKE '%' || (c->>'name') || '%'
           AND r->>'category' IN ('technology / security','financial / liquidity','customer concentration','legal / IP','regulatory')
           AND r->>'body' ~* '(rely|relies|reliance|depend|host|distribut|supplier|customer)'
         ORDER BY lp.cik, c->>'name', lp.filed DESC)
SELECT nm.name, rr.cik, rr.rival, rr.filed, rr.cat, left(rr.title,150) AS title,
       left((regexp_match(rr.body, '(.{0,100}' || regexp_replace(rr.rival,'([^A-Za-z0-9 ])','.','g') || '.{0,100})'))[1], 220) AS ctx
FROM rr JOIN nm USING (cik)
WHERE position(lower(split_part(rr.rival,' ',1)) in lower(nm.name)) = 0 AND rr.filed >= current_date - 400
ORDER BY rr.filed DESC, nm.name LIMIT 25""",
        "cols": [("name", "Company", "text", "/s1/{cik}"), ("rival", "Rival named", "text", None),
                 ("cat", "Risk category", "text", None), ("title", "Risk factor", "text", None), ("ctx", "In context", "text", None)],
        "min_rows": 5,
    },
    {
        "slug": "co-few-customers-pay",
        "theme": TH,
        "hook": "{name} warns that its biggest customers make up about {pct}% of its revenue",
        "title": "Companies that depend on a few customers",
        "why": "Risk factors in recent filings that give the share of revenue coming from the largest customer.",
        "sql": BASE + """
, x AS (SELECT lp.cik, lp.form, lp.filed, left(r->>'title',140) AS title,
               (regexp_match(r->>'body', '(?:customer|client)s?\\M[^.]{0,140}?([0-9]{2})(?:\\.[0-9])?% of (?:our |its )?(?:total |net )?(?:revenue|net sales|sales)', 'i'))[1]::int AS pct,
               (regexp_match(r->>'body', '(.{0,60}(?:customer|client)s?\\M[^.]{0,140}?[0-9]{2}(?:\\.[0-9])?% of (?:our |its )?(?:total |net )?(?:revenue|net sales|sales).{0,40})', 'i'))[1] AS ctx
        FROM lp, jsonb_array_elements(lp.data->'risks') r
        WHERE lp.filed >= current_date - 400 AND r->>'category' = 'customer concentration')
SELECT nm.name, x.cik, x.form, x.filed, x.pct, left(x.ctx,220) AS ctx
FROM x JOIN nm USING (cik) WHERE x.pct >= 40 ORDER BY x.pct DESC, x.filed DESC LIMIT 25""",
        "cols": [("name", "Company", "text", "/s1/{cik}"), ("pct", "Share of revenue (%)", "int", None),
                 ("form", "Form", "text", None), ("filed", "Filed", "date", None), ("ctx", "Its words", "text", None)],
        "min_rows": 5,
    },
    {
        "slug": "co-ipo-serial-withdrawn",
        "theme": TH,
        "hook": "{name} has filed to go public {filed_n} times and pulled the plan {rw} times",
        "title": "Companies that keep withdrawing their IPO",
        "why": "Registration statements filed, then withdrawn (form RW), again and again.",
        "sql": """
SELECT c.cik, c.name, count(*) FILTER (WHERE f.form = 'RW') AS rw,
       count(*) FILTER (WHERE f.form IN ('S-1','F-1')) AS filed_n,
       count(*) FILTER (WHERE f.form = '424B4') AS priced,
       max(f.filed) FILTER (WHERE f.form = 'RW') AS last_rw, c.lead_underwriters
FROM ipo_filings f JOIN ipo_companies c USING (cik)
GROUP BY c.cik, c.name, c.lead_underwriters
HAVING count(*) FILTER (WHERE f.form = 'RW') >= 3 AND max(f.filed) FILTER (WHERE f.form = 'RW') >= current_date - 400
ORDER BY rw DESC, last_rw DESC LIMIT 25""",
        "cols": [("name", "Company", "text", "/ipos/{cik}"), ("filed_n", "Initial filings", "int", None), ("rw", "Withdrawals", "int", None),
                 ("priced", "Priced deals", "int", None), ("last_rw", "Last withdrawal", "date", None),
                 ("lead_underwriters", "Lead underwriters", "text", None)],
        "min_rows": 5,
    },
    {
        "slug": "co-underwriters-withdrawn",
        "theme": TH,
        "hook": "{wd} of {cos} IPOs led by {name} since 2025 were withdrawn",
        "title": "Underwriters with the most pulled IPOs",
        "why": "Lead underwriters whose registered deals since 2025 ended in a withdrawal, against how many they priced.",
        "sql": """
SELECT * FROM (SELECT u.name, replace(u.name_key, ' ', '-') AS ukey, count(DISTINCT o.cik) AS cos,
       count(DISTINCT o.cik) FILTER (WHERE c.withdrawn >= '2025-01-01' AND (c.priced IS NULL OR c.priced < c.withdrawn OR c.priced < '2025-01-01')) AS wd,
       count(DISTINCT o.cik) FILTER (WHERE c.priced >= '2025-01-01' AND (c.withdrawn IS NULL OR c.withdrawn < c.priced)) AS priced
FROM ipo_offering_underwriters o JOIN ipo_underwriters u USING (name_key) JOIN ipo_companies c ON c.cik = o.cik
WHERE o.lead AND o.name_key NOT LIKE '%contents%' AND length(u.name) > 4
  AND o.accession IN (SELECT accession FROM ipo_offerings WHERE filed >= '2025-01-01')
GROUP BY u.name, u.name_key
HAVING count(DISTINCT o.cik) >= 8
   AND count(DISTINCT o.cik) FILTER (WHERE c.withdrawn >= '2025-01-01' AND (c.priced IS NULL OR c.priced < c.withdrawn OR c.priced < '2025-01-01')) >= 3
ORDER BY 1) t ORDER BY wd::numeric / cos DESC, wd DESC LIMIT 25""",
        "cols": [("name", "Lead underwriter", "text", "/ipos/underwriters/{ukey}"), ("cos", "Companies it led", "int", None),
                 ("wd", "Withdrawn", "int", None), ("priced", "Priced", "int", None)],
        "min_rows": 5,
    },
    {
        "slug": "co-micro-ipos",
        "theme": TH,
        "hook": "{name} priced an IPO that raised just {proceeds_m}",
        "title": "The smallest IPOs of the year",
        "why": "While some 2026 listings raise billions, these raised a few million dollars.",
        "sql": """
SELECT * FROM (SELECT DISTINCT ON (o.cik) o.cik, c.name, o.filed, o.price, o.shares_offered, o.proceeds, o.exchange, o.ticker, c.lead_underwriters
FROM ipo_offerings o JOIN ipo_companies c USING (cik)
WHERE o.role = 'final' AND o.is_ipo AND o.filed >= '2026-01-01' AND o.proceeds BETWEEN 500000 AND 20000000
ORDER BY o.cik, o.filed DESC) t ORDER BY proceeds ASC LIMIT 25""",
        "cols": [("name", "Company", "text", "/ipos/{cik}"), ("proceeds", "Raised", "money", None), ("price", "Price per share", "money", None),
                 ("exchange", "Exchange", "text", None), ("filed", "Priced", "date", None), ("lead_underwriters", "Underwriters", "text", None)],
        "min_rows": 5,
    },
    {
        "slug": "co-ipo-lobbies-washington",
        "theme": "Power and politics",
        "hook": "{name} went public in {yr} and has already spent {spent_m} lobbying Washington since 2025",
        "title": "New IPOs that already lobby Congress",
        "why": "Companies that filed or priced IPOs since 2024 and show up as clients in federal lobbying reports.",
        "sql": """
SELECT c.cik, c.name, extract(year FROM coalesce(c.priced, c.first_filed))::int AS yr, sum(y.spent) AS spent,
       min(x.dst_key::int) AS client_id, c.lead_underwriters
FROM ipo_companies c
JOIN xlinks x ON x.src_kind = 'sec' AND x.src_key = ltrim(c.cik,'0') AND x.dst_kind = 'lda_client'
JOIN lda_client_years y ON y.client_id = x.dst_key::int AND y.year >= 2025
WHERE c.last_filed >= '2026-01-01' AND c.first_filed >= '2024-01-01' AND c.name !~* 'acquisition|spac'
GROUP BY c.cik, c.name, c.priced, c.first_filed, c.lead_underwriters
HAVING sum(y.spent) >= 100000 ORDER BY spent DESC LIMIT 25""",
        "cols": [("name", "Company", "text", "/lobbying/client/{client_id}"), ("spent", "Lobbying spend since 2025", "money", None),
                 ("yr", "IPO year", "year", None), ("lead_underwriters", "Underwriters", "text", "/ipos/{cik}")],
        "min_rows": 5,
    },
    {
        "slug": "co-ipo-federal-money",
        "theme": "Power and politics",
        "hook": "{name} listed on the stock market this year and holds {tot_m} in federal awards since 2024",
        "title": "New IPOs already on the federal payroll",
        "why": "Recent IPO companies that appear as recipients of federal contracts and grants.",
        "sql": """
WITH c AS (SELECT cik, name, priced FROM ipo_companies WHERE priced >= '2025-01-01' AND last_filed >= '2025-06-01' AND first_filed >= '2024-06-01'
             AND name !~* 'acquisition|spac'),
u AS (SELECT c.*, x.dst_key AS uei FROM c JOIN xlinks x ON x.src_kind = 'sec' AND x.src_key = ltrim(c.cik,'0') AND x.dst_kind = 'fed')
SELECT u.cik, u.name, u.priced, u.uei, a.tot, a.n
FROM u CROSS JOIN LATERAL (SELECT sum(obligation) AS tot, count(*) AS n FROM usa_awards a WHERE a.recipient_uei = u.uei AND a.fiscal_year >= 2024) a
WHERE a.tot >= 1000000 ORDER BY a.tot DESC LIMIT 25""",
        "cols": [("name", "Company", "text", "/federal-spending/recipient/{uei}"), ("tot", "Federal awards since FY2024", "money", None),
                 ("n", "Award records", "int", None), ("priced", "IPO priced", "date", "/ipos/{cik}")],
        "min_rows": 5,
        "timeout_hint": "usa_awards lateral by uei index",
    },
    {
        "slug": "co-ipo-prior-private-raise",
        "theme": TH,
        "hook": "Before its IPO filing, {name} had raised {sold_m} privately through Form D notices",
        "title": "What IPO filers raised in private before going public",
        "why": "Form D offerings by companies that filed an S-1 or F-1 in the last year and a half.",
        "sql": """
WITH f AS (SELECT lpad(c.cik,10,'0') AS c10, c.cik, c.name, c.first_filed, c.priced FROM ipo_companies c
           WHERE c.first_filed >= '2025-06-01' AND c.last_filed >= '2026-06-01' AND c.name !~* 'acquisition|spac|etf|trust')
SELECT f.cik, f.name, f.first_filed, f.priced, count(*) AS offerings, sum(o.latest_sold) AS sold,
       extract(year FROM min(o.first_date))::int AS since
FROM f JOIN sec_formd_offerings o ON o.cik = f.c10
GROUP BY f.cik, f.name, f.first_filed, f.priced HAVING sum(o.latest_sold) >= 50000000 AND sum(o.latest_sold) < 5e10 AND sum(o.investors) >= 25
ORDER BY sold DESC LIMIT 25""",
        "cols": [("name", "Company", "text", "/corporate/form-d/cik/{cik}"), ("sold", "Sold in Form D offerings", "money", None),
                 ("offerings", "Offerings", "int", None), ("since", "Since", "year", None), ("first_filed", "IPO filing", "date", "/ipos/{cik}")],
        "min_rows": 5,
    },
    {
        "slug": "co-shell-address-mailbox",
        "theme": TH,
        "hook": "{n_filers} companies that filed IPO paperwork this year all list the same address: {st}, {city}",
        "title": "One address, a handful of would-be public companies",
        "why": "Several registration filers sharing one street address, often a registered-agent or shared office.",
        "sql": """
SELECT upper(street) AS st, city, state, zip, count(*) AS n_filers, count(*) FILTER (WHERE priced IS NOT NULL) AS priced,
       left(string_agg(name, '; ' ORDER BY last_filed DESC), 180) AS names, max(last_filed) AS last_filed, min(cik) AS cik
FROM ipo_companies
WHERE street IS NOT NULL AND street <> '' AND last_filed >= '2025-06-01' AND name !~* '(trust|etf|fund|bitcoin|ether|coin|acquisition|spac|gigcapital|equity partners|capital corp|alliance corp)' AND name !~ ' ([IVX]+|[0-9]+),? ?(Inc\\.?|Corp\\.?|Ltd\\.?)?$'
GROUP BY 1,2,3,4 HAVING count(*) >= 2 ORDER BY n_filers DESC, last_filed DESC LIMIT 25""",
        "cols": [("st", "Address", "text", None), ("city", "City", "text", None), ("n_filers", "Filers", "int", None), ("names", "Who", "text", "/ipos/{cik}"),
                 ("last_filed", "Latest filing", "date", None)],
        "min_rows": 5,
    },
    {
        "slug": "co-ceo-pay-vs-loss",
        "theme": TH,
        "hook": "{entity_name} reported {peo_total_m} in CEO pay for a year it lost {loss_m}",
        "title": "Big CEO pay, bigger losses",
        "why": "Pay-versus-performance disclosures set next to the net loss for the same fiscal year.",
        "sql": """
SELECT * FROM (SELECT DISTINCT ON (e.cik) e.cik, e.entity_name, e.period_end, e.peo_total, e.neo_avg_total, -f.value AS loss
FROM sec_exec_pay e JOIN sec_fin_subs s ON s.cik = e.cik AND s.period = e.period_end AND s.form = '10-K'
JOIN sec_fin_facts f ON f.adsh = s.adsh AND f.tag = 'NetIncomeLoss' AND f.qtrs = 4 AND f.ddate = e.period_end
WHERE e.period_end >= '2025-06-01' AND e.peo_total >= 10000000 AND f.value <= -50000000
ORDER BY e.cik, e.period_end DESC) t ORDER BY peo_total / loss DESC LIMIT 25""",
        "cols": [("entity_name", "Company", "text", "/corporate/company/{cik}"), ("peo_total", "CEO pay reported", "money", None),
                 ("neo_avg_total", "Avg. other top execs", "money", None), ("loss", "Net loss", "money", None), ("period_end", "Fiscal year end", "date", None)],
        "min_rows": 5,
    },
    {
        "slug": "co-buyback-while-losing",
        "theme": TH,
        "hook": "{name} spent {buybacks_m} buying back its own stock in a year it lost {loss_m}",
        "title": "Buying back stock while losing money",
        "why": "Annual repurchases set against a net loss for the same year (funds and trusts excluded).",
        "sql": f"""
SELECT * FROM (SELECT DISTINCT ON (cik) cik, name, period_end, buybacks, -net_income AS loss, form, filed
FROM sec_buybacks
WHERE period_end >= '2025-06-01' AND qtrs = 4 AND net_income < 0 AND buybacks >= 100000000
  AND name !~* '{NONFUND}' AND name !~* 'real estate|reit|holdings? trust'
ORDER BY cik, period_end DESC) t ORDER BY buybacks DESC LIMIT 25""",
        "cols": [("name", "Company", "text", "/corporate/company/{cik}#buybacks"), ("buybacks", "Stock repurchased", "money", None),
                 ("loss", "Net loss", "money", None), ("period_end", "Fiscal year end", "date", None)],
        "min_rows": 5,
    },
    {
        "slug": "co-buyback-beats-profit",
        "theme": TH,
        "hook": "{name} bought back {buybacks_m} of stock, more than double its {ni_m} profit",
        "title": "Buybacks more than double the profit",
        "why": "Repurchases that dwarf net income in the same fiscal year.",
        "sql": f"""
SELECT * FROM (SELECT DISTINCT ON (cik) cik, name, period_end, buybacks, net_income AS ni, round(buybacks / net_income, 1) AS ratio
FROM sec_buybacks
WHERE period_end >= '2025-06-01' AND qtrs = 4 AND net_income > 0 AND buybacks > 2 * net_income AND buybacks >= 500000000
  AND name !~* '{NONFUND}'
ORDER BY cik, period_end DESC) t ORDER BY buybacks DESC LIMIT 25""",
        "cols": [("name", "Company", "text", "/corporate/company/{cik}#buybacks"), ("buybacks", "Stock repurchased", "money", None),
                 ("ni", "Net income", "money", None), ("ratio", "Buybacks / profit", "text", None)],
        "min_rows": 5,
    },
    {
        "slug": "co-insiders-sell-company-buys",
        "theme": TH,
        "hook": "At {name}, insiders sold {sold_m} of stock in one quarter while the company itself repurchased {bb_m}",
        "title": "Insiders selling more than the company buys back",
        "why": "Open-market insider sales in a quarter that exceed what the company spent on its own repurchases.",
        "sql": """
SELECT s.issuer_cik AS cik, (SELECT name FROM sec_buybacks b WHERE b.cik = s.issuer_cik LIMIT 1) AS name, s.quarter_end,
       sum(s.value) AS sold, max(s.quarter_buybacks) AS bb, count(DISTINCT s.owner_cik) AS insiders
FROM sec_buyback_sales s
WHERE s.trans_date >= current_date - 240 AND s.value > 0 AND s.value < 5e9 AND s.quarter_buybacks IS NOT NULL
GROUP BY s.issuer_cik, s.quarter_end
HAVING count(DISTINCT s.owner_cik) >= 3 AND sum(s.value) > 1.5 * max(s.quarter_buybacks) AND sum(s.value) >= 20000000
ORDER BY sold DESC LIMIT 25""",
        "cols": [("name", "Company", "text", "/corporate/company/{cik}"), ("sold", "Insider sales in quarter", "money", None),
                 ("bb", "Company buybacks", "money", None), ("insiders", "Insiders selling", "int", None), ("quarter_end", "Quarter ending", "date", None)],
        "min_rows": 5,
    },
]
