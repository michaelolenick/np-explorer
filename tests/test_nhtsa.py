"""loader/nhtsa.py parsers and app/nhtsa.py pages."""
import datetime as dt

from loader import nhtsa as nh


def test_helpers():
    assert nh._d("20101118") == dt.date(2010, 11, 18) and nh._d("") is None and nh._d("20101340") is None
    assert nh._yr("2005") == 2005 and nh._yr("9999") is None and nh._i("1,200") == 1200 and nh._yn("Y") is True and nh._yn("") is None


def _row(n, **kw):
    r = [""] * n
    for k, v in kw.items():
        r[int(k[1:])] = v
    return r


def test_campaigns(tmp_path):
    p = tmp_path / "r.txt"
    base = dict(f1="10V394000", f2="THOMAS", f3="MINOTOUR", f4="2005", f6="BATTERY", f7="DAIMLER TRUCKS", f10="V", f11="14", f12="20101118", f15="20100902",
                f19="Cable defect", f20="Fire", f21="Reroute")
    rows = ["\t".join(_row(29, f0="1", **base)), "\t".join(_row(29, f0="2", **{**base, "f4": "2006"}))]
    p.write_text("\n".join(rows) + "\n")
    camps, veh = nh.campaigns_from([p])
    c = camps["10V394000"]
    assert c["units"] == 14 and c["years"] == {2005, 2006} and c["n"] == 2 and len(veh) == 2 and c["received"] == dt.date(2010, 9, 2)


def test_complaint_row():
    r = _row(51, f0="958241", f1="1", f2="Volvo Car USA, LLC", f3="VOLVO", f4="760", f5="1987", f6="N", f9="0", f10="1", f11="ENGINE:COOLING", f13="CA", f16="19950103")
    x = nh.complaint_row(r)
    assert x[0] == "958241" and x[4] == "VOLVO" and x[6] == 1987 and x[10] == 1 and x[11] == "ENGINE" and x[12] == "CA" and x[14] == dt.date(1995, 1, 3)
    assert nh.complaint_row([""] * 51) is None


def test_pages():
    from starlette.testclient import TestClient

    from app import db, main
    db.pool.open(wait=True)
    client = TestClient(main.app)
    for path in ("/nhtsa", "/nhtsa/recall/10V394000", "/nhtsa/investigation/PE10005", "/nhtsa/model/FORD/F-150", "/nhtsa?q=ford", "/nhtsa/manufacturer/ford%20motor"):
        assert client.get(path).status_code in (200, 404), path
    assert client.get("/nhtsa/recall/zz").status_code == 404
