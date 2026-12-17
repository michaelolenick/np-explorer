"""loader/fdadevice.py parsers and app/fdadevice.py pages."""
import datetime as dt

from loader import fdadevice as fd


def test_helpers():
    assert fd._d("2026-12-01") == dt.date(2026, 12, 1) and fd._d("20261030") == dt.date(2026, 10, 30) and fd._d("") is None and fd._d("2026-13-40") is None
    assert fd._k("k101863") == "K101863" and fd._k("DEN170001") == "DEN170001" and fd._k("zz") is None
    assert fd._yn("Y") is True and fd._yn("N") is False and fd._yn("") is None and fd._state("N/A") is None and fd._state("ga") == "GA"


def test_rows():
    r = {"k_number": "K101863", "applicant": "Sebia", "decision_date": "2011-11-07", "date_received": "2010-07-02", "decision_code": "SESE", "state": "GA",
         "product_code": "JJY", "device_name": "IT/IF CONTROL", "openfda": {"device_class": "1", "regulation_number": "862.1660"}}
    c = fd.clearance_row(r)
    assert c[0] == "K101863" and c[6] == "GA" and c[-1] == 493 and c[-3] == "1"
    assert fd.clearance_row({"k_number": ""}) is None
    row, ks = fd.recall_row({"product_res_number": "Z-0665-2027", "event_date_initiated": "2026-11-13", "recalling_firm": "Bolt Medical, Inc.",
                             "k_numbers": ["K250225", "bad"], "product_code": "PPN", "state": "CA"})
    assert row[0] == "Z-0665-2027" and ks == ["K250225"] and row[9] == "CA"
    assert fd.recall_row({"product_res_number": ""}) is None
    e = fd.enforcement_row({"recall_number": "Z-0593-2027", "classification": "Class II", "state": "N/A", "recall_initiation_date": "20261030"})
    assert e[0] == "Z-0593-2027" and e[3] == "Class II" and e[6] is None and e[13] == dt.date(2026, 10, 30)


def test_stream(tmp_path):
    p = tmp_path / "x.json"
    p.write_text('{\n  "meta": {},\n  "results": [\n    {\n      "a": 1,\n      "b": [\n        "x"\n      ]\n    },\n    {\n      "a": 2\n    }\n  ]\n}\n')
    assert [r["a"] for r in fd.stream(p)] == [1, 2]


def test_pages():
    from starlette.testclient import TestClient

    from app import db, main
    db.pool.open(wait=True)
    client = TestClient(main.app)
    for path in ("/devices", "/devices/clearance/K101863", "/devices/recall/Z-0665-2027", "/devices/code/LLZ", "/devices?q=medtronic", "/devices?q=K101863"):
        r = client.get(path)
        assert r.status_code in (200, 404), path
    assert client.get("/devices/clearance/zz").status_code == 404
    assert client.get("/devices/recall/zz").status_code == 404
