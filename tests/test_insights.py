"""Home-page insights (app/insights.py): the query files are well formed, hooks fill from real rows, the page 404s cleanly."""
import re

import pytest

from starlette.testclient import TestClient

from app import ideas, insights, main

client = TestClient(main.app)


def test_every_insight_is_well_formed():
    all_ = insights.load_all()
    assert len(all_) >= 60
    for i in all_:
        assert re.fullmatch(r"[a-z0-9-]+", i["slug"]), i["slug"]
        assert i["theme"] in ideas.THEMES, i["slug"]
        assert re.match(r"(?is)\s*(with|select)\b", i["sql"]), i["slug"]
        assert not re.search(r"(?i)\b(insert|update|delete|drop|alter|truncate|create)\b", i["sql"]), i["slug"]
        assert re.search(r"(?i)\blimit\b", i["sql"]), i["slug"]
        assert i["cols"] and i["hook"] and i["title"] and i["why"], i["slug"]


def test_hook_fills_from_the_top_row_with_money():
    ins = {"hook": "{name} holds {gav_m} across {n} funds"}
    rows = [{"name": "Acme Fund", "gav": 1_250_000_000}, {"name": "B", "gav": 5}]
    assert insights.hook_for(ins, rows) == "Acme Fund holds $1.2B across 2 funds" or \
        insights.hook_for(ins, rows) == "Acme Fund holds $1.3B across 2 funds"
    assert insights.money(0) == "$0" and insights.money(12_300) == "$12.3K"


def test_links_and_cells():
    assert insights.link_for("/org/{ein}", {"ein": "123"}) == "/org/123"
    assert insights.link_for(None, {}) is None
    assert insights.fmt_cell(1500000, "money") == "$1.5M"


def test_unknown_insight_is_404():
    assert client.get("/insight/nope-nothing").status_code == 404


def test_insight_theme_and_url(monkeypatch):
    assert ideas.theme({"intent": "insight", "theme": "Food and recalls"}) == "Food and recalls"
    assert ideas.theme({"intent": "insight", "theme": "bogus"}) in ideas.THEMES


def test_old_pools_with_old_themes_still_page():
    """/today/<old day> must not loop when a pool's themes are the earlier ones (a hang on this froze the deploy)."""
    old = [p["day"] for p in ideas.pools()]
    for day in old[-2:]:
        d, items = ideas.pool_items(day, limit=ideas.DAY_PAGE)
        assert d == day and len(items) <= ideas.DAY_PAGE
        assert client.get(f"/today/{day.isoformat()}").status_code == 200
