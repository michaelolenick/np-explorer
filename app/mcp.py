"""FURP's one remote MCP server, https://mcp.furp.org/mcp (owner, 2026-10-27): Claude, ChatGPT and other assistants query FURP directly.

Streamable HTTP transport (MCP spec 2025-06-18, also answering 2025-03-26 and 2024-11-05 clients), stateless and
read-only: each POST carries one JSON-RPC message (or a batch) and gets a JSON reply; notifications get 202. There
is no session and no server-to-client stream (GET is 405, as the spec allows). The tools call the same functions as
the JSON API (app/public_api.py), so they share its caching, its limits on database load and its canonical furp.org URLs.

Since 2026-12-23 (owner): served at https://mcp.furp.org/mcp, and every request needs a free FURP account (OAuth,
app/mcp_oauth.py). The old furp.org/mcp redirects there. Calls are limited and logged per account (app/mcp_store.py).
Figures go out each with their source and filing date (app/mcp_figures.py).
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import time

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from app import db, mcp_cache, mcp_figures as figures, mcp_oauth as oauth, mcp_store as store, public_api as api
from app.config import SITE_URL

log = logging.getLogger("np.mcp")
router = APIRouter()

VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")       # newest first
SERVER = {"name": "furp", "title": "FURP public records (free account required)", "version": "2.0.0",
          "websiteUrl": api.SITE_URL}
CORS = {"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Methods": "POST, GET, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type, Accept, Authorization, Mcp-Session-Id, Mcp-Protocol-Version",
        "Access-Control-Expose-Headers": "Mcp-Session-Id"}
INSTRUCTIONS = (oauth.NOTICE + "\n\n" + api.ABOUT + "\n\n" + api.FOR_AI + "\n\n"
                "WHICH TOOL. Finding funders, donors, grants or foundations for a cause or a nonprofit (\"find donors for a "
                "nonprofit for new mothers\", \"who funds groups like ours\"): call `find_funders` first. It finds the "
                "nonprofits doing the same work and ranks everyone who funds them; don't try to do that with `search`, which "
                "matches names only. Then `follow_the_money` on a funder's EIN for its individual grants. "
                "Looking up a named person or organization: `search`, then `get_entity` for the record and everything "
                "cross-linked to it. A named record in one dataset (lobbying, Form D, patents...): `search_dataset`. "
                "Rankings: `list_leaderboards`. Other plain-English questions: `ask`. Research over the whole database that no "
                "other tool answers: `deep_query_estimate` then `deep_query_run`, for accounts that have Deep queries. HOW TO CITE: every figure is in `figures`, with `source` "
                "(the filing and its date), `furp_url` and `original_url`. Quote a figure only together with its source "
                "and date, link both URLs, and credit \"Data: furp.org\". Numbers "
                "are left out of other results on purpose. Two people with the same name may be different people.")

_RO = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}
_DATASET_IDS = [d["id"] for d in api.DATASETS if d["search"]]
TOOLS = [
    {"name": "search", "title": "Search people and organizations",
     "description": "Look up a person or organization BY NAME (or EIN). Not for topics or causes: to find funders, donors or "
                    "foundations for a cause use find_funders. Covers people on "
                    "nonprofit tax returns (officers, directors, key employees), nonprofits (by name or EIN), "
                    "nonprofit contractors, colleges, and SEC "
                    "filers: companies by name, former name or ticker with their insiders and filings, and insiders and selling "
                    "stockholders by name (type sec). Returns each match's furp.org URL and its id for get_person "
                    "or get_organization, and `areas`: the counties and cities most of the matches are in, each with "
                    "census measures that fit the query (population, median household income, poverty rate, education, "
                    "housing, race, age, foreign-born share; IPUMS NHGIS) and ready comparisons, so an answer can say "
                    "what the places behind the records are like. Each area's url keeps the query as context (?q=, ?topic=), "
                    "so that area's page lists the records for the subject first; area_url is the plain page.",
     "inputSchema": {"type": "object", "properties": {
         "query": {"type": "string", "description": "A person's, organization's or company's name, an EIN, or a stock ticker."},
         "type": {"type": "string", "enum": ["all", "people", "organizations", "contractors", "schools", "sec"],
                  "description": "Limit to one kind of result (default all)."},
         "limit": {"type": "integer", "minimum": 1, "maximum": 25, "description": "Results per kind (default 10)."}},
         "required": ["query"], "additionalProperties": False}},
    {"name": "get_person", "title": "Get a person's profile",
     "description": "One person's profile: every nonprofit role with titles, years and reported pay, pay by year, how "
                    "the records were matched, people who appear alongside them, and cross-referenced records "
                    "(campaign contributions, SEC insider filings, lobbying, public payroll, federal-award officer pay, "
                    "state business registry roles).",
     "inputSchema": {"type": "object", "properties": {
         "person": {"type": "string", "description": "The person id from search, the URL slug "
                                                     "(e.g. jane-q-smith-48213) or the furp.org/person/... URL."}},
         "required": ["person"], "additionalProperties": False}},
    {"name": "get_organization", "title": "Get an organization's profile",
     "description": "One nonprofit's profile by EIN: address, mission, finances for every filing year, the people on "
                    "its latest return with their pay, top contractors, grants received, and cross-referenced records "
                    "(federal awards, lobbying, political committees, Form D offerings, linked colleges).",
     "inputSchema": {"type": "object", "properties": {
         "organization": {"type": "string", "description": "The EIN (53-0196605 or 530196605), the URL slug or the "
                                                           "furp.org/org/... URL."}},
         "required": ["organization"], "additionalProperties": False}},
    {"name": "list_datasets", "title": "List datasets",
     "description": "Every dataset FURP covers, with its source, what it holds, its page URL patterns, and whether "
                    "search_dataset can search it by name.",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "search_dataset", "title": "Search one dataset",
     "description": "Records in one dataset whose names match the query, each with its furp.org URL: lobbying "
                    "clients, campaign committees and donors, Form D offerings, patents, trademarks, state business "
                    "registries, food recalls, student loan trusts, broker and adviser registrations, leaderboard "
                    "entries and more.",
     "inputSchema": {"type": "object", "properties": {
         "dataset": {"type": "string", "enum": _DATASET_IDS, "description": "Dataset id (see list_datasets)."},
         "query": {"type": "string", "description": "A name to look for."},
         "limit": {"type": "integer", "minimum": 1, "maximum": 25, "description": "Results (default 10)."}},
         "required": ["dataset", "query"], "additionalProperties": False}},
    {"name": "list_leaderboards", "title": "List leaderboards",
     "description": "FURP's leaderboards: ranked lists computed across the whole database (top-paid nonprofit "
                    "executives, biggest grants, lobbying spenders, insider sales and more).",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "get_leaderboard", "title": "Get a leaderboard",
     "description": "One leaderboard's ranked rows (a page at a time), with its definition and each row's furp.org "
                    "URL.",
     "inputSchema": {"type": "object", "properties": {
         "slug": {"type": "string", "description": "The leaderboard's slug from list_leaderboards."},
         "page": {"type": "integer", "minimum": 1, "description": "Page number (default 1)."}},
         "required": ["slug"], "additionalProperties": False}},
    {"name": "get_links", "title": "Get every record cross-referenced to one record",
     "description": "Every record on the site linked to one record, in any dataset, each with the rule that made the "
                    "link (an identifier such as an EIN or CIK: EXACT; the same name and state or city, the same street "
                    "address, a full name to a person page: FUZZY) and its furp.org URL, plus the record's interests "
                    "(NTEE code, topics, lobbying issues, industries) so records with the same interests can be found. "
                    "Kinds: org (EIN), person (id), contractor, fed (UEI), lda_client, lda_registrant, lda_lobbyist, "
                    "fec_committee, fec_donor, sec (CIK), sec_insider (CIK), formd (CIK), formd_party, adv (CRD), "
                    "adv_person, f5500_sponsor (EIN), op_payer, op_recipient, fara_registrant, biz (state:entity_id), "
                    "recallfirm, pat_assignee, pat_inventor, tm_owner, college (IPEDS unit id), ipo_company (CIK), "
                    "ipo_underwriter, sl_issuer, wikipedia (Wikidata QID). For person, org, college, sec and sec_insider records the answer also "
                    "carries a `wikipedia` field: the short bio (short description and lead sentence, from Wikipedia, CC BY-SA 4.0, credit "
                    "Wikipedia and link the article) when the page is matched to a Wikipedia article. "
                    "A shared name is not proof of the same person or organization.",
     "inputSchema": {"type": "object", "properties": {
         "kind": {"type": "string", "description": "The record kind (see the description)."},
         "key": {"type": "string", "description": "The record's id as its furp.org URL carries it."}},
         "required": ["kind", "key"], "additionalProperties": False}},
    {"name": "get_area", "title": "Get a place's census facts, current economy and FURP records",
     "description": "The `economy` field is the place's current economy from FRED (Federal Reserve Bank of St. Louis): "
                    "the latest monthly unemployment rate, per capita personal income, population, house price index and "
                    "GDP of its county or state, each with its period, one-, five- and ten-year changes and FRED series link. "
                    "A census area (state, county, city or census tract) by ZIP code, city and state, a county or place "
                    "name, or an NHGIS GISJOIN: population, median household income, poverty rate, median age, education, "
                    "housing and race (ACS 2020-2024 and the 2020 census via IPUMS NHGIS; each figure names its census "
                    "table), with the FURP records in the area: nonprofits and their revenue, the highest-paid people and "
                    "their pay as a multiple of the local median income, contractors, schools, lobbying clients, federal "
                    "recipients and more, each with its furp.org URL. Credit \"Data: IPUMS NHGIS\" with the citation.",
     "inputSchema": {"type": "object", "properties": {
         "zip": {"type": "string", "description": "A five-digit ZIP code (gives its county)."},
         "city": {"type": "string", "description": "A city or town name; pass state too."},
         "state": {"type": "string", "description": "Two-letter state code (or name)."},
         "query": {"type": "string", "description": "A place or county name (\"Cook County, Illinois\", \"Austin, TX\", \"Ohio\")."},
         "gisjoin": {"type": "string", "description": "An NHGIS GISJOIN from an earlier result (e.g. G4804530)."}},
         "additionalProperties": False}},
]
_STR = {"type": "string"}
TOOLS += [
    {"name": "get_entity", "title": "Get one record with all its cross-links",
     "description": "A person, nonprofit, company, fund or other record: who or what it is, its figures (each with source, "
                    "filing date and links) and every record cross-referenced to it. kind: org (key: EIN), person (key: id "
                    "from search), company (a company in FURP's tariff data; key from search_dataset), formd (CIK), sec "
                    "(CIK: the company, its insiders and filings), sec_insider (CIK), fec_donor (every contribution; key from "
                    "search_dataset politics, like 78749:jane q smith, or the donor's full name; a ZIP code alone is not a key), contractor, fec_committee, lda_client and the other kinds listed under get_links.",
     "inputSchema": {"type": "object", "properties": {"kind": _STR, "key": _STR}, "required": ["kind", "key"],
                     "additionalProperties": False}},
    {"name": "find_funders", "title": "Find funders for a cause, or funders of organizations like X",
     "description": "Find funders, donors, grants or foundations for a cause or a nonprofit: \"find donors for a "
                    "nonprofit for new mothers\", \"who funds food banks in Ohio\", \"funders of organizations like X\". It "
                    "finds the nonprofits doing the same work, traces everyone who gave them grants, and ranks those funders by "
                    "total given, how recent, and how many grants. Give `cause` (plain words), or `organization` (an EIN or name) "
                    "for funders of organizations like it, or both. Add `keywords`: 5 to 20 synonyms and phrases such "
                    "nonprofits use in their name or mission (for new mothers: maternal, postpartum, doula, lactation, newborn...), "
                    "because a nonprofit is found only by its own words; avoid words so broad they fit any charity (health, "
                    "children, community). Each funder comes with its EIN, the similar nonprofits it funds, and figures with source "
                    "and filing date. Up to 100 a page; pass next_offset as offset for more. Community foundations and "
                    "donor-advised fund sponsors are a separate list: funder_type donor_advised. Next: follow_the_money on a "
                    "funder's EIN for its individual grants.",
     "inputSchema": {"type": "object", "properties": {
         "cause": {"type": "string", "maxLength": 300, "description": "What the nonprofit does and for whom, in plain words."},
         "organization": {"type": "string", "maxLength": 200, "description": "An EIN, furp.org/org URL or name: funders of nonprofits like it."},
         "keywords": {"type": "array", "items": {"type": "string", "maxLength": 60}, "maxItems": 40,
                      "description": "Synonyms and phrases; an organization using any one of them counts as similar."},
         "ntee_codes": {"type": "array", "items": {"type": "string", "pattern": "^[A-Za-z][0-9]{2}$"}, "maxItems": 20,
                        "description": "NTEE codes whose organizations all count as similar (e.g. K31 food banks). Optional."},
         "state": {"type": "string", "description": "Two-letter code: only funders of similar nonprofits in this state."},
         "funder_type": {"type": "string", "enum": ["foundations", "donor_advised", "all"],
                         "description": "foundations (default): private foundations and grantmaking charities."},
         "limit": {"type": "integer", "minimum": 1, "maximum": 100, "description": "Funders per page (default 25)."},
         "offset": {"type": "integer", "minimum": 0, "description": "next_offset from the page before."}},
         "additionalProperties": False}},
    {"name": "follow_the_money", "title": "Follow the money",
     "description": "Money ties for ONE nonprofit, foundation or person you already have the id of. Use it on a funder from "
                    "find_funders to see its individual grants (who, how much, what for). Organization (kind org, key EIN): "
                    "grants received, grants made and Form D fund filings, newest first, a page at a time (limit, offset). Person (kind person, key id): reported nonprofit pay and campaign "
                    "contributions. Each figure carries its source and filing date.",
     "inputSchema": {"type": "object", "properties": {"kind": {"type": "string", "enum": ["org", "person"]}, "key": _STR,
         "limit": {"type": "integer", "minimum": 1, "maximum": 100, "description": "Grants per side (default 25)."},
         "offset": {"type": "integer", "minimum": 0, "description": "next_offset from the page before."}},
                     "required": ["kind", "key"], "additionalProperties": False}},
    {"name": "ask", "title": "Ask a plain-English question",
     "description": "FURP reads the question, runs the matching search and returns the matching records with their furp.org "
                    "links. For structured questions about FURP's records that no other tool fits; for funders of a cause use "
                    "find_funders, which takes synonyms, pages and gives figures. Call get_entity on a result for its "
                    "figures. Counts against a daily limit.",
     "inputSchema": {"type": "object", "properties": {"question": {"type": "string", "maxLength": 300}},
                     "required": ["question"], "additionalProperties": False}},
    {"name": "deep_query_estimate", "title": "Plan a deep query (nothing runs yet)",
     "description": "For research questions over the whole database that the other tools can't answer (plain English in, "
                    "fixed query recipes out). Not needed to find funders: use find_funders. Only for "
                    "accounts that have Deep queries on furp.org, under the same rules: this returns the plan and its "
                    "estimated cost and time; run it with deep_query_run only after the person agrees.",
     "inputSchema": {"type": "object", "properties": {"question": {"type": "string", "maxLength": 1000}},
                     "required": ["question"], "additionalProperties": False}},
    {"name": "deep_query_run", "title": "Run a planned deep query",
     "description": "Start a query planned by deep_query_estimate, after the person has agreed to its cost.",
     "inputSchema": {"type": "object", "properties": {"query_id": {"type": "integer"}}, "required": ["query_id"],
                     "additionalProperties": False}},
    {"name": "deep_query_result", "title": "Get a deep query's result",
     "description": "The state of a deep query and, once done, its tables.",
     "inputSchema": {"type": "object", "properties": {"query_id": {"type": "integer"}}, "required": ["query_id"],
                     "additionalProperties": False}},
]
for _t in TOOLS:
    _t["annotations"] = {"title": _t["title"], **_RO}
    if _t["name"] in ("deep_query_estimate", "deep_query_run"):     # they save a plan and start a job: not read-only
        _t["annotations"] |= {"readOnlyHint": False, "idempotentHint": False}


class Refused(Exception):
    """A tool error the model should read."""


def _org(a) -> dict:
    ein = api.entity_key("org", str(a["organization"]))
    data = figures.scrub(api.organization(str(a["organization"])))
    return data | figures.org_figures(ein)


def _person(a) -> dict:
    data = figures.scrub(api.person(str(a["person"])))
    return data | figures.person_pay(data["id"])


def _entity(a) -> dict:
    kind, key = str(a["kind"]), str(a["key"])
    if kind == "org":
        return _org({"organization": key}) | {"cross_links": figures.scrub(api.xlinks_view("org", key))}
    if kind == "person":
        return _person({"person": key}) | {"cross_links": figures.scrub(api.xlinks_view("person", key))}
    if kind == "company":
        with db.conn() as conn:
            c = conn.execute("SELECT key, name, first, last FROM tariff.companies WHERE key = %s", (key.lower(),)).fetchone()
            if not c:
                raise Refused("no such company; search_dataset (tariffs) gives the key")
            links = conn.execute("SELECT dst_kind, dst_key, dst_name, how FROM tariff.company_links WHERE key = %s LIMIT 100",
                                 (c["key"],)).fetchall()
        from urllib.parse import quote
        return api.plain({"name": c["name"], "key": c["key"], "url": api.url("/tariffs/company/" + quote(c["key"])),
                          "first_filing": c["first"], "last_filing": c["last"], "cross_links": [dict(x) for x in links],
                          "figures_note": "Tariff filings and donation totals are on the page, each with its source."})
    if kind in ("sec", "sec_insider"):
        from app import sec_search
        found = sec_search.entity(kind, key)
        if found:
            return found | {"cross_links": figures.scrub(api.xlinks_view(kind, found["key"]))}
    if kind == "fec_donor":
        from app import sec_search
        got = sec_search.donors(key)
        if not got:
            raise Refused("no such donor; the key is ZIP:name as search_dataset (politics) gives it, like 78749:jane q smith, or "
                          "the donor's full name. A ZIP code alone is not a donor.")
        out = [sec_search.donor_entity(d) for d in got]
        out[0]["cross_links"] = figures.scrub(api.xlinks_view(kind, out[0]["key"]))
        return out[0] | ({"same_name_at_other_zips": out[1:]} if len(out) > 1 else {})
    return figures.scrub(api.xlinks_view(kind, key))


def _money_trail(a) -> dict:
    kind, key = a["kind"], str(a["key"])
    if kind == "org":
        ein = api.entity_key("org", key)
        if not ein:
            raise Refused("no such organization; pass an EIN from search")
        limit, offset = max(1, min(int(a.get("limit") or 25), 100)), max(0, int(a.get("offset") or 0))
        return {"ein": ein, "url": api.url("/org/" + ein), **figures.org_grants(ein, limit, offset), "fund_filings": figures.org_formd(ein)}
    cid = api.entity_key("person", key)
    if not cid:
        raise Refused("no such person; pass an id from search")
    base = figures.scrub(api.person(key))
    return {"name": base["name"], "url": base["url"], **figures.person_pay(base["id"]),
            "campaign_contributions": figures.person_donations(base["id"]),
            "matching_note": "Contributions are matched to people by name and place; a shared name is not proof."}


def _find_funders(a) -> dict:
    """Funders of a cause, or of organizations like one (app/find_funders.py); figures through the gate."""
    from app import find_funders as ff, funders, slugs
    cause = " ".join(str(a.get("cause") or "").split())[:300]
    keywords = [a["keywords"]] if isinstance(a.get("keywords"), str) else a.get("keywords")
    codes = tuple(sorted({str(c).strip().upper()[:3] for c in a.get("ntee_codes") or ()}))
    state = (str(a.get("state") or "").strip().upper()[:2]) or None
    kind = a.get("funder_type") or "foundations"
    if kind not in ff.KINDS:
        raise Refused("funder_type: foundations, donor_advised or all")
    limit, offset = max(1, min(int(a.get("limit") or 25), 100)), max(0, int(a.get("offset") or 0))
    ein, like = None, None
    if a.get("organization"):
        ein = api.entity_key("org", str(a["organization"]))
        with db.conn() as conn:
            like = conn.execute("SELECT ein, name FROM org_profile WHERE ein = %s", (ein,)).fetchone() if ein else None
        if not like:
            like, several = funders.resolve_org(str(a["organization"]), state)
            if several:
                return {"which_organization": [{"ein": c["ein"], "name": c["name"], "state": c.get("state")} for c in several],
                        "next": "Several organizations have that name: call again with the EIN."}
        if not like and not (cause or keywords or codes):
            raise Refused("No such organization on file. Describe what it does in `cause`, with synonyms in `keywords`.")
        ein = like["ein"] if like else None
    if not (cause or ein or ff._clean(keywords) or codes):
        raise Refused("Give a cause, an organization or keywords.")
    group = ff.cohort(cause, ff._clean(keywords), codes, state, ein)
    if not group["eins"]:
        raise Refused("No nonprofits matched. Add more synonyms in `keywords` (words such nonprofits use in their name or mission).")
    got = ff.ranked(tuple(group["eins"]), kind)
    page = got["rows"][offset:offset + limit]
    grantors = [r["grantor_ein"] for r in page]
    figs = figures.funder_rows(page, ff.returns(grantors, got["since"]), got["since"]) if page else {}
    funded = ff.examples(grantors, group["eins"], got["since"]) if page else {}
    already = set()
    if ein:
        with db.conn() as conn:
            already = {r["grantor_ein"] for r in conn.execute("SELECT grantor_ein FROM org_funders WHERE recipient_ein = %s",
                                                              (ein,)).fetchall()}
    rows = [{"rank": offset + i, "name": r["name"], "ein": r["grantor_ein"], "type": ff.LABEL[r["kind"]],
             "url": api.url(slugs.canonical("org", r["grantor_ein"], r["name"])), "last_grant_tax_year": r["last_year"],
             "funds_similar": [{"name": x["name"], "ein": x["recipient_ein"]} for x in funded.get(r["grantor_ein"], [])],
             **({"already_funds": like["name"]} if r["grantor_ein"] in already else {}),
             "figures": figs.get(r["grantor_ein"])} for i, r in enumerate(page, 1)]
    more = offset + limit < len(got["rows"])
    return {"cause": cause or None, **({"organizations_like": like["name"]} if like else {}),
            "similar_nonprofits_found": len(group["eins"]), "matched_on": group["matched_on"],
            "funders_found": got["found"], "funders_ranked": len(got["rows"]), "funders": rows,
            **({"next_offset": offset + limit} if more else {}),
            "ranking": f"Grants to the similar nonprofits since tax year {got['since']}: half total cash given, a quarter how "
                       "recent the last grant is, a quarter number of grants (one per nonprofit per year, so matched employee gifts "
                       "don't count hundreds of times; dollars and counts on a log scale). Goods given in "
                       "kind are shown, not ranked on.",
            "note": ("Counts are FURP's, from IRS Form 990 filings. Similar nonprofits are matched by the words in their name and "
                     "mission; check a funder's grants with follow_the_money before recommending it. "
                     + (f"{got['donor_advised']} community foundations and donor-advised fund sponsors also gave: "
                        "funder_type donor_advised." if kind == "foundations" else ""))}


def _leaderboard(a) -> dict:
    """Boards stay live with their notice and data date, as on the site (owner, 2026-12-22)."""
    from app.freshness import boards as fresh_boards
    data = api.leaderboard(a["slug"], a.get("page") or 1)
    with db.conn() as conn:
        row = conn.execute("SELECT label FROM board_as_of WHERE board = %s", (data["slug"],)).fetchone()
    return data | {"source": f"FURP leaderboard, computed from {data.get('coverage_window') or 'public filings'}",
                   "data_as_of": row["label"] if row else "data date not recorded", "freshness_notice": fresh_boards.NOTICE,
                   "original_filings": "Each row links to its furp.org page, which links the filing."}


def _area(a) -> dict:
    from app import census
    data = census.api_area(a.get("query"), a.get("zip"), a.get("city"), a.get("state"), a.get("gisjoin"))
    return api.plain(data) | {"source": "US Census Bureau ACS 2020-2024 five-year estimates (IPUMS NHGIS); FRED series, "
                                        "each with its period."}


def _plain_question(a, user) -> dict:
    from app import ask
    question = " ".join(str(a["question"]).split())[:ask.MAX_QUESTION]
    if store.over(f"ask{user['id']}", 86400, store.limit("ask_per_user_day")):
        raise Refused(f"Daily limit reached: {store.limit('ask_per_user_day')} questions a day.")
    intent = ask.parse(question, f"mcp-{user['id']}")
    link = api.url("/search?q=" + __import__("urllib.parse").parse.quote(question))
    if intent.get("intent") == "unknown" and intent.get("how") == "fallback":
        from app import plain_words
        name = plain_words.subject(question)          # no AI answer: plain search results, not an error (owner, 2026-12-24)
        return figures.scrub(api.search(name)) | {"reading": f"FURP's question reader is unavailable right now; plain search for: {name}",
                                                  "url": link, "leaderboards": plain_words.leaderboards(question),
                                                  "try": "find_funders, search or search_dataset"}
    if intent.get("intent") in ("unknown", "documents"):
        return {"reading": "not understood as a structured question", "url": link, "try": "search or search_dataset"}
    if intent.get("intent") == "plain":
        return figures.scrub(api.search(question)) | {"url": link}
    if intent.get("intent") == "funders_of_similar" and not intent.get("describe"):
        asked = {"organization": intent["org"]} if intent.get("org") else {"cause": question}
        return {"reading": ask.describe(intent)} | _find_funders({**asked, "state": intent.get("state")}) | {
            "url": link, "next": "Call find_funders for more pages, synonyms or figures."}
    res = ask.run_page(intent)
    if res.get("kind") == "sec_insiders":
        return {"reading": ask.describe(intent), "kind": "sec_insiders", "company": res["company"], "rows": res["rows"], "others": res["others"],
                "source": "SEC Forms 3, 4 and 5", "url": link}
    return figures.scrub(api.link(api.plain({"reading": ask.describe(intent), "rows": res.get("rows") or [],
                                             "kind": res.get("kind")}))) | {"url": link}


def _deep_user(user) -> None:
    from app import deep                    # on for the connector while the site's AI pause lasts (owner, 2026-12-23);
                                            # deep_dollars_day and deep_per_user_day cap the spend
    if not deep.deep_allowed(user):
        raise Refused("Deep queries are for accounts that have them on furp.org (the same rule as the site). "
                      "Email info@furp.org to ask. `ask` and `search` are open to every account.")


def _deep_estimate(a, user) -> dict:
    from app import deep
    _deep_user(user)
    question = " ".join(str(a["question"]).split())[:deep.QUESTION_MAX]
    if len(question) < 8:
        raise Refused("Ask a fuller question.")
    if store.over(f"deepplan{user['id']}", 86400, store.limit("deep_per_user_day") * 3):
        raise Refused("Daily limit for planning deep queries reached.")
    p, tin, tout = deep.plan(question)
    e = deep.estimate(p, tin, tout) if not p["unsupported"] else {"ok": False, "why": p["unsupported"]}
    with db.conn() as conn:
        qid = conn.execute("""INSERT INTO deep_queries (user_id, question, plan, estimate, status, input_tokens,
                                  output_tokens, cost_usd) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                           (user["id"], question, json.dumps(p), json.dumps(e, default=str),
                            "estimated" if e.get("ok") else "not_run", tin, tout,
                            round(deep.cost(deep.PLAN_MODEL, tin, tout), 6))).fetchone()["id"]
    if not e.get("ok"):
        return {"query_id": qid, "can_run": False, "why": e.get("why")}
    return {"query_id": qid, "can_run": True, "plan": deep.plain(e), "url": api.url(f"/deep/q/{qid}"),
            "next": "Show the person this plan and its cost. Run deep_query_run only if they agree."}


