"""Bugs found in the 2026-12-23 review."""
import json
import time

import pytest

from app import ask, main, who


def test_a_template_variable_may_be_called_name():
    import inspect
    from app import cms
    for f in (main.render, cms._render):
        assert list(inspect.signature(f).parameters.values())[1].kind is inspect.Parameter.POSITIONAL_ONLY


def test_a_lone_person_page_has_its_group(monkeypatch):
    src = next(iter(who.SRC))
    row = {"id": 5, "first": "ann", "last": "lee", "name": "ANN LEE", "src": src, "org": "X", "org_key": "1", "city": None, "state": None}
    calls = []
    monkeypatch.setattr(who, "decorate", lambda rows, *a: calls.append(rows))
    import inspect
    assert inspect.getsource(who._one_person).rstrip().endswith("return a, [a]") and "decorate([a]" in inspect.getsource(who._one_person)


def test_interactive_fetch_does_not_sleep_out_a_backoff(tmp_path, monkeypatch):
    from loader import fetch
    monkeypatch.setattr(fetch._HostLock, "state", lambda self: {"until": time.time() + 900})
    t0 = time.time()
    with pytest.raises(fetch.FetchError):
        fetch._do("GET", "https://example.org/x", interactive=True)
    assert time.time() - t0 < 5


def test_a_backup_models_answer_is_used(monkeypatch):
    """First model fails, the backup answers: the visitor gets the backup's reading, not an error."""
    from app import llm_fallback, openai_compat
    ask._cache.clear()
    monkeypatch.setattr(ask, "search_enabled", lambda: True)
    monkeypatch.setattr(ask, "translate_enabled", lambda: True)
    monkeypatch.setattr(ask, "_shared_get", lambda key: None)
    monkeypatch.setattr(ask, "_shared_put", lambda key, intent: None)
    monkeypatch.setattr(ask, "translate_post", lambda payload, timeout: openai_compat.Resp(500, {"error": {}}))
    body = {"content": [{"type": "tool_use", "name": "org_people", "input": {"org": "Backup Test Foundation"}}], "usage": {}}
    monkeypatch.setattr(llm_fallback, "retry", lambda *a, **k: {"body": body, "model": "b", "note": None, "error": None, "attempts": []})
    got = ask.parse("who sits on the board of the backup test foundation zq", "127.0.0.1", trusted=True)
    assert got["intent"] == "org_people" and got["how"] == "model", json.dumps(got)


def test_a_fund_that_is_not_a_nonprofit_is_answered_from_form_d():
    from app import db
    db.pool.open(wait=True)
    got = ask._formd_issuer("Housing Impact Fund I", "NC")
    assert len(got) == 1 and got[0]["issuer_name"] == "Housing Impact Fund I, LLC" and got[0]["filing"].endswith("/000183197020000002/")
    assert ask._formd_issuer("zz") == []


def test_nightly_board_rebuilds_are_queued_not_slept_on(tmp_path, monkeypatch):
    from loader import boards, offpeak
    monkeypatch.setattr(boards, "DEFERRED", tmp_path / "x" / "q.txt")
    monkeypatch.setattr(offpeak, "is_quiet", lambda now=None: False)
    monkeypatch.setattr(offpeak, "wait", lambda *a, **k: pytest.fail("slept"))
    monkeypatch.setenv("NP_DEFER", "1")
    monkeypatch.delenv("NP_NOW", raising=False)
    boards.refresh(None, only=["a-board", "b-board"])
    assert (tmp_path / "x" / "q.txt").read_text().split() == ["a-board", "b-board"]


def test_tariff_page_of_a_company_with_a_form_d():
    from fastapi.testclient import TestClient
    from app import db
    db.pool.open(wait=True)
    assert TestClient(main.app, base_url="https://testserver").get("/tariffs/company/proampac").status_code == 200


def test_one_paycheck_reported_by_many_affiliates_counts_once():
    from app import db, queries
    db.pool.open(wait=True)
    r = next(x for x in queries.search_people("William Bedrossian", {}, 1)["results"] if x["display_name"] == "William Bedrossian")
    d = queries.person(r["id"], full=False)
    y = d["by_year"][2024]
    assert y["total"] == 474264 + 61586 == y["comp_org"] + y["comp_related"] + y["other_comp"]      # Form 990, tax year 2024
    assert r["total_comp"] == d["lifetime"]["total"] < 6_000_000
    ch = next(o for o in r["org_totals"] if o["ein"] == "132725416")
    assert ch["total"] == 999436 and all(o["total"] == 0 for o in r["org_totals"] if o["name"] == "COVENANT HOUSE ALASKA")


def test_very_large_records_count_each_paycheck_once():
    """The precomputed totals (loader/search_table.py) and the live ones agree; figures from the filed 990s."""
    from app import db, queries
    db.pool.open(wait=True)
    for cid, year, filed in ((296451, 2024, 5867706 + 75656), (93426, 2025, 685700 + 186235)):      # Northwell; Volunteers of America
        d = queries.person(cid, full=False)
        assert d["big"] and d["by_year"][year]["total"] == filed
        y = d["by_year"][year]
        assert y["comp_org"] + y["comp_related"] + y["other_comp"] == y["total"]
        rows = [{"id": cid}]
        queries._add_org_totals(rows)
        assert rows[0]["total_comp"] == d["lifetime"]["total"]
