from fastapi.testclient import TestClient

from app import config
from app.main import app


def test_collective_page_lists_countries_and_links_from_about_menu():
    c = TestClient(app)
    t = c.get("/team/collective").text
    assert "The FURP Collective" in t and config.COLLECTIVE_INTRO in t
    for country, detail in config.COLLECTIVE_COUNTRIES:
        assert country in t
    assert "United States (Indiana, Texas)" in t and "Spain (Madrid)" in t
    assert '<a href="/contact">Join us: add light to the world.</a>' in t
    assert '<a class="nav-drop-sub" href="/team/collective">The FURP Collective</a>' in c.get("/about").text
    assert "/team/collective" in c.get("/team").text.split("<h1>THE FURP OPEN DATA ALLIANCE</h1>")[1]