def _own_query(qid, user) -> dict:
    with db.conn() as conn:
        row = conn.execute("SELECT * FROM deep_queries WHERE id = %s AND user_id = %s", (int(qid), user["id"])).fetchone()
    if not row:
        raise Refused("no such query of yours")
    return row


def _deep_run(a, user) -> dict:
    from app import deep
    _deep_user(user)
    row = _own_query(a["query_id"], user)
    if row["status"] != "estimated":
        return {"query_id": row["id"], "status": row["status"]}
    if store.over(f"deep{user['id']}", 86400, store.limit("deep_per_user_day")):
        raise Refused(f"Daily limit reached: {store.limit('deep_per_user_day')} deep queries a day.")
    with db.conn() as conn:
        spent = conn.execute("""SELECT coalesce(sum(cost_usd), 0) AS d FROM deep_queries
                                WHERE confirmed_at >= date_trunc('day', now())""").fetchone()["d"]
        if float(spent) >= store.limit("deep_dollars_day"):
            raise Refused("Today's budget for deep queries is used up. Try tomorrow.")
        started = conn.execute("""UPDATE deep_queries SET status = 'running', confirmed_at = now()
                                  WHERE id = %s AND status = 'estimated' RETURNING id""", (row["id"],)).fetchone()
    if started:
        deep._pool.submit(deep.run, row["id"])
    return {"query_id": row["id"], "status": "running", "next": "Call deep_query_result in a little while."}


