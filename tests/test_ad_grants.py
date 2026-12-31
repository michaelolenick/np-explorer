"""What Google Ad Grants looks for on the site (owner, 2026-12-31): the mission, original text, no dead links, a light page."""
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import db, fmt
from app.main import app

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def c():
    db.pool.open(wait=False)           # no `with`: the lifespan would close the pool for later test modules
    return TestClient(app)


def words(t):
    m = t.split("<main")[-1].split("</main")[0]
    return len(re.sub(r"<(script|style)[\s\S]*?</\1>|<[^>]+>", " ", m).split())


def test_the_mission_line_leads_to_the_mission(c):
    t = c.get("/").text
    line = '<p class="home-sub home-mission">FURP is a free public-records explorer that helps people follow the money.<br><a class="home-mission-link" href="/about#mission">Our full mission statement</a></p>'
    assert line in t and t.index(line) < t.index('class="hx-search"')
    a = c.get("/about").text
    assert 'id="mission"' in a and "To democratize access to public information" in a and "Our vision" in a and "curiosity" in a and "EIN 43-3249194" in a


@pytest.mark.parametrize("path,least", [("/how-to-use", 600), ("/stories", 500), ("/who", 100), ("/politics/donors", 100), ("/business", 100),
                                        ("/uk/companies/search", 80), ("/census/area", 80)])
def test_pages_say_what_they_are(c, path, least):
    r = c.get(path)
    assert r.status_code == 200 and words(r.text) >= least and "\u2014" not in r.text.split("<main")[-1]


def test_links_in_the_new_pages_resolve(c):
    for page in ("/how-to-use", "/stories"):
        t = c.get(page).text.split("<main")[-1].split("</main")[0]
        for u in sorted({h.split("#")[0] for h in re.findall(r'href="(/[^"]*)"', t)} - {""}):
            assert c.get(u).status_code == 200, (page, u)


def test_source_links_are_pages_that_open():
    f = fmt.source_page
    assert f("https://x.org/salaries/111/ (+ 50 department pages)") == "https://x.org/salaries/111/"
    assert f("https://s.org/wp-json/wp/v2/employee?page=1..8") == "https://s.org/"
    assert f("https://nevada.payroll.socrata.com/") == "" and f(None) == "" and f("https://ok.gov/a?b=1") == "https://ok.gov/a?b=1"


def test_the_bot_check_loads_only_when_a_signup_form_is_used(c):
    assert "turnstile/v0/api.js" not in c.get("/about").text
    assert "turnstile/v0/api.js" in (ROOT / "static/nav.js").read_text()


def test_the_home_page_explains_itself_without_javascript(c):
    """One paragraph: what FURP does, who it is for, how to use it; nothing that reads as unfinished (owner, 2026-12-31)."""
    t = c.get("/").text
    p = t.split('<p class="hx-intro">')[1].split("</p>")[0]
    assert "public records" in p and "as the original records are updated, FURP is updated too" in p and "It is for" in p and "To use it" in p and 'href="/how-to-use"' in p and "\u2014" not in p
    assert "LOADING" not in t and "mailto:" in t
