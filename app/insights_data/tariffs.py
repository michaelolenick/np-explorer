"""Tariff insights (loader/tariff.py): exclusions against campaign money, who objected, and what duties did by country."""

T = "Power and politics"
R = "Companies and rivals"
DOCKETS = "Historical Section 232 exclusion filings (regulations.gov dockets and the Commerce portal extract, 2018 on)"
# a company name that is one common word can collect other firms' donors and links
NAMED = "length(c.key) >= 8 AND c.key LIKE '%% %%'".replace("%%", "%")

INSIGHTS = [
    {
        "slug": "tariff-excused-and-giving",
        "theme": T,
        "hook": "{name} won {granted} steel or aluminum tariff exclusions; its committee and employees report {given_m} in campaign giving",
        "title": "Excused from the tariff, and active in campaigns",
        "why": "Historical: the exclusion process ended in 2025 and these counts run from 2018 to January 2022, where the recovered data ends. Companies granted the most Section 232 exclusions that also show the most federal campaign giving, 2018 to 2026 cycles. "
               "Giving is matched by company name; neither fact implies the other.",
        "source": DOCKETS + "; FEC bulk files",
        "verb": "latest decision posted",
        "fresh": [("tariff", {"sources": ["docket", "money"]}), ("release", {"sources": ["fec"]})],
        "sql": f"""SELECT c.key, c.name, c.granted, c.denied, c.pac_given, c.employee_given,
                   coalesce(c.pac_given,0) + coalesce(c.employee_given,0) AS given, c.last AS filed
                 FROM tariff.companies c WHERE c.granted >= 10 AND coalesce(c.pac_given,0) + coalesce(c.employee_given,0) >= 100000
                   AND {NAMED}
                 ORDER BY given DESC LIMIT 25""",
        "cols": [("name", "Company", "text", "/tariffs/company/{key}"), ("granted", "Exclusions granted", "int", None),
                 ("denied", "Denied", "int", None), ("pac_given", "Given by its committee", "money", None),
                 ("employee_given", "Given by people listing it as employer", "money", None)],
        "min_rows": 5,
    },
    {
        "slug": "tariff-who-objected",
        "theme": R,
        "hook": "{name} filed {objections_filed_n} objections to other companies' tariff exclusions",
        "title": "Who fought the tariff exclusions",
        "why": "Historical: the exclusion process ended in 2025 and these counts run from 2018 to January 2022, where the recovered data ends. The companies that filed the most objections to Section 232 exclusion requests, and how the requests they objected to came out.",
        "source": DOCKETS,
        "verb": "latest filing posted",
        "fresh": [("tariff", {"sources": ["docket"]})],
        "sql": """WITH top AS (SELECT key, name, objections_filed, last FROM tariff.companies
                              WHERE objections_filed >= 100 ORDER BY objections_filed DESC LIMIT 20),
                 o AS (SELECT DISTINCT t.key, CASE WHEN o.docket = '232-portal' THEN 'portal-ER-' || o.request_no ELSE o.request_no END AS req
                       FROM top t JOIN tariff.exclusions o ON o.objector_key = t.key AND o.kind = 'objection')
                 SELECT t.key, t.name, t.objections_filed, count(r.doc_id) AS requests,
                        count(*) FILTER (WHERE r.decision = 'denied') AS denied,
                        count(*) FILTER (WHERE r.decision = 'granted') AS granted, t.last AS filed
                 FROM top t LEFT JOIN o ON o.key = t.key
                 LEFT JOIN tariff.exclusions r ON r.doc_id = o.req AND r.kind = 'request'
                 GROUP BY t.key, t.name, t.objections_filed, t.last
                 ORDER BY t.objections_filed DESC""",
        "cols": [("name", "Objector", "text", "/tariffs/company/{key}"), ("objections_filed", "Objections filed", "int", None),
                 ("requests", "Requests objected to", "int", None), ("denied", "Of those, denied", "int", None),
                 ("granted", "Granted anyway", "int", None)],
        "min_rows": 5,
    },
    {
        "slug": "tariff-duty-share-by-country",
        "theme": R,
        "hook": "Duty on imports from {name} went from {before}% of value in 2017 to {now}% in the latest 12 months",
        "title": "Where the duty bill rose most since 2017",
        "why": "Calculated duty as a share of the value of imports for consumption, 2017 against the latest 12 months, for the 40 largest sources.",
        "source": "U.S. Census Bureau monthly import files",
        "verb": "latest file released",
        "fresh": [("tariff", {"sources": ["census"]})],
        "sql": """WITH m AS (SELECT max(as_of) AS last FROM tariff.loads WHERE name LIKE 'imports_%'),
                 ok AS (SELECT (SELECT count(*) FROM tariff.loads, m WHERE name LIKE 'imports_2017-%') = 12
                           AND (SELECT count(*) FROM tariff.loads, m WHERE name LIKE 'imports_%' AND as_of > m.last - interval '12 months') = 12 AS complete),
                 rel AS (SELECT substring(note FROM 'released (\\d{4}-\\d\\d-\\d\\d)')::date AS filed FROM tariff.loads, m
                         WHERE name LIKE 'imports_%' AND as_of = m.last),
                 a AS (SELECT cty, sum(duty) FILTER (WHERE month < '2018-01-01') AS d17, sum(con_val) FILTER (WHERE month < '2018-01-01') AS v17,
                              sum(duty) FILTER (WHERE month > (SELECT last FROM m) - interval '12 months') AS d,
                              sum(con_val) FILTER (WHERE month > (SELECT last FROM m) - interval '12 months') AS v
                       FROM tariff.month_totals GROUP BY cty),
                 top AS (SELECT * FROM a WHERE v > 0 AND v17 > 0 ORDER BY v DESC LIMIT 40)
                 SELECT t.cty, c.name, round(100.0 * d17 / v17, 1) AS before, round(100.0 * d / v, 1) AS now, v AS value, d AS duty,
                        rel.filed FROM top t JOIN tariff.countries c USING (cty) CROSS JOIN rel CROSS JOIN ok
                 WHERE ok.complete ORDER BY (d / v - d17 / v17) DESC LIMIT 20""",
        "cols": [("name", "Country", "text", "/tariffs/imports?country={cty}"), ("before", "Duty share, 2017 (%)", "text", None),
                 ("now", "Duty share, latest 12 months (%)", "text", None), ("value", "Imports for consumption, 12 months", "money", None),
                 ("duty", "Calculated duty, 12 months", "money", None)],
        "min_rows": 5,
    },
    {
        "slug": "tariff-highest-rate-imports",
        "theme": R,
        "hook": "Imports under HTS {htsno} pay an ordinary tariff of {general}",
        "title": "Big imports with the highest ordinary tariffs",
        "why": "Tariff lines with a general rate of 15% or more, ranked by the value imported in the latest month loaded. Special tariffs come on top and are not counted.",
        "source": "USITC HTS 2026 Revision 24; U.S. Census Bureau import file",
        "verb": "schedule downloaded",
        "fresh": [("tariff", {"sources": ["hts", "census"]})],
        "sql": """WITH h AS (SELECT DISTINCT ON (code) code, htsno, description, path, general FROM tariff.hts
                              WHERE length(code) = 8 AND general ~ '^[0-9.]+%%$' ORDER BY code, seq),
                 m AS (SELECT max(month) AS month FROM tariff.imports),
                 v AS (SELECT left(hts10, 8) AS code, sum(con_val) AS value, sum(duty) AS duty FROM tariff.imports, m
                       WHERE imports.month = m.month GROUP BY 1)
                 SELECT h.code, h.htsno, h.general, right(h.path, 140) AS product, lower(left(h.path, 60)) AS hook_name, v.value, v.duty,
                        to_char(m.month, 'FMMonth YYYY') AS month, (SELECT as_of FROM tariff.loads WHERE name = 'hts_current') AS filed
                 FROM h JOIN v USING (code) CROSS JOIN m WHERE rtrim(h.general, '%%')::numeric >= 15
                 ORDER BY v.value DESC LIMIT 25""".replace("%%", "%"),
        "cols": [("htsno", "HTS number", "text", "/tariffs/code/{code}"), ("product", "Product", "text", None), ("general", "General rate", "text", None),
                 ("month", "Month", "text", None), ("value", "Imports for consumption", "money", None), ("duty", "Calculated duty", "money", None)],
        "min_rows": 5,
    },
    {
        "slug": "tariff-ordinary-rates-cut",
        "theme": R,
        "hook": "The ordinary tariff on HTS {htsno} fell from {was}% in 2017 to {general}",
        "title": "Ordinary tariffs that fell since 2017",
        "why": "While special tariffs were added, these lines' general rate is lower in the current schedule than in 2017. Special tariffs are not counted.",
        "source": "USITC HTS 2026 Revision 24; USITC 2017 tariff database",
        "verb": "schedule downloaded",
        "fresh": [("tariff", {"sources": ["hts"]})],
        "sql": """WITH h AS (SELECT DISTINCT ON (code) code, htsno, path, general FROM tariff.hts
                              WHERE length(code) = 8 AND general ~ '^([0-9.]+%%|Free)$' ORDER BY code, seq)
                 SELECT h.code, h.htsno, h.general, right(h.path, 140) AS product, r.general_pct::float AS was,
                        (SELECT as_of FROM tariff.loads WHERE name = 'hts_current') AS filed
                 FROM h JOIN tariff.rates r ON r.hts8 = h.code AND r.year = 2017
                 WHERE r.general_pct - coalesce(nullif(rtrim(h.general, '%%'), 'Free')::numeric, 0) >= 3
                   AND r.general NOT LIKE '%%/%%'
                 ORDER BY r.general_pct - coalesce(nullif(rtrim(h.general, '%%'), 'Free')::numeric, 0) DESC, h.code LIMIT 25""".replace("%%", "%"),
        "cols": [("htsno", "HTS number", "text", "/tariffs/code/{code}"), ("product", "Product", "text", None),
                 ("was", "General rate, 2017 (%)", "text", None), ("general", "General rate now", "text", None)],
        "min_rows": 3,
    },
]