def _deep_result(a, user) -> dict:
    from app import freshness
    row = _own_query(a["query_id"], user)
    out = {"query_id": row["id"], "status": row["status"], "question": row["question"], "url": api.url(f"/deep/q/{row['id']}")}
    if row["status"] != "done":
        return out
    tables = []
    for t in (row["result"] or {}).get("tables") or []:
        rows = t.get("rows") or []
        entry = {"title": t.get("title"), "rows": figures.scrub(rows[:25])}
        with_ein = [r for r in rows[:25] if r.get("ein")]
        if with_ein:                        # each organization's numbers, with its return's date
            entry["figures"] = [{"ein": r["ein"], "furp_url": api.url(f"/org/{r['ein']}"),
                                 "values": api.plain(r), "source": freshness.cite("IRS Form 990", filed) if filed else "IRS Form 990"}
                                for r in with_ein for filed in [r.get("filed") or r.get("filed_date")]]
        else:
            entry["note"] = "Totals across many filings are not released here; see them on the query's page."
        tables.append(entry)
    return out | {"tables": tables}


_RUN = {
    "search": lambda a, u: figures.scrub(api.search(a["query"], a.get("type") or "all", a.get("limit") or 10)),
    "get_person": lambda a, u: _person(a),
    "get_organization": lambda a, u: _org(a),
    "get_entity": lambda a, u: _entity(a),
    "follow_the_money": lambda a, u: _money_trail(a),
    "find_funders": lambda a, u: _find_funders(a),
    "list_datasets": lambda a, u: {"datasets": api.datasets(), "license": api.LICENSE},
    "search_dataset": lambda a, u: figures.scrub(api.dataset_search(a["dataset"], a["query"], a.get("limit") or 10)),
    "list_leaderboards": lambda a, u: api.leaderboards(),
    "get_leaderboard": lambda a, u: _leaderboard(a),
    "get_links": lambda a, u: figures.scrub(api.xlinks_view(a["kind"], str(a["key"]))),
    "get_area": lambda a, u: _area(a),
    "ask": _plain_question,
    "deep_query_estimate": _deep_estimate,
    "deep_query_run": _deep_run,
    "deep_query_result": _deep_result,
}


