"""Utility and energy dockets (FERC eLibrary, state commissions): loader helpers and pages against the real tables (skipped when absent)."""
import pytest
from fastapi.testclient import TestClient

from app import db
from loader import ferc as lf
from loader import puc as lp


def test_loader_helpers():
    assert lf.base_docket("ER26-1-000") == "ER26-1" and lf.base_docket("CP27-37-003") == "CP27-37" and lf.base_docket("P-2197-000") == "P-2197" and lf.base_docket("P-2197") == "P-2197"
    assert lf.norm("PJM Interconnection, L.L.C.") == "pjm interconnection l l c"
    assert str(lf.pdate("12/01/2026")) == "2026-12-01" and lf.pdate("") is None and lf.pdate("x") is None
    assert lp.norm("Orlando Utilities Commission (26)") == "orlando utilities commission 26"
    assert str(lp.pdate("2025-12-29T00:00:00")) == "2025-12-29" and lp.pdate(None) is None
    assert str(lp._excel_date(43216)) == "2018-04-26"


def test_pages_with_real_data():
    db.pool.open(wait=True)
    with db.conn() as conn:
        if not conn.execute("SELECT to_regclass('ferc.parties') AS t").fetchone()["t"]:
            pytest.skip("FERC not loaded")
        d = conn.execute("SELECT base FROM ferc.dockets WHERE n_docs >= 3 LIMIT 1").fetchone()
        p = conn.execute("SELECT norm FROM ferc.parties ORDER BY n_docs DESC LIMIT 1").fetchone()
        u = conn.execute("SELECT state, docket FROM puc.dockets LIMIT 1").fetchone() if conn.execute("SELECT to_regclass('puc.dockets') AS t").fetchone()["t"] else None
    from app.main import app
    t = TestClient(app)
    r = t.get("/energy")
    assert r.status_code == 200 and "Utility and energy dockets" in r.text
    assert t.get("/energy/puc").status_code == 200
    assert t.get("/energy/search?q=electric").status_code == 200 and t.get("/energy/search?q=x").status_code == 200
    assert t.get(f"/energy/docket/{d['base']}").status_code == 200
    assert t.get("/energy/party/" + p["norm"]).status_code == 200
    assert t.get("/energy/docket/not-a-docket-xyz").status_code == 404 and t.get("/energy/party/zzz-none-zzz").status_code == 404
    if u:
        assert t.get(f"/energy/puc/{u['state'].lower()}").status_code == 200
        assert t.get(f"/energy/puc/{u['state'].lower()}/{u['docket']}").status_code == 200
    assert t.get("/energy/puc/zz").status_code == 404
