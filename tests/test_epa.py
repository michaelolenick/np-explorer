"""EPA ECHO environmental enforcement: loader conversions and pages against the real tables (skipped when absent)."""
import pytest
from fastapi.testclient import TestClient

from app import db
from loader import epa as le


def test_loader_conversions():
    assert le.conv("12", le.I) == 12 and le.conv("1,5", le.N) is None and le.conv("3.5", le.N) == 3.5
    assert str(le.conv("03/04/2024", le.D)) == "2024-03-04" and str(le.conv("2024-03-04", le.D)) == "2024-03-04"
    assert le.conv("", le.T) is None and le.conv("a\x00b", le.T) == "ab" and le.conv("x", le.D) is None
    assert le.norm("ACME, Inc.") == "acme inc"


def test_pages_with_real_data():
    db.pool.open(wait=True)
    with db.conn() as conn:
        if not conn.execute("SELECT to_regclass('epa.defendant_totals') AS t").fetchone()["t"]:
            pytest.skip("EPA not loaded")
        d = conn.execute("SELECT name_norm FROM epa.defendant_totals WHERE penalties IS NOT NULL ORDER BY penalties DESC LIMIT 1").fetchone()
        f = conn.execute("SELECT registry_id FROM epa.facilities WHERE total_penalties IS NOT NULL ORDER BY total_penalties DESC LIMIT 1").fetchone()
        c = conn.execute("SELECT activity_id FROM epa.cases WHERE penalty_assessed IS NOT NULL LIMIT 1").fetchone()
    from app.main import app
    t = TestClient(app)
    r = t.get("/epa")
    assert r.status_code == 200 and "Environmental enforcement" in r.text
    assert t.get("/epa/search?q=chevron").status_code == 200
    assert t.get("/epa/search?q=ab").status_code == 200
    assert t.get("/epa/cases?year=2020&state=TX").status_code == 200
    r = t.get(f"/epa/facility/{f['registry_id']}")
    assert r.status_code == 200 and "EPA record" in r.text
    assert t.get(f"/epa/case/{c['activity_id']}").status_code == 200
    r = t.get("/epa/company/" + d["name_norm"])
    assert r.status_code == 200 and "Cases" in r.text
    assert t.get("/epa/facility/abc").status_code == 404
    assert t.get("/epa/company/zzzz-no-such-company").status_code == 404
    assert t.get("/epa/case/zzzz-none").status_code == 404
