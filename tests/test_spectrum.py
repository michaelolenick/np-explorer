"""loader/fcculs.py parsers and app/spectrum.py pages."""
import datetime as dt

from loader import fcculs as fc


def test_helpers():
    assert fc._d("08/11/1986") == dt.date(1986, 8, 11) and fc._d("") is None and fc._d("13/45/2000") is None


def test_read_group(tmp_path, monkeypatch):
    d = tmp_path / "LMbcast"
    d.mkdir()
    (d / "HD.dat").write_text("HD|1|0000462719||WSM752|A|LP|08/11/1986|04/01/2030|||\nHD|2|||KA1|A|LP|03/13/1964|||\nHD|3|||KA2|A|LP|03/13/1964|||\n", encoding="latin-1")
    org = "EN|1|||WSM752|L|L00001253|Bowling Green State University||||||||245 Troup Street|Bowling Green|OH|43402|||000|0002914638|C||||||"
    person = "EN|2|||KA1|L|L00001254|SMITH, JOHN|JOHN||SMITH||||1 Main St|Dayton|OH|45402|||000|0001111111|I||||||"
    contact = "EN|3|||KA2|CL|L00001255|Someone Else||||||||1 Main St|Dayton|OH|45402|||000|0001111112|C||||||"
    (d / "EN.dat").write_text("\n".join([org, person, contact]) + "\n", encoding="latin-1")
    monkeypatch.setattr(fc, "RAW", tmp_path)
    rows = list(fc.read_group("LMbcast"))
    assert len(rows) == 1
    r = rows[0]
    assert r[0] == 1 and r[1] == "WSM752" and r[4] == "A" and r[8] == "Bowling Green State University" and r[10] == "0002914638" and r[11] == "0002914638" and r[13] == "OH"


def test_pages():
    from starlette.testclient import TestClient

    from app import db, main
    db.pool.open(wait=True)
    client = TestClient(main.app)
    for path in ("/spectrum", "/spectrum?q=verizon", "/spectrum?state=NC", "/spectrum/license/1100664", "/spectrum/licensee/0002914638"):
        assert client.get(path).status_code in (200, 404), path
    assert client.get("/spectrum/license/abc").status_code == 404
