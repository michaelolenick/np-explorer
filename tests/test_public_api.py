"""FURP for AI assistants (owner, 2026-10-27): llms.txt, JSON-LD, one URL per entity, the /api/v1 JSON API and the
MCP server at /mcp. Runs against the shared database, like the other page tests."""

import json
import re

import pytest
from starlette.testclient import TestClient

from app import main, mcp, public_api, seo, slugs

client = TestClient(main.app)            # no `with`: keeps the shared pool open
RED_CROSS = "530196605"


@pytest.fixture(autouse=True, scope="module")
def pool():
    from app import db
    try:
        db.pool.open()
    except Exception:  # noqa: BLE001 - already open
        pass


def _ld(html: str) -> list[dict]:
    return [json.loads(m) for m in re.findall(r'<script type="application/ld\+json">(.*?)</script>', html, re.S)]


def test_llms_txt_is_concise_with_real_links_and_full_version_lists_every_dataset():
    r = client.get("/llms.txt")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/markdown")
    t = r.text
    assert t.startswith("# FURP\n\n> FURP (Find UR People) is a free public records explorer run by FURP Inc., an Indiana nonprofit.")
    assert len(t.splitlines()) < 60 and "## Optional" in t and "/llms-full.txt" in t
    import re
    links = sorted(set(re.findall(r"https://(?:dev\.)?furp\.org(/[A-Za-z0-9/_.-]*)(?=[)\s:]|$)", t)))
    assert len(links) >= 10
    for u in links:                                  # every plain furp.org link in it loads
        if "{" in u or u in ("/sitemap.xml", "/mcp"):
            continue
        assert client.get(u, follow_redirects=False).status_code in (200, 301, 302), u
    full = client.get("/llms-full.txt").text
    assert len(full) > len(t) and "Notes for assistants" in full and "context window" in full
    for d in public_api.datasets():
        assert d["name"] in full
    assert "/org/{name-slug}-{ein}" in full and "/mcp" in full and "/api/v1" in full
    assert "/ask?q=" not in t and "/ask?q=" not in full      # never send assistants to the pages that call a language model


def test_home_page_has_website_with_a_name_search_action():
    graph = _ld(client.get("/").text)[0]["@graph"]
    site = next(x for x in graph if x["@type"] == "WebSite")
    assert site["potentialAction"]["target"]["urlTemplate"].endswith("/search?type=name&q={search_term_string}")
    assert any(x["@type"] == "Organization" for x in graph)


def test_org_page_json_ld_has_identifiers():
    r = client.get(f"/org/{RED_CROSS}", follow_redirects=True)
    ld = _ld(r.text)[0]
    assert ld["@type"] == "NGO" and ld["taxID"] == "53-0196605" and ld["@id"] == ld["url"]
    assert {"@type": "PropertyValue", "propertyID": "EIN", "value": "53-0196605"} in ld["identifier"]
    assert any("propublica.org" in x for x in ld["sameAs"])
    assert all(v is not None for v in (ld.get("address") or {}).values())


def test_entity_ld_identifiers_and_same_as():
    d = seo.ld("Corporation", "JPMORGAN CHASE & CO", "/corporate/company/jpmorgan-chase-and-co-19617", cik="0000019617")
    assert d["identifier"] == [{"@type": "PropertyValue", "propertyID": "SEC CIK", "value": "19617"}]
    assert d["sameAs"] == ["https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK=0000019617"]
    d = seo.ld("Organization", "Acme", "/business/VA/1", registry=("VA", "S1"), address={"addressLocality": None})
    assert d["identifier"][0]["propertyID"] == "VA business entity ID" and "address" not in d


def test_one_url_per_org():
    assert slugs.parse("org", "53-0196605") == RED_CROSS                  # the EIN as the IRS writes it
    r = client.get("/org/53-0196605", follow_redirects=False)
    assert r.status_code == 301 and r.headers["location"].endswith(f"-{RED_CROSS}")
    r = client.get(f"/org/{RED_CROSS}/", follow_redirects=False)
    assert r.status_code == 301 and r.headers["location"] == f"/org/{RED_CROSS}"     # permanent, not 307


def test_api_index_datasets_and_search():
    idx = client.get("/api/v1").json()
    assert idx["mcp_server"].endswith("/mcp") and "context window" in idx["for_ai_assistants"]
    ids = {d["id"] for d in client.get("/api/v1/datasets").json()["datasets"]}
    assert {"nonprofits", "people", "patents", "business-registries"} <= ids
    r = client.get("/api/v1/search?q=american+national+red+cross&type=organizations").json()
    org = next(o for o in r["organizations"] if o["ein"] == RED_CROSS)
    assert org["url"] == f"{public_api.SITE_URL}/org/american-national-red-cross-{RED_CROSS}"
    assert client.get("/api/v1/search?q=a").status_code == 400
    assert client.get("/api/v1/datasets/federal-spending?q=acme").status_code == 400     # profiles only
    assert client.get("/api/v1/datasets/nope?q=acme").status_code == 404


