"""US school districts (k12 schema): Los Altos is present, found by the directory and the site search, with its cross-references."""
import pytest
from fastapi.testclient import TestClient

from app import db


@pytest.fixture(scope="module")
def c():
    db.pool.open(wait=True)
    with db.conn() as conn:
        if not conn.execute("SELECT to_regclass('k12.directory') AS t").fetchone()["t"]:
            pytest.skip("k12 not loaded")
    from app.main import app
    return TestClient(app)


def test_los_altos_is_a_district_page_found_by_the_directory_and_by_site_search(c):
    t = c.get("/districts?q=los+altos+school+district").text
    assert "Los Altos Elementary" in t and "/district/0622650" in t
    page = c.get("/district/0622650")
    assert page.status_code == 200 and "Los Altos Elementary" in page.text and "Santa Clara" in page.text
    assert "Money, fiscal year" in page.text
    assert "/district/0622650" in c.get("/search?q=los+altos+school+district").text


def test_district_directory_hub_state_list_and_bad_ids(c):
    assert 'href="/districts"' in c.get("/").text      # the front page grid (Research menu moved, owner 2026-12-17)
    assert c.get("/districts").status_code == 200
    assert c.get("/districts/CA").status_code == 200
    assert c.get("/district/abc").status_code == 404
    assert c.get("/district/9999999").status_code == 404
    assert c.get("/districts/ZZ").status_code == 404


def test_core_name_and_negative_codes():
    from app import districts
    assert districts.core("Los Altos Elementary") == "los altos"
    assert districts.core("Mountain View-Los Altos Union High") == "mountain view los altos"
    assert districts.clean(-2) is None and districts.clean(0) == 0 and districts.clean(5) == 5
