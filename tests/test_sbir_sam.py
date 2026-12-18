"""loader/sbir.py and loader/sam.py parsers, app/sbir.py and app/sam.py pages."""
import datetime as dt

from loader import sam, sbir


def test_sbir_helpers():
    assert sbir._state("Massachusetts") == "MA" and sbir._state("tx") == "TX" and sbir._state("") is None
    assert sbir._amount("171,433") == 171433.0 and sbir._amount("189993.0000") == 189993.0
    assert sbir._uei("mq6xfpdhmsr3") == "MQ6XFPDHMSR3" and sbir._uei("123") is None
    assert sbir._d("2024-05-07") == dt.date(2024, 5, 7) and sbir._d("05/07/2024") == dt.date(2024, 5, 7)


def test_sbir_rows(tmp_path):
    f = tmp_path / "a.csv"
    f.write_text('﻿Company,"Award Title",Agency,Branch,Phase,Program,"Agency Tracking Number",Contract,"Proposal Award Date","Contract End Date","Solicitation Number","Solicitation Year","Topic Code","Award Year","Award Amount",UEI,Duns,"HUBZone Owned","Socially and Economically Disadvantaged","Woman Owned","Number Employees","Company Website",Address1,City,State,Zip,"Contact Name","Contact Email"\n'
                 '"ACME ROBOTICS, INC","Robot arm","Department of Defense","Air Force","Phase I",SBIR,123,FA1,2024-05-01,2025-01-01,24.1,2024,AF1,2024,"150,000",ABCDEFGHIJK1,,N,N,Y,5,acme.com,"1 Main St",Boston,Massachusetts,02110-1234,"Jane Doe","jane@example.com"\n')
    r = list(sbir.rows(f))
    assert len(r) == 1
    row = r[0]
    assert row[1] == "ACME ROBOTICS, INC" and row[4] == "Department of Defense" and row[5] == "Air Force" and row[15] == 2024 and row[16] == 150000.0
    assert row[17] == "ABCDEFGHIJK1" and row[26] == "MA" and row[27] == "02110"
    assert "jane" not in repr(row).lower() and "Doe" not in repr(row)


def test_sam_rows(tmp_path):
    line = ("C111ATT311C8|||53YC5||A|Z2|20260427|20270427|20260429|20260429|K & K CONSTRUCTION SUPPLY INC||||11400 WHITE ROCK RD||RANCHO CORDOVA|CA|95742|6600|USA|06| |20060525|1231|"
            "www.kk.com|2L|NV|USA|0005|2X~XS~8W~A2~HQ|444110|0017|332312Y~423310Y|0006|3940~5510|Y|" + "|" * 120)
    f = tmp_path / "x.dat"
    f.write_text("BOF PUBLIC V2 00000000 20261206 0000001 0000000\n" + line + "\nEOF PUBLIC V2 00000000 20261206 0000001 0000000\n")
    r = list(sam.rows(f))
    assert len(r) == 1
    assert r[0][0] == "C111ATT311C8" and r[0][1] == "53YC5" and r[0][2] == "A" and r[0][8] == "K & K CONSTRUCTION SUPPLY INC" and r[0][13] == "CA"
    assert sam.BUSINESS["8W"].startswith("Woman")


def test_pages():
    from starlette.testclient import TestClient

    from app import db, main
    db.pool.open(wait=True)
    client = TestClient(main.app)
    for path in ("/sbir", "/sbir?q=physical", "/sbir?state=MA&agency=&q=", "/sbir?year=2022", "/sbir/firm/RMG1AZ1ZH8Q7", "/federal-contractors", "/federal-contractors?q=lockheed",
                 "/federal-contractors?state=NC&all=1", "/federal-contractors/C111ATT311C8", "/boards/sbir-biggest-firms", "/boards/sam-biggest-registrants"):
        assert client.get(path).status_code in (200, 404), path
    assert client.get("/sbir/award/zzz").status_code == 404
    assert client.get("/federal-contractors/notauei").status_code == 404
