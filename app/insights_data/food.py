"""Food recall insights (FDA + USDA FSIS recalls joined to who is behind them)."""

T = "Food and recalls"
EV = "coalesce(r.event_id, r.recall_number)"

# Freshness gate (app/freshness). Every row's `filed` is the publisher's own date of the newest record its numbers come from.
RECALLS = "FDA food enforcement reports and USDA FSIS recalls"
FDA = "FDA food enforcement reports"
FSIS = "USDA FSIS recalls"
RECALL_SOURCES = ["fda_food", "fsis"]


ANNUAL = ["10-K", "10-K/A", "10-KT", "10-KT/A", "20-F", "20-F/A", "40-F", "40-F/A"]


def _fresh(*more):
    return [("release", {"sources": RECALL_SOURCES + list(more)})]


# the newest record behind a firm's linked figures
NEWEST_REPORT = "(SELECT max(x.report_date) FROM food_recalls x WHERE x.firm_id=f.firm_id)"
NEWEST_CONTRACT = """(SELECT max(a.last_date) FROM food_recall_links l JOIN usa_awards a ON a.recipient_name=l.name
                      WHERE l.firm_id=f.firm_id AND l.kind='fed' AND a.kind='contract')"""
NEWEST_LOBBYING = """(SELECT max(d.dt_posted)::date FROM food_recall_links l JOIN lda_filings d ON d.client_id=l.key::int
                      WHERE l.firm_id=f.firm_id AND l.kind='lobbying')"""

