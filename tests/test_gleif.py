"""GLEIF legal entities and parents: pages against the real tables (skipped when absent)."""
import pytest
from fastapi.testclient import TestClient

from app import db


def test_pages_with_real_data():
    db.pool.open(wait=True)
    with db.conn() as conn:
        if not conn.execute("SELECT to_regclass('gleif.parents') AS t").fetchone()["t"]:
            pytest.skip("GLEIF not loaded")
        r = conn.execute("""SELECT p.ultimate_parent AS lei FROM gleif.parents p WHERE p.ultimate_parent IS NOT NULL GROUP BY 1 ORDER BY count(*) DESC LIMIT 1""").fetchone()
        c = conn.execute("SELECT child FROM gleif.parents WHERE direct_parent IS NOT NULL LIMIT 1").fetchone()
    from app.main import app
    t = TestClient(app)
    assert t.get("/gleif").status_code == 200
    assert t.get("/gleif/search?q=chevron&country=US").status_code == 200 and t.get("/gleif/search?q=ab").status_code == 200
    assert t.get(f"/gleif/lei/{r['lei']}").status_code == 200 and t.get(f"/gleif/lei/{c['child']}").status_code == 200
    assert t.get("/gleif/lei/short").status_code == 404 and t.get("/gleif/lei/ZZZZZZZZZZZZZZZZZZZZ").status_code == 404
