"""UK marine accidents (MAIB): loader parsing and pages against the real tables (skipped when absent)."""
import pytest
from fastapi.testclient import TestClient

from app import db
from loader import maib as lm


def test_loader_types_and_values():
    assert lm.snake("Occurrence_Id") == "occurrence_id" and lm.typ("deaths_total") == "integer" and lm.typ("latitude") == "double precision"
    assert lm.val("deaths_total", "2") == 2 and lm.val("latitude", "53.6") == 53.6 and lm.val("year_built", "") is None
    assert str(lm.val("local_date_main_event", "2023-04-01")) == "2023-04-01" and lm.val("age", "x") is None


def test_pages_with_real_data():
    db.pool.open(wait=True)
    with db.conn() as conn:
        if not conn.execute("SELECT to_regclass('maib.occurrences') AS t").fetchone()["t"]:
            pytest.skip("MAIB not loaded")
        oid = conn.execute("SELECT occurrence_id FROM maib.occurrences LIMIT 1").fetchone()["occurrence_id"]
    from app.main import app
    c = TestClient(app)
    assert c.get("/maib").status_code == 200
    assert c.get("/maib/occurrences?year=2023&event=Contact").status_code == 200
    assert c.get("/maib/occurrences?q=capsized&page=2").status_code == 200
    assert c.get(f"/maib/occurrence/{oid}").status_code == 200
    assert c.get("/maib/occurrence/not-an-id").status_code == 404


def test_report_pages_with_real_data():
    db.pool.open(wait=True)
    with db.conn() as conn:
        if not conn.execute("SELECT to_regclass('maib.documents') AS t").fetchone()["t"]:
            pytest.skip("MAIB reports not loaded")
        row = conn.execute("SELECT slug FROM maib.documents WHERE slug IS NOT NULL LIMIT 1").fetchone()
    if not row:
        pytest.skip("no MAIB documents yet")
    from app.main import app
    c = TestClient(app)
    assert c.get("/maib/reports").status_code == 200
    assert c.get("/maib/reports?q=trawler&format=maib_report&year=2020&page=2").status_code == 200
    assert c.get(f"/maib/report/{row['slug']}").status_code == 200
    assert c.get("/maib/report/Not_A_Slug").status_code == 404
    assert c.get("/maib/entity/company/no-such-company").status_code == 404


def test_entities_index_menu_and_cross_links():
    db.pool.open(wait=True)
    with db.conn() as conn:
        if not conn.execute("SELECT to_regclass('maib.documents') AS t").fetchone()["t"]:
            pytest.skip("MAIB documents not loaded")
    from app.main import app
    c = TestClient(app)
    for kind in ("vessel", "company", "nonsense"):
        r = c.get(f"/maib/entities?kind={kind}")
        assert r.status_code == 200
    assert c.get("/maib/entities?kind=company&q=ferries").status_code == 200
    home = c.get("/about").text
    for href in ("/maib", "/maib/occurrences", "/maib/reports", "/maib/entities?kind=vessel", "/maib/entities?kind=company", "/maib#ports", "/maib#flags"):
        assert f'href="{href}"' in home, href
    hub = c.get("/maib").text
    assert 'id="ports"' in hub and 'id="flags"' in hub and "/maib/entities?kind=vessel" in hub
