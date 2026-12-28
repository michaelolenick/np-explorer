"""The Wire's stories on the front page and /the-wire (app/thewire.py)."""
import json

import pytest
from fastapi.testclient import TestClient

from app import db, homesnap, thewire


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(homesnap, "DIR", tmp_path)
    db.pool.open(wait=True)
    from app.main import app
    return TestClient(app)


def _feed(monkeypatch, items):
    monkeypatch.setattr(thewire, "_get", lambda: json.dumps({"items": items}).encode())
    return thewire.refresh(force=True)


def _item(n, **kw):
    return {"title": f"Story number {n}", "url": f"https://example.com/{n}", "date_published": f"2026-12-{n:02d}T09:00:00.000Z",
            "_wire": {"publication": "Ananova"}, **kw}


def test_five_newest_above_browse_and_all_on_the_page(client, monkeypatch):
    assert _feed(monkeypatch, [_item(n) for n in range(1, 8)]) == "changed"
    t = client.get("/?more=1").text
    assert t.index("Stories from The Wire") < t.index("Story number 7") < t.index("Story number 3") < t.index("Browse everything")
    assert "Story number 2" not in t and 'href="/the-wire"' in t
    r = client.get("/the-wire")
    assert all(f"Story number {n}" in r.text for n in range(1, 8)) and r.headers["cache-control"] == "private, max-age=900"


def test_titles_are_escaped_and_bad_links_left_out(client, monkeypatch):
    _feed(monkeypatch, [_item(1, title='<script>alert(1)</script> "A" & B'), _item(2, url="javascript:alert(1)"), _item(3, date_published=None)])
    for path in ("/?more=1", "/the-wire"):
        t = client.get(path).text
        assert "&lt;script&gt;alert(1)" in t and "<script>alert(1)" not in t and "javascript:alert" not in t and "Story number 3" in t


def test_an_empty_list_replaces_and_hides_a_failure_keeps(client, monkeypatch):
    _feed(monkeypatch, [_item(1)])

    def down():
        raise OSError("down")
    monkeypatch.setattr(thewire, "_get", down)
    assert thewire.refresh(force=True) == "failed" and len(thewire.stories()) == 1
    monkeypatch.setattr(thewire, "_get", lambda: b"<html>login</html>")
    assert thewire.refresh(force=True) == "failed" and len(thewire.stories()) == 1
    assert thewire.refresh() == "not due"
    assert _feed(monkeypatch, []) == "changed" and thewire.stories() == []
    assert "Stories from The Wire" not in client.get("/?more=1").text and client.get("/the-wire").status_code == 200