def _ok(i, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": i, "result": result}


def _err(i, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": i, "error": {"code": code, "message": message}}


def _tool_error(text: str) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": True}


def _call(name: str, args: dict, user: dict, client_id: str | None) -> dict:
    """A tool result: the data as JSON text (for every client) and as structuredContent. Every call is limited and
    logged. Bad input or a record that isn't there is a tool error the model can read, not a protocol error."""
    t0, status = time.monotonic(), "ok"
    try:
        store.check_call(user["id"])
        data = mcp_cache.get(name, args)                    # a repeat costs no database work
        if data is None:
            with store.slot():
                data = api.plain(_RUN[name](args, user))
            mcp_cache.put(name, args, data)
        return {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, default=str)}],
                "structuredContent": data, "isError": False}
    except store.Throttled as ex:
        status = "throttled"
        return _tool_error(f"{ex} (retry after {ex.retry_after} seconds)")
    except Refused as ex:
        status = "refused"
        return _tool_error(str(ex))
    except HTTPException as ex:
        status = f"error {ex.status_code}"
        return _tool_error(str(ex.detail) if ex.status_code != 503 else "FURP is busy; try again in a few seconds.")
    except (KeyError, TypeError, ValueError) as ex:
        status = "bad arguments"
        return _tool_error(f"bad arguments: {type(ex).__name__}: {ex}")
    except Exception:  # noqa: BLE001
        status = "failed"
        log.exception("mcp: %s failed", name)
        return _tool_error("FURP hit an error running this tool; try again shortly.")
    finally:
        store.record(user["id"], client_id, name, args, status, int((time.monotonic() - t0) * 1000))


