"""`search` in the MCP server: EINs, and the national organization first for common names (owner, 2026-12-25)."""

import pytest
from starlette.testclient import TestClient

from app import main, mcp, mcp_cache, org_rank, public_api

RED_CROSS = "530196605"
BGCA, HABITAT = "135562976", "911914868"


@pytest.fixture(autouse=True, scope="module")
def pool():
    from app import db
    try:
        db.pool.open()
    except Exception:  # noqa: BLE001 - already open
        pass


def _mcp(query, kind="organizations", limit=10):
    return mcp._RUN["search"]({"query": query, "type": kind, "limit": limit}, {"id": 0}).get("organizations") or []


@pytest.mark.parametrize("q", ["530196605", "53-0196605", " 53-0196605 ", "EIN 53-0196605", "EIN: 530196605"])
@pytest.mark.parametrize("kind", ["organizations", "all"])
def test_an_ein_finds_its_organization_with_or_without_the_dash(q, kind):
    first = _mcp(q, kind)[0]
    assert first["ein"].replace("-", "") == RED_CROSS and first["name"] == "AMERICAN NATIONAL RED CROSS"
    assert first["url"].endswith("/org/american-national-red-cross-530196605")


def test_only_a_whole_ein_is_read_as_one():
    assert org_rank.ein("53-0196605") == RED_CROSS
    for q in ("5301966", "5301966051", "Post 530196605", "3M", "", None):
        assert org_rank.ein(q) is None


def test_an_unknown_ein_is_empty_not_an_error():
    assert _mcp("00-0000000") == []


@pytest.mark.parametrize("q, ein", [
    ("American Red Cross", RED_CROSS), ("Red Cross", RED_CROSS), ("american national red cross", RED_CROSS),
    ("United Way", "131635294"), ("YMCA", "363258696"), ("Salvation Army", "222406433"),
    ("The Salvation Army", "222406433"), ("Goodwill", "530196517"), ("Goodwill Industries", "530196517"),
    ("Boys and Girls Club", BGCA), ("Boys & Girls Clubs", BGCA), ("Planned Parenthood", "131644147"),
    ("Habitat for Humanity", HABITAT), ("Mayo Clinic", "416011702"), ("Gates Foundation", "562618866")])
@pytest.mark.parametrize("limit", [1, 10])
def test_the_national_organization_comes_first(q, ein, limit):
    assert _mcp(q, limit=limit)[0]["ein"].replace("-", "") == ein


@pytest.mark.parametrize("q, ein", [("United Way of Greater Atlanta", "580566194"), ("YMCA of San Diego County", "952039198"),
                                    ("Goodwill of Central and Northern Arizona", "860104415")])
def test_a_local_name_still_gives_the_local_organization(q, ein):
    assert _mcp(q)[0]["ein"].replace("-", "") == ein


def test_dataset_search_uses_the_same_ranking():
    for q in ("53-0196605", "American Red Cross"):
        assert public_api.dataset_search("nonprofits", q)["results"][0]["ein"].replace("-", "") == RED_CROSS


def test_a_misspelling_still_finds_something():
    assert any("SLOAN" in o["name"] for o in _mcp("memorial sloan kettring"))


def test_size_counts_but_a_stray_large_name_does_not_win():
    def org(n, name, money, **k):
        return {"ein": n, "name": name, "latest_total_revenue": money, "latest_total_assets": None} | k
    rows = [org("1", "RED CROSS", None), org("2", "AMERICAN NATIONAL RED CROSS", 4 * 10**9),
            org("3", "RED CROSSING RANCH", 10**6)]
    assert [o["ein"] for o in org_rank.rank(rows, "Red Cross")] == ["2", "1", "3"]


def test_answers_cached_before_the_change_are_not_reused():
    assert mcp_cache.TOOL_VERSION["search"] >= "2" and mcp_cache.TOOL_VERSION["search_dataset"] >= "2"


def test_there_is_one_search_tool():
    assert [t["name"] for t in mcp.TOOLS].count("search") == 1
    assert TestClient(main.app).get("/api/v1/search", params={"q": "53-0196605", "type": "organizations"}).status_code == 200
