"""loader/orangebook.py parsers and app/orangebook.py pages."""
import datetime as dt

from loader import orangebook as ob


def test_helpers():
    assert ob._d("Aug 24, 2026") == dt.date(2026, 8, 24) and ob._d("Approved Prior to Jan 1, 1982") is None and ob._d("") is None
    assert ob._yn("Yes") is True and ob._yn("N") is False and ob._yn("") is None
    assert ob.exclusivity_label("NCE") == "New chemical entity (5 years)" and ob.exclusivity_label("ODE-123") and ob.exclusivity_label("I-800") and ob.exclusivity_label("ZZ") is None


def test_rows():
    p = ob.product_row({"Ingredient": "BUDESONIDE", "DF;Route": "AEROSOL, FOAM;RECTAL", "Trade_Name": "UCERIS", "Applicant": "SALIX", "Strength": "2MG", "Appl_Type": "N",
                        "Appl_No": "205613", "Product_No": "001", "Approval_Date": "Oct 7, 2014", "RLD": "Yes", "RS": "No", "Type": "RX",
                        "Applicant_Full_Name": "SALIX PHARMACEUTICALS INC"})
    assert p[:3] == ("N", "205613", "001") and p[4] == "AEROSOL, FOAM" and p[5] == "RECTAL" and p[12] == dt.date(2014, 10, 7) and p[14] is True
    old = ob.product_row({"Appl_Type": "A", "Appl_No": "1", "Product_No": "1", "Approval_Date": "Approved Prior to Jan 1, 1982"})
    assert old[12] is None and old[13] is True
    t = ob.patent_row({"Appl_Type": "N", "Appl_No": "018613", "Product_No": "001", "Patent_No": "7560445", "Patent_Expire_Date_Text": "Feb 1, 2027", "Drug_Substance_Flag": "Y"})
    assert t[3] == "7560445" and t[4] == dt.date(2027, 2, 1) and t[5] is True and ob.patent_row({"Appl_Type": "N"}) is None
    e = ob.exclusivity_row({"Appl_Type": "N", "Appl_No": "017031", "Product_No": "001", "Exclusivity_Code": "RTO", "Exclusivity_Date": "Jul 13, 2026"})
    assert e[3] == "RTO" and e[4] == dt.date(2026, 7, 13)


def test_pages():
    from starlette.testclient import TestClient

    from app import db, main
    db.pool.open(wait=True)
    client = TestClient(main.app)
    for path in ("/orangebook", "/orangebook/application/N-205613", "/orangebook/patent/7560445", "/orangebook?q=budesonide", "/orangebook?q=7560445"):
        assert client.get(path).status_code in (200, 404), path
    assert client.get("/orangebook/application/zz").status_code == 404
