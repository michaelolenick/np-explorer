"""Police press releases: /police and /police/feed.json (app/police.py)."""
import datetime as dt

import pytest
from fastapi.testclient import TestClient

from app import db


@pytest.fixture(scope="module")
def client():
    db.pool.open(wait=True)
    from app.main import app
    return TestClient(app)


def test_feed_has_the_press_feeds_fields_and_only_recent_releases(client):
    j = client.get("/police/feed.json?limit=200").json()
    assert j["count"] == len(j["releases"]) > 0
    press = client.get("/press/feed.json?limit=1").json()["releases"][0]
    oldest = (dt.date.today() - dt.timedelta(days=9)).isoformat()
    for r in j["releases"]:
        assert set(press) <= set(r) and r["title"] and r["organization"] and r["original_url"].startswith("http")
        assert r["published"] >= oldest, r                      # the history backfill never shows
        assert r["country"] in ("DE", "AT", "CH") and r["language"]


def test_feed_filters(client):
    j = client.get("/police/feed.json?country=at&limit=20").json()["releases"]
    assert j and {r["country"] for r in j} == {"AT"}
    first = j[-1]["received"]
    assert all(r["received"] > first for r in client.get("/police/feed.json", params={"country": "AT", "since": first}).json()["releases"])
    assert client.get("/police/feed.json?since=" + first).status_code == 200          # a + not escaped by the caller
    assert client.get("/police/feed.json?since=nonsense").status_code == 400
    assert client.get("/police/feed.json?country=XX").status_code == 400


def test_page_and_front_page_link(client):
    t = client.get("/police").text
    assert "Police press releases" in t and "/police/feed.json" in t and client.get("/police?country=CH&page=2").status_code == 200
    assert 'href="/police"' in client.get("/?more=1").text


def test_feed_reads_past_200_without_gaps_or_repeats(client):
    whole = [r["id"] for p in (1, 2, 3) for r in client.get(f"/police/feed.json?limit=20&page={p}").json()["releases"]]
    first = client.get("/police/feed.json?limit=20").json()
    got, j = [r["id"] for r in first["releases"]], first
    for _ in range(2):
        j = client.get(j["next"].removeprefix("https://furp.org")).json()
        got += [r["id"] for r in j["releases"]]
    assert len(set(got)) == len(got) == 60 and got == whole
    cut = first["releases"][-1]["received"]
    assert all(r["received"] < cut for r in client.get("/police/feed.json?before=" + cut).json()["releases"])       # + not escaped
    day = (dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=1)).isoformat()
    assert all(r["received"][:10] < day for r in client.get("/police/feed.json?before=" + day).json()["releases"])
    assert client.get("/police/feed.json?before=nonsense").status_code == 400
    assert client.get("/police/feed.json?limit=200&page=100").json()["next"] is None
    assert client.get("/police/feed.json").headers["cache-control"] == "private, max-age=900"
