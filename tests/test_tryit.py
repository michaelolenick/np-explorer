"""Things to try (app/tryit.py): three a day, different each day, only ones that work; "tell me about X" reads as X."""
import datetime as dt

from starlette.testclient import TestClient

from app import db, main, tryit
from app.tryit_data import EXAMPLES

db.pool.open(wait=True)
client = TestClient(main.app)


def test_examples_cover_many_kinds_of_data():
    cats = {c for c, _ in EXAMPLES}
    assert len(EXAMPLES) >= 60 and len(cats) >= 10
    assert len({q for _, q in EXAMPLES}) == len(EXAMPLES)


def test_about_entity():
    assert tryit.about_entity("Tell me about Walmart") == "Walmart"
    assert tryit.about_entity("tell me about the Gates Foundation?") == "Gates Foundation"
    assert tryit.about_entity("Who is Jane Q Public") == "Jane Q Public"
    assert tryit.about_entity("which charities spend the most on galas") is None
    assert tryit.about_entity("tell me about " + "word " * 8) is None


def test_rotation_mixes_categories_and_covers_all_before_repeating():
    rows = [{"q": f"{c}{i}", "category": c} for c in "abcd" for i in range(5)]
    order = tryit._rotation(rows)
    assert sorted(order) == sorted(r["q"] for r in rows)
    assert all(len({q[0] for q in order[i:i + 3]}) == 3 for i in range(0, 12, 3))     # three topics in a row


def test_three_a_day_and_a_different_three_tomorrow(monkeypatch):
    class Conn:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, *a): return types_rows
    import types
    types_rows = types.SimpleNamespace(fetchall=lambda: [{"q": f"{c}{i}", "category": c} for c in "abcdef" for i in range(4)])
    monkeypatch.setattr(db, "conn", lambda: Conn())
    d = dt.date(2026, 12, 1)
    a, b = tryit.today(d), tryit.today(d + dt.timedelta(days=1))
    assert len(a) == 3 and len(b) == 3 and not {x["q"] for x in a} & {x["q"] for x in b}
    assert a == tryit.today(d)


def test_home_page_lists_things_to_try():
    html = client.get("/").text
    assert "Things to try" in html and 'id="ideas"' in html
    assert html.count('<a href="/search?q=') >= 3


def test_tell_me_about_a_listed_company_goes_to_its_profile():
    r = client.get("/search", params={"q": "Tell me about Walmart"}, follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"].startswith("/s1/104169")