async def handle(msg, user: dict, client_id: str | None = None) -> dict | None:
    """One JSON-RPC message: its response, or None for a notification."""
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
        return _err(msg.get("id") if isinstance(msg, dict) else None, -32600, "Invalid Request")
    i, method, params = msg.get("id"), msg["method"], msg.get("params") or {}
    if "id" not in msg:                                     # notifications (initialized, cancelled...): nothing back
        return None
    if method == "initialize":
        asked = params.get("protocolVersion")
        return _ok(i, {"protocolVersion": asked if asked in VERSIONS else VERSIONS[0],
                       "capabilities": {"tools": {"listChanged": False}}, "serverInfo": SERVER,
                       "instructions": INSTRUCTIONS})
    if method == "ping":
        return _ok(i, {})
    if method == "tools/list":
        return _ok(i, {"tools": TOOLS})
    if method == "tools/call":
        name, args = params.get("name"), params.get("arguments") or {}
        if name not in _RUN:
            return _err(i, -32602, f"Unknown tool: {name}")
        if not isinstance(args, dict):
            return _err(i, -32602, "arguments must be an object")
        return _ok(i, await run_in_threadpool(_call, name, args, user, client_id))
    if method in ("resources/list", "prompts/list"):
        return _ok(i, {method.split("/")[0]: []})
    return _err(i, -32601, f"Method not found: {method}")


