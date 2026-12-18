"""loader/usasub.py parsing and app/usasub.py pages."""
import io

from loader import usasub as u


def test_rkey():
    assert u.rkey_of("abc123def456", "x", "TX") == "ABC123DEF456"
    k = u.rkey_of(None, "acme", "TX")
    assert k.startswith("n:") and k == u.rkey_of(None, "acme", "TX") and k != u.rkey_of(None, "acme", "OH")
    assert u.rkey_of(None, None, None) is None


def test_rows_of():
    head = "prime_award_unique_key,prime_award_amount,prime_award_base_action_date_fiscal_year,prime_award_awarding_agency_name,prime_awardee_uei,prime_awardee_name,subaward_type,subaward_number,subaward_amount,subaward_action_date,subaward_action_date_fiscal_year,subawardee_uei,subawardee_name,subawardee_state_code,subawardee_zip_code,subawardee_business_types,usaspending_permalink,subawardee_highly_compensated_officer_1_name"
    row = 'CONT_AWD_1,1000000.00,2026,Department of Defense,PRIME1234567,PRIME INC,sub-contract,S1,250000.50,2026-11-03,2027,SUBUEI123456,"ACME, LLC",TX,75001-1234,FOR PROFIT ORGANIZATION,https://www.usaspending.gov/award/x,Jane Doe'
    out = list(u.rows_of(io.BytesIO((head + "\n" + row + "\n").encode()), "contract"))
    assert len(out) == 1
    r = out[0]
    assert r[1] == "contract" and r[11] == 250000.5 and r[14] == "SUBUEI123456" and r[20] == "TX" and r[21] == "75001" and r[26] == "SUBUEI123456"
    assert "Jane Doe" not in repr(r)


def test_pages():
    from starlette.testclient import TestClient

    from app import db, main
    db.pool.open(wait=True)
    client = TestClient(main.app)
    for path in ("/federal-spending/subawards", "/federal-spending/subawards?q=university", "/federal-spending/subawards?state=TX",
                 "/federal-spending/subawards/recipient/NOSUCHKEY1", "/federal-spending/subawards/prime/NOSUCHKEY1"):
        assert client.get(path).status_code in (200, 404), path
    assert client.get("/federal-spending/subawards/recipient/a b").status_code == 404
