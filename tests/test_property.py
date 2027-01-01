"""Property records and LLC unmasking (owner, 2026-12-10): deterministic helpers and the pages."""
import pytest

from loader.property_common import addr_norm, kind_of, norm
from loader.property_cluster import DSU


def test_norm_and_kind():
    assert norm("Acme Data  Center, L.L.C.") == "ACME DATA CENTER L L C"
    assert kind_of("ACME DATA CENTER LLC") == "llc" and kind_of("Amazon Data Services Inc") == "corp"
    assert kind_of("SMITH JOHN A") == "person_or_other" and kind_of("CITY OF MESA") == "gov"
    assert norm("A & B Holdings LLC") == "A AND B HOLDINGS LLC"


def test_addr_norm_is_deterministic():
    assert addr_norm("4201 North 24th Street, Suite 240", "Phoenix AZ 85016-1234") == addr_norm("4201 N 24TH ST STE 240", "PHOENIX", "AZ", "85016")


def test_dsu_clusters_connected_names():
    d = DSU()
    d.union("A", "B"); d.union("B", "C"); d.union("X", "Y")
    assert d.find("C") == d.find("A") and d.find("X") != d.find("A")


@pytest.fixture(scope="module")
def client():
    pytest.importorskip("psycopg")
    from fastapi.testclient import TestClient
    from app import db
    from app.main import app
    try:
        db.pool.open(wait=True)
    except Exception:
        pytest.skip("no database")
    return TestClient(app)


def test_pages(client):
    from app import db
    with db.conn() as conn:
        if conn.execute("SELECT to_regclass('property.deals') AS t").fetchone()["t"] is None:
            pytest.skip("property schema not loaded")
    for u in ("/property", "/property/buyers", "/property/networks"):
        r = client.get(u)
        assert r.status_code == 200, u
        assert "Property records" in r.text
    assert client.get("/property/network/zzzz").status_code == 404
    assert client.get("/property/llc/NO SUCH NAME ZZZ LLC").status_code == 404


def test_the_hub_reads_the_stored_entity_count():
    from app import db, property as P, record_count
    with db.conn() as conn:
        row = conn.execute("SELECT rows FROM site_counts WHERE key = 'property_entities'").fetchone()
        plan = " ".join(r["QUERY PLAN"] for r in conn.execute("""EXPLAIN (ANALYZE) SELECT coalesce((SELECT rows FROM site_counts WHERE key = 'property_entities'),
            (SELECT count(*) FROM property.entities)) AS n""").fetchall())
    assert row and row["rows"] > 7_000_000 and "never executed" in plan
    assert record_count.EXACT["property_entities"] == "property.entities"
    P._overview.cache_clear() if hasattr(P._overview, "cache_clear") else None
    assert P._overview()[0]["entities"] == row["rows"]