def test_api_org_and_person_profiles_carry_canonical_urls():
    o = client.get("/api/v1/organizations/53-0196605").json()
    assert o["ein"] == "53-0196605" and o["url"].endswith(f"-{RED_CROSS}") and o["filings"]
    people = o["people_latest_year"]["people"]
    assert people and all(p["person_url"].startswith(public_api.SITE_URL + "/person/") for p in people if p.get("cluster_id"))
    assert client.get(o["url"].replace(public_api.SITE_URL, "/api/v1/organizations")).json()["ein"] == "53-0196605"
    pid = people[0]["cluster_id"]
    p = client.get(f"/api/v1/people/{pid}").json()
    assert p["url"] == public_api.SITE_URL + slugs.canonical("person", pid, p["name"])
    assert any(r["ein"] == RED_CROSS for r in p["nonprofit_roles"]) and "license" in p
    assert client.get("/api/v1/people/999999999999").status_code == 404


def _rpc(method, params=None, i=1):
    body = {"jsonrpc": "2.0", "method": method, **({"id": i} if i is not None else {}), **({"params": params} if params else {})}
    from app import mcp_oauth, mcp_store
    user = {"id": 0, "email": "pytest@example.org", "status": "active"}
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(mcp_oauth, "bearer_user", lambda request: (user, "pytest"))
        mp.setattr(mcp_store, "check_call", lambda uid: None)
        mp.setattr(mcp_store, "record", lambda *a: None)
        mp.setattr(mcp_store, "over", lambda *a: False)
        mp.setattr(mcp_store, "overloaded", lambda: False)
        mp.setattr(mcp.mcp_cache, "get", lambda *a: None)
        mp.setattr(mcp.mcp_cache, "put", lambda *a: None)
        return client.post("/mcp", json=body, headers={"Accept": "application/json, text/event-stream", "host": "mcp.furp.org"})


def test_mcp_handshake_and_tools():
    r = _rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}})
    res = r.json()["result"]
    assert res["protocolVersion"] == "2025-06-18" and res["serverInfo"]["name"] == "furp" and "context window" in res["instructions"]
    assert _rpc("initialize", {"protocolVersion": "1999-01-01"}).json()["result"]["protocolVersion"] == mcp.VERSIONS[0]
    assert _rpc("notifications/initialized", i=None).status_code == 202
    tools = {t["name"]: t for t in _rpc("tools/list").json()["result"]["tools"]}
    assert {"search", "get_person", "get_organization", "list_datasets", "search_dataset"} <= set(tools)
    writes = {n for n, t in tools.items() if not t["annotations"]["readOnlyHint"]}
    assert writes == {"deep_query_estimate", "deep_query_run"}          # they save a plan and start a job
    assert all(t["annotations"][h] is False for t in tools.values() for h in ("destructiveHint", "openWorldHint"))
    res = _rpc("tools/call", {"name": "get_organization", "arguments": {"organization": "53-0196605"}}).json()["result"]
    assert not res["isError"] and res["structuredContent"]["url"].endswith(f"-{RED_CROSS}")
    assert json.loads(res["content"][0]["text"])["ein"] == "53-0196605"
    bad = _rpc("tools/call", {"name": "get_person", "arguments": {"person": "nobody"}}).json()["result"]
    assert bad["isError"]
    assert _rpc("nope").json()["error"]["code"] == -32601
    assert client.get("/mcp", headers={"host": "mcp.furp.org"}).status_code == 405


def test_developers_page_uses_the_site_layout():
    r = client.get("/developers")
    assert r.status_code == 200 and "/mcp" in r.text and 'class="wide contained"' in r.text
    assert '<link rel="canonical" href="https://furp.org/developers">' in r.text or "/developers\">" in r.text


def test_mcp_search_with_a_small_limit_is_not_slow():
    # A limit under 3 used to force the misspelling fallback (trigram neighbours of "foundation": a 5 s timeout) on
    # every search; MCP clients often ask for one or two results (owner, 2026-11-12).
    res = _rpc("tools/call", {"name": "search", "arguments": {"query": "Gates Foundation", "limit": 2}}).json()["result"]
    assert not res["isError"], res["content"][0]["text"]
    orgs = res["structuredContent"]["organizations"]
    assert len(orgs) == 2 and all("GATES" in o["name"] for o in orgs)