def on_connector_host(request: Request) -> bool:
    """True on mcp.furp.org. furp.org/mcp, the old address, redirects there (owner, 2026-12-23)."""
    host = (request.headers.get("host") or "").split(":")[0].lower()
    return host not in ("furp.org", "www.furp.org", "dev.furp.org", "dev.strategystudio.org")


def _moved() -> Response:
    return Response(status_code=308, headers={**CORS, "Location": oauth.RESOURCE})


def _unauthorized(request: Request) -> JSONResponse:
    return JSONResponse({"error": "invalid_token", "error_description": oauth.NOTICE}, status_code=401,
                        headers={**CORS, "WWW-Authenticate": oauth.challenge_header(request.url.path),
                                 "Access-Control-Expose-Headers": "Mcp-Session-Id, WWW-Authenticate"})


@router.post("/mcp/", include_in_schema=False)
@router.post("/mcp", include_in_schema=False)
async def mcp_post(request: Request):
    if not on_connector_host(request):
        return _moved()
    ip = request.client.host if request.client else "unknown"
    user, client_id = await run_in_threadpool(oauth.bearer_user, request)
    if not user:
        if await run_in_threadpool(store.over, f"noauth:{ip}", 60, 120):
            return JSONResponse({"error": "too many requests"}, status_code=429, headers={**CORS, "Retry-After": "60"})
        return _unauthorized(request)
    if await run_in_threadpool(store.over, f"msg{user['id']}", 60, store.limit("user_per_minute") * 4):
        return JSONResponse({"error": "rate limited"}, status_code=429, headers={**CORS, "Retry-After": "60"})
    raw = await request.body()
    if len(raw) > 20000:
        return JSONResponse(_err(None, -32600, "Request too large"), status_code=413, headers=CORS)
    try:
        body = json.loads(raw)
    except ValueError:
        return JSONResponse(_err(None, -32700, "Parse error"), status_code=400, headers=CORS)
    if isinstance(body, list):
        if not body:
            return JSONResponse(_err(None, -32600, "Invalid Request"), status_code=400, headers=CORS)
        replies = [r for r in [await handle(m, user, client_id) for m in body[:5]] if r is not None]
        return JSONResponse(replies, headers=CORS) if replies else Response(status_code=202, headers=CORS)
    reply = await handle(body, user, client_id)
    return JSONResponse(reply, headers=CORS) if reply is not None else Response(status_code=202, headers=CORS)


