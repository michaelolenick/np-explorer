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
