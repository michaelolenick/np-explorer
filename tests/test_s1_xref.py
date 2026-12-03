"""People and holders named in S-1s: key folding, pages against the real tables (skipped when absent)."""
import pytest
from fastapi.testclient import TestClient

from app import db, s1_xref
from loader import s1_people


def test_person_key_folds_titles_suffixes_and_middle_names():
    assert s1_people.person_key("Dr. John Q. Smith, Jr.") == "john smith"
    assert s1_people.person_key("Jeffrey L. Schwartz") == "jeffrey schwartz"
    assert s1_people.person_key("Cher") == ""


def test_urls():
    assert s1_xref.person_url("john-smith-1") == "/ipos/person/john-smith-1"
    assert s1_xref.holder_url("Sequoia Capital") == "/ipos/holder/sequoia-capital"


def test_sections_find_management_and_stockholders():
    html = ("<html><body><p>Table of contents Management 41</p><h2>Management</h2><p>Directors and Executive Officers</p>"
            + "".join(f"<p>Person{i} Name, age {40 + i}, chief officer</p>" for i in range(6))
            + "<h2>Principal Stockholders</h2>" + "".join(f"<p>Holder {i} 1,{i}00,000 {i}.5%</p>" for i in range(6))
            + "</body></html>")
    m, p = s1_people.sections(html)
    assert "age 41" in m and "1,100,000" in p


def test_pages_with_real_data():
    db.pool.open(wait=True)
    with db.conn() as conn:
        t = conn.execute("SELECT to_regclass('s1_people') AS t").fetchone()["t"]
        row = conn.execute("SELECT cik, name_key FROM s1_people LIMIT 1").fetchone() if t else None
    if not row:
        pytest.skip("no S-1 people loaded")
    from app.main import app
    c = TestClient(app)
    d = s1_xref.for_company(row["cik"])
    assert d and d["people"]
    assert c.get(d["people"][0]["url"]).status_code == 200