@router.get("/mcp/", include_in_schema=False)
@router.get("/mcp", include_in_schema=False)
async def mcp_get(request: Request):
    if not on_connector_host(request):
        return _moved()
    # No server-initiated stream (the spec allows 405 here). People who open the URL get a pointer to the docs.
    return JSONResponse({"error": f"This is FURP's MCP server. {oauth.NOTICE} Add {oauth.RESOURCE} to your assistant "
                                  f"as a remote MCP server. Setup: {SITE_URL}/developers/claude"},
                        status_code=405, headers={**CORS, "Allow": "POST, OPTIONS"})


@router.delete("/mcp/", include_in_schema=False)
@router.delete("/mcp", include_in_schema=False)
async def mcp_delete(request: Request):
    if not on_connector_host(request):
        return _moved()
    return Response(status_code=405, headers={**CORS, "Allow": "POST, OPTIONS"})


@router.options("/mcp/", include_in_schema=False)
@router.options("/mcp", include_in_schema=False)
async def mcp_options():
    return Response(status_code=204, headers=CORS)


@router.get("/for-ai", include_in_schema=False)
def for_ai_page(request: Request):
    from app.main import render
    return render(request, "for_ai.html", mcp_url=oauth.RESOURCE)


@router.get("/developers/claude", include_in_schema=False)
def setup_page(request: Request):
    from app.main import render
    return render(request, "developers_claude.html", mcp_url=oauth.RESOURCE, notice=oauth.NOTICE,
                  limits={k: store.limit(k) for k in ("user_per_minute", "user_per_day", "ask_per_user_day")}, tools=TOOLS)
