"""loader/cms.py parsers and app/cms.py pages."""
import datetime as dt

from loader import cms


def test_helpers():
    assert cms._ccn("15009") == "015009" and cms._ccn("") is None and cms._ccn("ab") is None
    assert cms._date("2023-03-02") == dt.date(2023, 3, 2) and cms._date("since 01/25/2012") == dt.date(2012, 1, 25) and cms._date("07/01/2022") == dt.date(2022, 7, 1)
    assert cms._date("") is None and cms._i("1,234") == 1234 and cms._n("5%") == 5 and cms._n("x") is None
    assert cms._yn("Y") is True and cms._yn("N") is False and cms._yn("") is None


def test_rows():
    r = {"CMS Certification Number (CCN)": "015009", "Provider Name": "BURNS NURSING HOME, INC.", "State": "AL", "Number of Certified Beds": "57",
         "Overall Rating": "2", "Total Amount of Fines in Dollars": "1500", "Latitude": "34.5"}
    row = cms.nh_provider_row(r)
    assert row[0] == "015009" and row[4] == "AL" and row[9] == 57 and row[20] == 2 and row[30] == 1500 and row[35] == 34.5
    o = cms.owner_nh_row({"CMS Certification Number (CCN)": "015009", "Owner Name": "DEARMAN, CAMERON", "Owner Type": "Individual",
                          "Role played by Owner or Manager in Facility": "5% OR GREATER DIRECT OWNERSHIP INTEREST", "Ownership Percentage": "5%", "Association Date": "since 01/25/2012"})
    assert o[0] == "015009" and o[1] == "person" and o[5] == 5 and o[7] == dt.date(2012, 1, 25)
    assert cms.owner_nh_row({"CMS Certification Number (CCN)": "015009", "Owner Name": ""}) is None
    d = cms.deficiency_row({"CMS Certification Number (CCN)": "015009", "Survey Date": "2023-03-02", "Deficiency Tag Number": "0656", "Scope Severity Code": "J", "Standard Deficiency": "Y"})
    assert d[0] == "015009" and d[4] == "0656" and d[6] == "J" and d[10] is True


def test_pages():
    from starlette.testclient import TestClient

    from app import db, main
    db.pool.open(wait=True)
    client = TestClient(main.app)
    for path in ("/care", "/care/nursing-homes/015009", "/care/hospitals/010001", "/care?q=health&state=AL"):
        r = client.get(path)
        assert r.status_code in (200, 404), path
    assert client.get("/care/nursing-homes/zz").status_code == 404
