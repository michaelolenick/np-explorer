"""Alaska's hand-downloaded files (loader/alaska.py, app/alaska.py)."""
import os

import pytest
from fastapi.testclient import TestClient

from loader import alaska as A
from loader.recalls import core


def test_owners_and_organizations():
    assert A.owners("BRENDA  SLATS; GREGORY  SLATS;") == ["BRENDA SLATS", "GREGORY SLATS"]
    assert A.owners("A AND A ROOFING CO, INC.") == ["A AND A ROOFING CO, INC."] and A.owners("") == []
    assert A.is_org(["COOGAN ALASKA LLC"]) and A.is_org(["HICKEL INVESTMENT COMPANY"]) and not A.is_org(["PAUL YATSIK"])


def test_a_license_links_only_to_the_one_business_with_its_name():
    m = A.matcher([("1", "Kodiak Outfitters, LLC", core("Kodiak Outfitters, LLC"), "Limited Liability Company"),
                   ("2", "Kodiak Outfitters", core("Kodiak Outfitters"), "Business Name Registration"),
                   ("3", "Arctic Air Inc.", core("Arctic Air Inc."), "Business Corporation"), ("4", "Arctic Air LLC", core("Arctic Air LLC"), "Limited Liability Company"),
                   ("5", "Paul Smith LLC", core("Paul Smith LLC"), "Limited Liability Company")])
    assert m(["KODIAK OUTFITTERS LLC"], core) == "1"
    assert m(["Kodiak Outfitters Inc"], core) == "1"          # the only company with the name
    assert m(["ARCTIC AIR, INC"], core) == "3" and m(["Arctic Air Company"], core) is None
    assert m(["Paul Smith"], core) is None                    # a person is not the company


def test_an_older_file_is_left_alone(tmp_path, monkeypatch):
    monkeypatch.setattr(A, "ROOT", tmp_path)
    monkeypatch.setattr(A, "INCOMING", tmp_path / "incoming")
    monkeypatch.setattr(A.rawarchive, "archive_file", lambda *a, **k: None)
    A.INCOMING.mkdir()
    new, held = A.INCOMING / A.CORPORATIONS, tmp_path / "ak.csv"
    held.write_text("held")
    new.write_text("new")
    os.utime(new, (1, 1))
    assert A.place(lambda m: None) == [] and held.read_text() == "held"
    os.utime(new, (4e9, 4e9))
    assert A.place(lambda m: None) == [A.CORPORATIONS] and held.read_text() == "new" and (tmp_path / "ak.csv.old").read_text() == "held"


def test_the_report_says_where_to_download():
    from loader import datasets
    rows = [d for d in datasets.DATASETS if d.name.startswith("Alaska")]
    assert len(rows) == 3 and all("https://www.commerce.alaska.gov/cbp/main/dbDownload/" in d.name and "Download" in d.name for d in rows)


def test_pages():
    from app import db
    from app.main import app
    try:
        db.pool.open(wait=True)
    except Exception:
        pytest.skip("no database")
    with db.conn() as conn:
        if conn.execute("SELECT to_regclass('alaska.licenses') AS t").fetchone()["t"] is None:
            pytest.skip("alaska not loaded")
        x = conn.execute("SELECT kind, num, name, entity_id FROM alaska.licenses WHERE entity_id IS NOT NULL AND is_org ORDER BY kind, num LIMIT 1").fetchone()
        p = conn.execute("SELECT num, street FROM alaska.licenses WHERE kind = 'professional' AND NOT is_org AND length(street) > 8 ORDER BY num LIMIT 1").fetchone()
    c = TestClient(app)
    r = c.get("/alaska-licenses")
    assert r.status_code == 200 and "Nursing" in r.text
    assert c.get("/alaska-licenses", params={"q": x["num"]}).status_code == 200
    r = c.get(f"/alaska-licenses/{x['kind']}/{x['num']}")
    assert r.status_code == 200 and f"/business/AK/{x['entity_id']}" in r.text
    assert f"/alaska-licenses/{x['kind']}/{x['num']}" in c.get(f"/business/AK/{x['entity_id']}").text
    assert p["street"] not in c.get(f"/alaska-licenses/professional/{p['num']}").text      # a person's street is not shown
    assert c.get("/alaska-licenses/business/none").status_code == 404 and c.get("/alaska-licenses/other/1").status_code == 404
