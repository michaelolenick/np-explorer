"""find_funders: a cause catches its synonyms, funders page past 50, and no figure goes out unchecked (owner, 2026-12-23)."""
import datetime as dt

import pytest

from app import ask, causes, deep, find_funders as ff, freshness, funders, mcp, mcp_cache, mcp_figures

QUESTION = "find three good donors for a nonprofit for new mothers and their babies"


@pytest.mark.parametrize("text", [QUESTION, "maternal health", "prenatal care", "postpartum depression", "doula training", "midwives",
                                  "newborn supplies", "breastfeeding support", "home visiting", "diaper bank", "pregnant women"])
def test_the_cause_is_recognized(text):
    assert causes.match(text) == "maternal and infant health"


@pytest.mark.parametrize("text", ["food banks in Ohio", "women in space", "mother nature trails", "parent teacher associations", ""])
def test_other_causes_are_not(text):
    assert causes.match(text) is None


def test_score_rewards_total_recency_and_count():
    base = ff.score(1_000_000, 10, 2024, 10_000_000, 100, 2025)
    assert ff.score(5_000_000, 10, 2024, 10_000_000, 100, 2025) > base
    assert ff.score(1_000_000, 10, 2025, 10_000_000, 100, 2025) > base
    assert ff.score(1_000_000, 40, 2024, 10_000_000, 100, 2025) > base
    assert ff.score(0, 0, None, 0, 0, 2025) == 0


@pytest.fixture
def pool():
    from app import db
    try:
        db.pool.open(wait=True)
    except Exception:  # noqa: BLE001 - already open
        pass


def test_live_question_finds_the_field_and_perigee(pool):
    group = ff.cohort(QUESTION, (), (), None, None)
    assert len(group["eins"]) > 1000                                    # it was 11
    got = ff.ranked(tuple(group["eins"]))
    assert len(got["rows"]) > 100                                       # it was 50
    assert "830847498" in [r["grantor_ein"] for r in got["rows"][:25]]  # Perigee Fund
    scores = [r["score"] for r in got["rows"]]
    assert scores == sorted(scores, reverse=True)
    assert not {r["kind"] for r in got["rows"]} & {"DAF sponsor"}


def test_topic_search_catches_the_synonyms(pool):
    t = funders.topic.__wrapped__("mothers babies")
    assert t["mode"] == "cause" and t["total"] > 1000 and "doula" in t["also"]
    assert funders.topic.__wrapped__("astronaut")["mode"] == "all"


def _fake(monkeypatch, held: bool):
    rows = [{"grantor_ein": f"{i:09d}", "name": f"FUNDER {i}", "kind": "Private foundation", "total": 1000 * i, "in_kind": 0,
             "n_grants": 2, "recipients": 1, "last_year": 2024, "score": 1.0} for i in range(1, 61)]
    monkeypatch.setattr(ff, "cohort", lambda *a: {"eins": ["111111111"], "matched_on": ["x"]})
    monkeypatch.setattr(ff, "ranked", lambda eins, kind: {"rows": rows, "found": 60, "donor_advised": 3, "since": 2020})
    monkeypatch.setattr(ff, "examples", lambda *a: {})
    monkeypatch.setattr(ff, "returns", lambda g, since: {e: [{"id": 1, "object_id": 5, "filed_date": dt.date(2025, 5, 1), "tax_year": 2024,
                                                              "form_type": "990PF"}] for e in g})
    monkeypatch.setattr(freshness, "check", lambda rs, checks: ["a newer return" if held else None for _ in rs])


def test_pages_and_sources(monkeypatch):
    _fake(monkeypatch, held=False)
    a = mcp._find_funders({"cause": "x y", "limit": 50})
    b = mcp._find_funders({"cause": "x y", "limit": 50, "offset": a["next_offset"]})
    assert [f["rank"] for f in a["funders"] + b["funders"]] == list(range(1, 61)) and "next_offset" not in b
    fig = a["funders"][0]["figures"]
    assert fig["values"]["cash_given"] == 1000 and "990-PF" in fig["source"] and "May 1, 2025" in fig["source"]
    assert fig["original_url"] and fig["furp_url"]


def test_a_newer_return_holds_the_figure(monkeypatch):
    _fake(monkeypatch, held=True)
    f = mcp._find_funders({"cause": "x y"})["funders"][0]
    assert "held" in f["figures"] and "values" not in f["figures"] and "1000" not in str(f)


def test_nothing_to_go_on_is_refused():
    with pytest.raises(mcp.Refused):
        mcp._find_funders({})


def test_assistants_are_pointed_to_it():
    tools = {t["name"]: t for t in mcp.TOOLS}
    assert set(tools) == set(mcp._RUN)
    assert "find_funders" in mcp.INSTRUCTIONS and "find_funders" in tools["search"]["description"]
    assert "for a cause" in tools["find_funders"]["description"]
    assert mcp_cache.TTL["find_funders"] <= 6 * 3600
    assert tools["follow_the_money"]["inputSchema"]["properties"]["offset"]


def test_deep_queries_run_for_the_connector_while_the_site_is_paused(monkeypatch):
    monkeypatch.setenv("AI_PAUSED", "1")
    monkeypatch.setattr(deep, "deep_allowed", lambda user: True)
    assert ask.paused() and mcp._deep_user({"id": 1, "email": "x", "status": "active"}) is None
    monkeypatch.setattr(deep, "deep_allowed", lambda user: False)
    with pytest.raises(mcp.Refused):
        mcp._deep_user({"id": 1, "email": "x", "status": "active"})


def test_only_the_oauth_address_is_listed():
    """Owner, 2026-12-23: the only MCP endpoint listed is https://mcp.furp.org/mcp, with OAuth sign-in."""
    import re
    from pathlib import Path

    from app import public_api
    root = Path(__file__).resolve().parent.parent
    texts = {str(p): p.read_text() for p in [*root.glob("templates/*.html"), root / "static/robots.txt"]}
    texts |= {"llms.txt": public_api.llms_concise(), "api": public_api.MCP_URL}
    for name, text in texts.items():
        assert not re.search(r"(?<!mcp\.)furp\.org/mcp|mcp\.furp\.org(?!/mcp)", text), name
    assert "OAuth" in texts["llms.txt"] and public_api.MCP_URL == "https://mcp.furp.org/mcp"


def test_openai_domain_challenge(monkeypatch, tmp_path):
    from app import mcp_oauth
    monkeypatch.setattr(mcp_oauth, "OPENAI_CHALLENGE", tmp_path / "t.txt")
    assert mcp_oauth.openai_challenge().status_code == 404
    (tmp_path / "t.txt").write_text("abc123\n")
    r = mcp_oauth.openai_challenge()
    assert r.body == b"abc123" and r.media_type == "text/plain"
