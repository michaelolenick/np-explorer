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
    assert 'href="/maib"' in c.get("/").text      # the front page grid (Research menu moved, owner 2026-12-17)
    for href in ("/maib/occurrences", "/maib/reports", "/maib/entities?kind=vessel", "/maib/entities?kind=company"):
        assert f'href="{href}"' in c.get("/maib").text, href
    hub = c.get("/maib").text
    assert 'id="ports"' in hub and 'id="flags"' in hub and "/maib/entities?kind=vessel" in hub


def test_reasons_pages_menu_and_report_links():
    db.pool.open(wait=True)
    with db.conn() as conn:
        if not conn.execute("SELECT to_regclass('maib.document_reasons') AS t").fetchone()["t"]:
            pytest.skip("MAIB reasons not built")
        row = conn.execute("""SELECT d.slug, r.reason FROM maib.document_reasons r JOIN maib.documents d USING (link)
                              WHERE d.slug IS NOT NULL AND r.basis = 'conclusions' LIMIT 1""").fetchone()
    if not row:
        pytest.skip("no reasons")
    from app.main import app
    c = TestClient(app)
    hub = c.get("/maib/reasons")
    assert hub.status_code == 200 and f"/maib/reason/{row['reason']}" in hub.text
    page = c.get(f"/maib/reason/{row['reason']}")
    assert page.status_code == 200 and f"/maib/report/{row['slug']}" in page.text
    assert c.get(f"/maib/reason/{row['reason']}?basis=conclusions&page=2").status_code == 200
    assert c.get("/maib/reason/not-a-reason").status_code == 404
    assert c.get("/maib/reason/Bad_Slug").status_code == 404
    rep = c.get(f"/maib/report/{row['slug']}").text
    assert f"/maib/reason/{row['reason']}" in rep
    flt = c.get(f"/maib/reports?reason={row['reason']}")
    assert flt.status_code == 200 and f"/maib/report/{row['slug']}" in flt.text
    assert c.get("/maib/reports?reason=bogus").status_code == 200
    assert c.get("/maib/reasons").status_code == 200


def test_entity_pages_render():
    db.pool.open(wait=True)
    with db.conn() as conn:
        if not conn.execute("SELECT to_regclass('maib.entities') AS t").fetchone()["t"]:
            pytest.skip("no MAIB entities")
        row = conn.execute("SELECT kind, name_key FROM maib.entities WHERE name_key IS NOT NULL LIMIT 1").fetchone()
    if not row:
        pytest.skip("no MAIB entities")
    from urllib.parse import quote
    from app.main import app
    key = quote(row["name_key"], safe="")
    r = TestClient(app).get(f"/maib/entity/{row['kind']}/{key}")
    assert r.status_code == 200 and "<h1>" in r.text and "MAIB" in r.text