INSIGHTS = [
    {
        "slug": "food-recalled-and-fed-contractor",
        "theme": T,
        "hook": "{name} had a food recall in the past year and lists {fed_food_contracts_m} in federal food contracts",
        "title": "Recalled recently, paid by Washington for food",
        "why": "Firms with a food recall reported in the last 12 months that also appear as federal food contractors.",
        "source": RECALLS + "; USAspending.gov contract awards",
        "verb": "latest record dated",
        "fresh": _fresh("usaspending"),
        "sql": f"""SELECT f.firm_id, f.name, f.state, count(DISTINCT {EV}) AS recent, max(r.report_date) AS last_report,
                   f.fed_food_contracts, f.fed_contracts,
                   greatest(max(r.report_date), {NEWEST_CONTRACT}) AS filed,
                   (SELECT min(l.key) FROM food_recall_links l WHERE l.firm_id=f.firm_id AND l.kind='fed' AND length(l.key)=12) AS fed_key
                 FROM food_recalls r JOIN food_recall_firms f USING (firm_id)
                 WHERE r.report_date >= current_date - 365 AND f.fed_food_contracts > 500000
                   AND f.name !~* 'cardinal health'
                 GROUP BY f.firm_id, f.name, f.state, f.fed_food_contracts, f.fed_contracts
                 ORDER BY f.fed_food_contracts DESC LIMIT 25""",
        "cols": [("name", "Firm", "text", "/recalls/firm/{firm_id}"), ("state", "State", "text", None),
                 ("recent", "Recalls, last 12 months", "int", None), ("last_report", "Latest report", "date", None),
                 ("fed_food_contracts", "Federal food contracts", "money", "/federal-spending/recipient/{fed_key}")],
        "min_rows": 5,
    },
    {
        "slug": "food-recalled-and-lobbying",
        "theme": T,
        "hook": "{name} reports {lobby_spent_m} in lobbying and has recalled food in the past year",
        "title": "Lobbying money and food recalls, same companies",
        "why": "Companies with food recalls reported in the last 12 months that also appear as federal lobbying clients.",
        "source": RECALLS + "; Lobbying Disclosure Act filings (Senate)",
        "verb": "latest record dated",
        "fresh": _fresh("lobbying"),
        "sql": f"""SELECT f.firm_id, f.name, f.state, count(DISTINCT {EV}) AS recent, f.lobby_spent,
                   greatest(max(r.report_date), {NEWEST_LOBBYING}) AS filed,
                   (SELECT min(l.key) FROM food_recall_links l WHERE l.firm_id=f.firm_id AND l.kind='lobbying') AS lob_key
                 FROM food_recalls r JOIN food_recall_firms f USING (firm_id)
                 WHERE r.report_date >= current_date - 365 AND f.lobby_spent > 100000
                 GROUP BY f.firm_id, f.name, f.state, f.lobby_spent
                 ORDER BY f.lobby_spent DESC LIMIT 25""",
        "cols": [("name", "Firm", "text", "/recalls/firm/{firm_id}"), ("state", "State", "text", None),
                 ("recent", "Recalls, last 12 months", "int", None),
                 ("lobby_spent", "Lobbying reported", "money", "/lobbying/client/{lob_key}")],
        "min_rows": 5,
    },
    {
        "slug": "food-recalled-and-pac",
        "theme": T,
        "hook": "{name} runs a political committee and recalled food within the past year",
        "title": "Food recallers with their own political committee",
        "why": "Firms with a recall reported in the last 12 months that are linked to a federal PAC.",
        "source": RECALLS + "; FEC committee file",
        "verb": "reported",
        "fresh": _fresh("fec"),
        "sql": f"""SELECT f.firm_id, f.name, f.state, count(DISTINCT {EV}) AS recent, f.recalls AS total_rows, max(r.report_date) AS filed,
                   (SELECT min(l.key) FROM food_recall_links l WHERE l.firm_id=f.firm_id AND l.kind='pac') AS pac_key,
                   (SELECT min(l.name) FROM food_recall_links l WHERE l.firm_id=f.firm_id AND l.kind='pac') AS pac_name
                 FROM food_recalls r JOIN food_recall_firms f USING (firm_id)
                 WHERE r.report_date >= current_date - 365 AND f.has_pac
                 GROUP BY f.firm_id, f.name, f.state, f.recalls
                 ORDER BY recent DESC, f.recalls DESC LIMIT 25""",
        "cols": [("name", "Firm", "text", "/recalls/firm/{firm_id}"), ("state", "State", "text", None),
                 ("recent", "Recall events, last 12 months", "int", None),
                 ("total_rows", "Recalled products since 2012", "int", None),
                 ("pac_name", "Political committee", "text", "/politics/committee/{pac_key}")],
        "min_rows": 3,
    },
    {
        "slug": "food-class1-streak",
        "theme": T,
        "hook": "{name} had {c1} Class I recalls, the most serious kind, in the last 12 months",
        "title": "Most Class I food recalls this year",
        "why": "Class I means a reasonable chance of serious harm. These firms had the most distinct Class I recall events in 12 months.",
        "source": RECALLS,
        "verb": "reported",
        "fresh": _fresh(),
        "sql": f"""SELECT f.firm_id, f.name, f.state, count(DISTINCT {EV}) AS c1, count(*) AS products,
                   max(r.report_date) AS last_report, max(r.report_date) AS filed
                 FROM food_recalls r JOIN food_recall_firms f USING (firm_id)
                 WHERE r.report_date >= current_date - 365 AND r.classification = 'Class I'
                 GROUP BY f.firm_id, f.name, f.state
                 ORDER BY c1 DESC, products DESC LIMIT 25""",
        "cols": [("name", "Firm", "text", "/recalls/firm/{firm_id}"), ("state", "State", "text", None),
                 ("c1", "Class I events", "int", None), ("products", "Products", "int", None),
                 ("last_report", "Latest report", "date", None)],
        "min_rows": 5,
    },
    {
        "slug": "food-still-open",
        "theme": T,
        "hook": "{recalling_firm}'s {classification} food recall from {yr} is still listed as open",
        "title": "Food recalls that have never been closed",
        "why": "FDA recalls started years ago whose status is still Ongoing, with no termination date.",
        "source": FDA,
        "verb": "reported",
        "fresh": [("release", {"sources": ["fda_food"]})],
        "sql": """SELECT r.recall_number, r.firm_id, r.recalling_firm, r.state, r.classification,
                   extract(year FROM r.recall_initiation_date)::int AS yr, r.recall_initiation_date, r.report_date AS filed,
                   left(r.reason_for_recall, 110) AS reason, (current_date - r.recall_initiation_date) AS days_open
                 FROM food_recalls r
                 WHERE r.source='fda' AND r.status='Ongoing' AND r.termination_date IS NULL
                   AND r.classification IN ('Class I','Class II') AND r.recall_initiation_date >= '2012-01-01'
                   AND r.firm_id IS NOT NULL
                 ORDER BY r.recall_initiation_date, r.recall_number LIMIT 25""",
        "cols": [("recalling_firm", "Firm", "text", "/recalls/firm/{firm_id}"), ("state", "State", "text", None),
                 ("classification", "Class", "text", None), ("recall_initiation_date", "Started", "date", None),
                 ("days_open", "Days open", "int", None), ("reason", "Reason", "text", None)],
        "min_rows": 5,
    },
    {
        "slug": "food-slow-to-classify",
        "theme": T,
        "hook": "FDA took {days} days to classify {recalling_firm}'s recall, started {yr}",
        "title": "Recalls the FDA took longest to classify",
        "why": "Days between a firm starting a recall and the FDA assigning it a class, for recalls reported in the last year.",
        "source": FDA,
        "verb": "reported",
        "fresh": [("release", {"sources": ["fda_food"]})],
        "sql": """SELECT r.recall_number, r.firm_id, r.recalling_firm, r.state, r.classification,
                   extract(year FROM r.recall_initiation_date)::int AS yr,
                   r.recall_initiation_date, r.center_classification_date, r.report_date AS filed,
                   (r.center_classification_date - r.recall_initiation_date) AS days, left(r.reason_for_recall, 100) AS reason
                 FROM food_recalls r
                 WHERE r.source='fda' AND r.report_date >= current_date - 365 AND r.firm_id IS NOT NULL
                   AND r.center_classification_date > r.recall_initiation_date
                   AND r.recall_initiation_date >= '2015-01-01'
                 ORDER BY days DESC LIMIT 25""",
        "cols": [("recalling_firm", "Firm", "text", "/recalls/firm/{firm_id}"), ("classification", "Class", "text", None),
                 ("recall_initiation_date", "Started", "date", None),
                 ("center_classification_date", "Classified", "date", None), ("days", "Days", "int", None),
                 ("reason", "Reason", "text", None)],
        "min_rows": 5,
    },
    {
        "slug": "food-allergen-repeaters",
        "theme": T,
        "hook": "{name} has recalled food for undeclared allergens {n_ev} times in three years",
        "title": "Repeat undeclared-allergen recallers",
        "why": "Firms with the most distinct recall events citing an undeclared allergen in the last three years.",
        "source": RECALLS,
        "verb": "reported",
        "fresh": _fresh(),
        "sql": f"""SELECT f.firm_id, f.name, f.state, count(DISTINCT {EV}) AS n_ev, max(r.report_date) AS last_report, max(r.report_date) AS filed
                 FROM food_recalls r JOIN food_recall_firms f USING (firm_id)
                 WHERE r.report_date >= current_date - 1095
                   AND r.reason_for_recall ~* 'undeclared|unlabeled|not declared|allergen'
                 GROUP BY f.firm_id, f.name, f.state HAVING count(DISTINCT {EV}) >= 2
                 ORDER BY n_ev DESC, f.name LIMIT 25""",
        "cols": [("name", "Firm", "text", "/recalls/firm/{firm_id}"), ("state", "State", "text", None),
                 ("n_ev", "Allergen recall events", "int", None), ("last_report", "Latest report", "date", None)],
        "min_rows": 5,
    },
    {
        "slug": "food-pathogen-repeaters",
        "theme": T,
        "hook": "{name} has had {n_ev} Listeria or Salmonella recalls in the past two years",
        "title": "Listeria and Salmonella, again and again",
        "why": "Firms with multiple distinct recall events citing Listeria, Salmonella or E. coli in the last two years.",
        "source": RECALLS,
        "verb": "reported",
        "fresh": _fresh(),
        "sql": f"""SELECT f.firm_id, f.name, f.state, count(DISTINCT {EV}) AS n_ev, max(r.report_date) AS last_report, max(r.report_date) AS filed
                 FROM food_recalls r JOIN food_recall_firms f USING (firm_id)
                 WHERE r.report_date >= current_date - 730
                   AND r.reason_for_recall ~* 'listeria|salmonella|e\\. ?coli|botulin'
                 GROUP BY f.firm_id, f.name, f.state HAVING count(DISTINCT {EV}) >= 2
                 ORDER BY n_ev DESC, f.name LIMIT 25""",
        "cols": [("name", "Firm", "text", "/recalls/firm/{firm_id}"), ("state", "State", "text", None),
                 ("n_ev", "Pathogen recall events", "int", None), ("last_report", "Latest report", "date", None)],
        "min_rows": 5,
    },
    {
        "slug": "food-odd-reasons",
        "theme": T,
        "hook": "{recalling_firm} recalled food over {why_word}, reported {report_date}",
        "title": "Not your usual recall reason",
        "why": "Recent recalls citing lead, thallium, glass, metal, rodents or insects rather than the usual allergen label.",
        "source": RECALLS,
        "verb": "reported",
        "fresh": _fresh(),
        "sql": """SELECT * FROM (
                   SELECT DISTINCT ON (r.recalling_firm, r.reason_for_recall) r.recall_number, r.firm_id, r.recalling_firm, r.state, r.report_date, r.report_date AS filed,
                     substring(lower(r.reason_for_recall) from 'lead|thallium|glass|metal|rodent|insect|worm|wood|plastic|mercury|arsenic|cadmium|pesticide|stone|bone') AS why_word,
                     left(r.reason_for_recall, 120) AS reason, left(r.product_description, 90) AS product
                   FROM food_recalls r
                   WHERE r.report_date >= current_date - 120 AND r.firm_id IS NOT NULL
                     AND r.reason_for_recall ~* '(elevated levels of (lead|thallium|mercury|arsenic|cadmium)|glass|metal fragment|rodent|insect|worm|wood fragment|plastic|pieces of|pesticide)'
                   ORDER BY r.recalling_firm, r.reason_for_recall, r.report_date DESC) x
                 ORDER BY report_date DESC, recalling_firm LIMIT 25""",
        "cols": [("recalling_firm", "Firm", "text", "/recalls/firm/{firm_id}"), ("state", "State", "text", None),
                 ("report_date", "Reported", "date", None), ("reason", "Reason", "text", None),
                 ("product", "Product", "text", None)],
        "min_rows": 5,
    },
    {
        "slug": "food-state-hotspots",
        "theme": T,
        "hook": "{state} firms reported {n_ev} food recalls in 90 days; {top_firm} led",
        "title": "Which states are recalling the most food right now",
        "why": "Distinct recall events by the firm's home state in the last 90 days, with the firm behind the most of them.",
        "source": RECALLS,
        "verb": "reported",
        "fresh": _fresh(),
        "sql": f"""WITH x AS (
                   SELECT r.state, r.firm_id, r.recalling_firm, count(DISTINCT {EV}) n, max(r.report_date) AS d
                   FROM food_recalls r WHERE r.report_date >= current_date - 90 AND r.state ~ '^[A-Z]{{2}}$' AND r.firm_id IS NOT NULL
                   GROUP BY 1,2,3), s AS (
                   SELECT state, sum(n) AS n_ev, count(*) AS firms, max(d) AS filed FROM x GROUP BY 1)
                 SELECT * FROM (SELECT DISTINCT ON (s.state) s.state, s.n_ev::int AS n_ev, s.firms::int AS firms, x.firm_id, x.recalling_firm AS top_firm, s.filed
                 FROM s JOIN x USING (state) ORDER BY s.state, x.n DESC) y ORDER BY n_ev DESC, state LIMIT 25""",
        "cols": [("state", "State", "text", None), ("n_ev", "Recall events", "int", None),
                 ("firms", "Firms", "int", None), ("top_firm", "Busiest firm", "text", "/recalls/firm/{firm_id}")],
        "min_rows": 5,
    },
    {
        "slug": "food-meat-poultry-recent",
        "theme": T,
        "hook": "{recalling_firm} pulled {pounds} of meat or poultry, USDA reports",
        "title": "Meat and poultry pulled lately (USDA FSIS)",
        "why": "The biggest USDA FSIS meat and poultry recalls announced in the last 120 days, by pounds.",
        "source": FSIS,
        "verb": "reported",
        "fresh": [("release", {"sources": ["fsis"]})],
        "sql": """SELECT r.recall_number, r.firm_id, r.recalling_firm, r.state, r.report_date, r.report_date AS filed, r.classification,
                   r.product_quantity AS pounds, left(r.reason_for_recall, 100) AS reason,
                   (replace(substring(r.product_quantity from '^[0-9,]+'), ',', ''))::numeric AS lbs
                 FROM food_recalls r
                 WHERE r.source='fsis' AND r.report_date >= current_date - 120 AND r.product_quantity ~ '^[0-9,]+ pounds'
                   AND r.firm_id IS NOT NULL
                 ORDER BY lbs DESC LIMIT 25""",
        "cols": [("recalling_firm", "Firm", "text", "/recalls/firm/{firm_id}"), ("state", "State", "text", None),
                 ("report_date", "Reported", "date", None), ("pounds", "Quantity", "text", None),
                 ("reason", "Reason", "text", None)],
        "min_rows": 5,
    },
    {
        "slug": "food-mega-recall-events",
        "theme": T,
        "hook": "One recall by {recalling_firm} covered {products} products",
        "title": "The biggest single recall events, by product count",
        "why": "Single recall events since 2022 that swept in the most separate products.",
        "source": RECALLS,
        "verb": "reported",
        "fresh": _fresh(),
        "sql": f"""SELECT r.firm_id, max(r.recalling_firm) AS recalling_firm, max(r.state) AS state, {EV} AS ev,
                   count(*) AS products, min(r.recall_initiation_date) AS started, max(r.report_date) AS filed, max(r.classification) AS classification,
                   left(max(r.reason_for_recall), 110) AS reason
                 FROM food_recalls r
                 WHERE r.recall_initiation_date >= '2022-01-01' AND r.firm_id IS NOT NULL
                 GROUP BY r.firm_id, {EV} HAVING count(*) >= 30
                 ORDER BY products DESC LIMIT 25""",
        "cols": [("recalling_firm", "Firm", "text", "/recalls/firm/{firm_id}"), ("state", "State", "text", None),
                 ("products", "Products", "int", None), ("started", "Started", "date", None),
                 ("classification", "Class", "text", None), ("reason", "Reason", "text", None)],
        "min_rows": 5,
    },
    {
        "slug": "food-nonprofit-recallers",
        "theme": "Nonprofit oddities",
        "hook": "{org_name}, a nonprofit with {revenue_m} in revenue, appears in food recall records",
        "title": "Nonprofits that show up in food recalls",
        "why": "Food banks, milk banks, kitchens and charities whose names match a firm in FDA/USDA recall records, with their latest revenue.",
        "source": RECALLS + "; IRS Form 990",
        "verb": "latest record dated",
        "fresh": _fresh() + [("irs990", {"ein": "ein", "object_ids": "object_id"})],
        "sql": f"""SELECT * FROM (SELECT DISTINCT ON (o.ein) o.ein, o.name AS org_name, o.city, o.state, v.total_revenue AS revenue, v.object_id,
                   f.firm_id, f.name AS firm_name, f.events, f.last_recall,
                   greatest({NEWEST_REPORT}, v.filed_date) AS filed
                 FROM food_recall_links l JOIN food_recall_firms f USING (firm_id)
                 JOIN organizations o ON o.ein::text = l.key
                 JOIN LATERAL (SELECT g.object_id, g.total_revenue, g.filed_date FROM filings g WHERE g.ein = o.ein AND NOT g.superseded
                               ORDER BY g.tax_period_end DESC NULLS LAST, g.object_id DESC LIMIT 1) v ON true
                 WHERE l.kind='org' AND v.total_revenue > 100000 AND o.name ~* 'food bank|milk bank|food for|kitchen|harvest helpers'
                 ORDER BY o.ein, f.events DESC) z ORDER BY revenue DESC LIMIT 25""",
        "cols": [("org_name", "Nonprofit", "text", "/org/{ein}"), ("city", "City", "text", None),
                 ("state", "State", "text", None), ("revenue", "Latest revenue", "money", None),
                 ("events", "Recall events", "int", "/recalls/firm/{firm_id}"), ("last_recall", "Latest recall", "date", None)],
        "min_rows": 3,
    },
    {
        "slug": "food-public-company-class1",
        "theme": T,
        "hook": "{name} ({ticker}) is an SEC filer with {c1} Class I food recalls since 2022",
        "title": "Publicly traded companies with Class I food recalls",
        "why": "SEC-registered companies matched to recalling firms, with Class I events since 2022.",
        "source": RECALLS + "; SEC annual report",
        "verb": "latest record dated",
        "fresh": _fresh() + [("edgar", {"cik": "cik", "filed": "sec_filed", "accession": "sec_accession", "forms": ANNUAL})],
        "sql": f"""SELECT f.firm_id, f.name, m.ticker, m.cik, m.revenue, count(DISTINCT {EV}) AS c1, max(r.report_date) AS last_report,
                   a.adsh AS sec_accession, a.filed AS sec_filed, greatest(max(r.report_date), a.filed) AS filed
                 FROM food_recall_links l JOIN food_recall_firms f USING (firm_id) JOIN major_companies m ON m.cik::text = l.key
                 JOIN food_recalls r ON r.firm_id=f.firm_id
                 LEFT JOIN LATERAL (SELECT s.adsh, s.filed FROM sec_fin_subs s WHERE s.cik::text = m.cik::text
                                      AND s.form IN ('10-K','10-K/A','10-KT','10-KT/A','20-F','20-F/A','40-F','40-F/A')
                                    ORDER BY s.filed DESC, s.adsh DESC LIMIT 1) a ON true
                 WHERE l.kind='sec' AND r.classification='Class I' AND r.recall_initiation_date >= '2022-01-01'
                 GROUP BY f.firm_id, f.name, m.ticker, m.cik, m.revenue, a.adsh, a.filed
                 ORDER BY c1 DESC, m.revenue DESC NULLS LAST LIMIT 25""",
        "cols": [("name", "Firm", "text", "/recalls/firm/{firm_id}"), ("ticker", "Ticker", "text", "/corporate/company/{cik}"),
                 ("revenue", "Revenue", "money", None), ("c1", "Class I events", "int", None),
                 ("last_report", "Latest report", "date", None)],
        "min_rows": 5,
    },
    {
        "slug": "food-grocers-own-recalls",
        "theme": T,
        "hook": "{name} has had {n_ev} separate food recalls since 2023",
        "title": "Grocery and retail chains that recall their own food",
        "why": "Supermarket and big-box chains with the most recall events since 2023, next to their lobbying.",
        "source": RECALLS + "; Lobbying Disclosure Act filings (Senate)",
        "verb": "latest record dated",
        "fresh": _fresh("lobbying"),
        "sql": f"""SELECT f.firm_id, f.name, f.state, count(DISTINCT {EV}) AS n_ev, count(*) AS products, f.lobby_spent,
                   greatest(max(r.report_date), {NEWEST_LOBBYING}) AS filed
                 FROM food_recalls r JOIN food_recall_firms f USING (firm_id)
                 WHERE r.recall_initiation_date >= '2023-01-01'
                   AND f.name ~* '(markets?|grocer|kroger|target|costco|walmart|wal-mart|publix|albertson|safeway|meijer|aldi|lidl|wegman|giant|winco|whole foods|wfm|h-e-b|heb |sprouts|trader joe|stop & shop|hy-vee|food lion|ahold|supervalu|raley|save mart|fresh thyme|wawa|sheetz|7-eleven|walgreen|cvs)' AND f.name !~* 'marketing'
                 GROUP BY f.firm_id, f.name, f.state, f.lobby_spent
                 ORDER BY n_ev DESC, products DESC LIMIT 25""",
        "cols": [("name", "Chain", "text", "/recalls/firm/{firm_id}"), ("state", "HQ state", "text", None),
                 ("n_ev", "Recall events", "int", None), ("products", "Products", "int", None),
                 ("lobby_spent", "Lobbying reported", "money", None)],
        "min_rows": 5,
    },
    {
        "slug": "food-contractor-repeat-recall",
        "theme": T,
        "hook": "{name} holds {fed_food_contracts_m} in federal food contracts and has {recalls} recalled products",
        "title": "Big federal food suppliers with long recall histories",
        "why": "Firms with the largest federal food contract totals and at least five recalled products on record.",
        "source": RECALLS + "; USAspending.gov contract awards",
        "verb": "latest record dated",
        "fresh": _fresh("usaspending"),
        "sql": f"""SELECT f.firm_id, f.name, f.state, f.recalls, f.class1, f.last_recall, f.fed_food_contracts,
                   greatest({NEWEST_REPORT}, {NEWEST_CONTRACT}) AS filed,
                   (SELECT min(l.key) FROM food_recall_links l WHERE l.firm_id=f.firm_id AND l.kind='fed' AND length(l.key)=12) AS fed_key
                 FROM food_recall_firms f
                 WHERE f.fed_food_contracts > 5000000 AND f.recalls >= 5 AND f.firm_id <> 'fsis-pha'
                   AND f.name !~* 'cardinal health'
                 ORDER BY f.fed_food_contracts DESC LIMIT 25""",
        "cols": [("name", "Firm", "text", "/recalls/firm/{firm_id}"), ("state", "State", "text", None),
                 ("recalls", "Recalled products", "int", None), ("class1", "Class I", "int", None),
                 ("last_recall", "Latest recall", "date", None),
                 ("fed_food_contracts", "Federal food contracts", "money", "/federal-spending/recipient/{fed_key}")],
        "min_rows": 5,
    },
    {
        "slug": "food-dairy-ice-cream",
        "theme": T,
        "hook": "{name} of {state} has {recalls} dairy or ice cream products on the recall list",
        "title": "Dairy and ice cream recall leaders",
        "why": "Firms whose recalled products are mostly milk, cheese, ice cream or yogurt.",
        "source": RECALLS,
        "verb": "reported",
        "fresh": _fresh(),
        "sql": """SELECT f.firm_id, f.name, f.state, count(*) AS recalls, count(*) FILTER (WHERE r.classification='Class I') AS c1,
                   max(r.report_date) AS last_report, max(r.report_date) AS filed
                 FROM food_recalls r JOIN food_recall_firms f USING (firm_id)
                 WHERE r.report_date >= current_date - 1095
                   AND r.product_description ~* 'ice cream|cheese|yogurt|milk|butter|gelato|frozen dessert'
                 GROUP BY f.firm_id, f.name, f.state HAVING count(*) >= 5
                 ORDER BY recalls DESC LIMIT 25""",
        "cols": [("name", "Firm", "text", "/recalls/firm/{firm_id}"), ("state", "State", "text", None),
                 ("recalls", "Dairy products, 3 years", "int", None), ("c1", "Class I", "int", None),
                 ("last_report", "Latest report", "date", None)],
        "min_rows": 5,
    },
    {
        "slug": "food-nationwide-class1-now",
        "theme": T,
        "hook": "{recalling_firm} ({state}) issued a nationwide Class I food recall on {report_date}",
        "title": "Nationwide Class I recalls, newest first",
        "why": "FDA Class I recalls reported in the last 60 days whose distribution is described as nationwide.",
        "source": FDA,
        "verb": "reported",
        "fresh": [("release", {"sources": ["fda_food"]})],
        "sql": """SELECT r.recall_number, r.firm_id, r.recalling_firm, r.state, r.report_date, r.report_date AS filed, left(r.reason_for_recall, 90) AS reason,
                   left(r.product_description, 90) AS product, r.product_quantity
                 FROM food_recalls r
                 WHERE r.source='fda' AND r.classification='Class I' AND r.report_date >= current_date - 60
                   AND r.distribution_pattern ~* 'nationwide|nation wide|all 50|throughout the (u|U)' AND r.firm_id IS NOT NULL
                 ORDER BY r.report_date DESC, r.recalling_firm LIMIT 25""",
        "cols": [("recalling_firm", "Firm", "text", "/recalls/firm/{firm_id}"), ("state", "State", "text", None),
                 ("report_date", "Reported", "date", None), ("reason", "Reason", "text", None),
                 ("product", "Product", "text", None), ("product_quantity", "Quantity", "text", None)],
        "min_rows": 5,
    },
]
