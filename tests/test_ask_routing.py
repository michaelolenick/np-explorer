"""The routing misses of the first 50 questions on DeepSeek (owner, 2026-12-24): the prompt says how, the searches behind it answer."""
from app import ask, boards, funders, recalls


def test_the_prompt_carries_the_examples():
    for s in ("biggest budgets", "meat poultry", "fed-top-recipients, no name", "name universities", "fundraising-expenses (event-spending only"):
        assert s in ask.SYSTEM


def test_real_filters_stay_and_filler_goes():
    v = lambda n: ask.validate("leaderboard", {"board": "fed-top-recipients", "name": n})["name"]      # noqa: E731
    assert v("universities") == "university" and v("Lockheed Martin") == "Lockheed Martin" and v("Bank of America") == "Bank of America"
    assert v("companies") is None and v("large donors") is None and v("tied") is None and v(None) is None


def test_revenue_order_reaches_the_query(monkeypatch):
    i = ask.validate("orgs_in_topic", {"keywords": "hospitals", "sort": "revenue"})
    assert i["sort"] == "revenue" and "sort" not in ask.validate("orgs_in_topic", {"keywords": "hospitals", "sort": "x"})
    seen = {}
    monkeypatch.setattr(funders, "available", lambda: True)
    monkeypatch.setattr(funders, "topic", lambda *a, **k: seen.update(k) or {"rows": [], "words": [], "total": 0})
    ask._funding(i)
    assert seen["by_revenue"] is True and "largest revenue first" in ask.describe(i)


def test_meat_and_poultry_means_usda(monkeypatch):
    from contextlib import contextmanager
    sql = []
    class C:
        def execute(self, q, p=None):
            sql.append(q); return self
        def fetchall(self): return []
    @contextmanager
    def conn(*a, **k): yield C()
    monkeypatch.setattr(recalls.db, "conn", conn); monkeypatch.setattr(recalls, "_ok", lambda c: True)
    recalls.search(reason="meat poultry"); assert "r.source = 'fsis'" in sql[-1]
    recalls.search(reason="listeria"); assert "ILIKE" in sql[-1]


def test_the_fundraising_board_exists():
    b = boards.get("fundraising-expenses")
    assert b and b.per_org and "f.fundraising_expenses" in b.sql
