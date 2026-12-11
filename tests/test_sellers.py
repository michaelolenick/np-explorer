"""Selling stockholders in SEC resale filings (owner, 2026-12-11): the parser on a small filing, and the pages."""
import pytest

from loader import sellers

DOC = """<html><body><p>SELLING STOCKHOLDERS</p>
<table>
<tr><td>Name of Selling Stockholder</td><td>Shares Beneficially Owned Before the Offering</td><td></td><td>Maximum Number of Shares Registered for Sale Hereby</td><td>Shares Beneficially Owned After the Offering</td><td></td></tr>
<tr><td></td><td>Number</td><td>%</td><td></td><td>Number</td><td>%</td></tr>
<tr><td>Andrew Yashchuk</td><td>223,223</td><td>*</td><td>223,223</td><td>&mdash;</td><td>*</td></tr>
<tr><td>Alpha Holdings LP (1)</td><td>13,392,857</td><td>1.94</td><td>%</td><td>13,392,857</td><td>&mdash;</td></tr>
<tr><td>Total</td><td>13,616,080</td><td></td><td>13,616,080</td><td></td><td></td></tr>
</table>
<p>(1) Jane Q. Roe, through Roe Capital Ltd as General Partner, has voting and investment control of the shares held by Alpha Holdings LP.</p>
</body></html>"""


def test_parse_rows_and_footnotes():
    rows = sellers.parse_doc(DOC.encode())
    by = {r["name_raw"]: r for r in rows}
    a = by["Andrew Yashchuk"]
    assert (a["before"], a["offered"], a["after"]) == (223223, 223223, None)
    b = by["Alpha Holdings LP"]
    assert b["refs"] == ["1"] and b["before"] == 13392857 and "Jane Q. Roe" in (b["footnote_text"] or "")
    assert "Total" not in by


def test_people_in_footnote():
    p = sellers.people_in("(9) SALINAS PLIEGO Ricardo Benjamin, through Andromeda Investment Company Ltd as General Partner, has voting and investment control of the shares.")
    assert any("Ricardo Benjamin" in n for n, _, _ in p)
    p = sellers.people_in("(10) Waqas Khatri, the ultimate control person of Alto Fund, has voting and investment control of the shares held by Alto Fund.")
    assert [n for n, _, _ in p] == ["Waqas Khatri"]
    assert sellers.people_in("The address of the fund is 22 Adelaide Street West.") == []


def test_kind_of_holder():
    assert sellers.kind_of_holder("Andrew Yashchuk") == "person"
    assert sellers.kind_of_holder("Alyeska Master Fund, L.P.") == "entity"
    assert sellers.kind_of_holder("ACP Ventures Manager LLC") == "entity"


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
        if conn.execute("SELECT to_regclass('sellers.holders') AS t").fetchone()["t"] is None:
            pytest.skip("sellers schema not loaded")
    for u in ("/sellers", "/sellers/search?q=zzzqqq", "/sellers/search?q=nakamoto"):
        r = client.get(u)
        assert r.status_code == 200, u
        assert "Selling stockholders" in r.text or "selling stockholders" in r.text.lower()
    assert client.get("/sellers/issuer/999999999").status_code == 404
    assert client.get("/sellers/holder?key=NO SUCH NAME ZZZ").status_code == 404
