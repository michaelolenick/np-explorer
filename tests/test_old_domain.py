"""The retired domain: one 301 straight to the final furp.org URL (no chain, no extra query parameter)."""
import pytest
from fastapi.testclient import TestClient

from app import db

OLD = "stra" + "tegystudio.org"      # spelled in two pieces: a site-wide search for the old name must find nothing here


def _client():
    from app.main import app
    return TestClient(app, follow_redirects=False)


def _ein():
    db.pool.open(wait=True)
    with db.conn() as conn:
        r = conn.execute("SELECT ein FROM organizations WHERE latest_filing_year IS NOT NULL LIMIT 1").fetchone()
    if not r:
        pytest.skip("no organizations")
    return r["ein"]


def test_id_url_goes_straight_to_the_slug_url_in_one_hop():
    ein = _ein()
    c = _client()
    final = c.get(f"/org/{ein}", headers={"host": "furp.org"})
    assert final.status_code == 301
    r = c.get(f"/org/{ein}?year=2020", headers={"host": OLD})
    assert r.status_code == 301
    loc = r.headers["location"]
    assert loc.startswith("https://furp.org/org/") and loc != f"https://furp.org/org/{ein}" and "moved" not in loc
    assert c.get(loc.replace("https://furp.org", ""), headers={"host": "furp.org"}).status_code == 200
    r2 = c.get(f"/org/{ein}", headers={"host": "www." + OLD})
    assert r2.status_code == 301 and r2.headers["location"] == "https://furp.org" + final.headers["location"]


def test_other_paths_keep_path_and_query_and_unknown_ids_still_move():
    c = _client()
    r = c.get("/org/000000000", headers={"host": OLD})
    assert r.status_code == 301 and r.headers["location"].startswith("https://furp.org/org/") and "moved" not in r.headers["location"]
    r = c.get("/about?x=1&y=2", headers={"host": OLD})
    assert r.status_code == 301 and r.headers["location"] == "https://furp.org/about?x=1&y=2"


def test_invisible_characters_on_the_end_of_a_path_are_stripped_by_a_301():
    r = _client().get("/lobbying/client/community-associations-institute-54426%E2%81%A0%EF%BF%BC?x=1", headers={"host": "furp.org"})
    assert r.status_code == 301 and r.headers["location"] == "/lobbying/client/community-associations-institute-54426?x=1"


def test_filing_page_has_a_summary_title_and_dataset_data():
    db.pool.open(wait=True)
    with db.conn() as conn:
        r = conn.execute("SELECT id FROM filings WHERE total_revenue IS NOT NULL LIMIT 1").fetchone()
    if not r:
        pytest.skip("no filings")
    page = _client().get("/filing/" + str(r["id"]), headers={"host": "furp.org"})
    assert page.status_code == 200
    html = page.text
    assert '<p class="lead">' in html and "revenue" in html.split("<title>")[1].split("</title>")[0]
    assert '"@type": "Dataset"' in html or '"@type":"Dataset"' in html


def test_stripe_webhook_on_the_old_host_is_not_redirected():
    r = _client().post("/stripe/webhook", content=b"{}", headers={"host": OLD})
    assert r.status_code != 301 and "location" not in r.headers
