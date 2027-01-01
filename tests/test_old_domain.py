"""Addresses: junk on the end of a path, and the old name gone from the whole repo."""
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import db


def _client():
    from app.main import app
    return TestClient(app, follow_redirects=False)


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


def test_the_old_name_is_nowhere_in_the_repo():
    """Owner, 2027-01-01: the placeholder name this site started under must never turn up again, in any spelling."""
    root = Path(__file__).resolve().parent.parent
    r = subprocess.run(["git", "grep", "-liE", "strategy" + "[ _-]?" + "studio"], cwd=root, capture_output=True, text=True)
    assert r.returncode == 1 and r.stdout == "", r.stdout
