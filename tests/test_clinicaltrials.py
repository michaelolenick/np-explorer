"""loader/clinicaltrials.py parsers and app/clinicaltrials.py pages."""
import datetime as dt

from loader import clinicaltrials as ct

STUDY = {"protocolSection": {"identificationModule": {"nctId": "NCT04000165", "briefTitle": "A Dose-Finding Study", "organization": {"fullName": "NIH CC"}},
                             "statusModule": {"overallStatus": "COMPLETED", "completionDateStruct": {"date": "2021-06-21"}, "primaryCompletionDateStruct": {"date": "2021-06"}},
                             "sponsorCollaboratorsModule": {"leadSponsor": {"name": "National Institutes of Health Clinical Center (CC)", "class": "NIH"},
                                                            "collaborators": [{"name": "Agios Pharmaceuticals, Inc."}]},
                             "oversightModule": {"isFdaRegulatedDrug": True}, "conditionsModule": {"conditions": ["Sickle Cell Disease", "Anemia "]},
                             "designModule": {"studyType": "INTERVENTIONAL", "phases": ["PHASE1"], "enrollmentInfo": {"count": 20, "type": "ACTUAL"}},
                             "contactsLocationsModule": {"locations": [{"facility": "NIH", "city": "Bethesda", "state": "Maryland", "country": "United States"}]}},
         "hasResults": False}


def test_helpers():
    assert ct._d({"date": "2021-06"}) == dt.date(2021, 6, 1) and ct._d({"date": "2021-06-21"}) == dt.date(2021, 6, 21) and ct._d(None) is None and ct._d({"date": "x"}) is None
    assert ct.ckey("  Sickle  Cell Disease ") == "sickle cell disease" and ct.ckey("") is None


def test_study_rows():
    row, locs, keys = ct.study_rows(STUDY, dt.date(2026, 12, 17))
    assert row[0] == "NCT04000165" and row[3] == "COMPLETED" and row[12] == "PHASE1" and row[13] == 20 and row[-1] is True   # results overdue
    assert locs == [("NCT04000165", "NIH", "Bethesda", "Maryland", "United States")] and keys == ["anemia", "sickle cell disease"]
    STUDY["hasResults"] = True
    assert ct.study_rows(STUDY, dt.date(2026, 12, 17))[0][-1] is False
    assert ct.study_rows({"protocolSection": {}}) is None


def test_pages():
    from starlette.testclient import TestClient

    from app import db, main
    db.pool.open(wait=True)
    client = TestClient(main.app)
    for path in ("/trials", "/trials/study/NCT04000165", "/trials?q=pfizer", "/trials?q=NCT04000165", "/trials/condition/asthma"):
        assert client.get(path).status_code in (200, 404), path
    assert client.get("/trials/study/zz").status_code == 404
