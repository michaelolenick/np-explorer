"""SEC companies, insiders and donors through the one MCP server (owner, 2026-12-25): the Nakamoto Inc. chain could not be rebuilt."""
import json

import pytest

from app import ask, mcp, politics, public_api, sec_search, suppress
from loader import sec_filers

NAKA = "1946573"
USER = {"id": 0}


@pytest.fixture(autouse=True, scope="module")
def pool():
    from app import db
    try:
        db.pool.open()
    except Exception:  # noqa: BLE001 - already open
        pass


def _run(tool, **args):
    return mcp._RUN[tool](args, USER)


@pytest.mark.parametrize("q", ["Nakamoto", "Nakamoto Inc", "Nakamoto Inc.", "KindlyMD", "Kindly MD, Inc.", "NAKA", "$NAKA", NAKA])
@pytest.mark.parametrize("tool", ["search", "search_dataset"])
def test_a_company_is_found_by_name_former_name_ticker_and_cik(q, tool):
    got = _run("search", query=q)["sec"] if tool == "search" else _run("search_dataset", dataset="insider-trades", query=q)["results"]
    c = got["companies"][0]
    assert c["cik"] == NAKA and c["url"].endswith(f"/corporate/company/nakamoto-inc-{NAKA}") and "NAKA" in c["tickers"]
    names = {i["name"] for i in c["insiders"]}
    assert {"Bailey David F", "Evans Tyler Matthew"} <= names and all("/corporate/insider/" in i["url"] for i in c["insiders"])
    assert c["filings"] and all(f["original_url"].startswith("https://www.sec.gov/Archives/") for f in c["filings"] + c["latest_insider_filings"])


@pytest.mark.parametrize("q, name", [("Goldman Sachs", "GOLDMAN SACHS GROUP INC"), ("Apple", "Apple Inc."), ("Tesla", "Tesla, Inc."), ("F", "FORD MOTOR CO")])
def test_the_main_company_comes_first(q, name):
    assert sec_search.companies(q, 5)[0]["name"] == name


def test_type_sec_gives_only_sec_results():
    got = _run("search", query="Nakamoto", type="sec")
    assert got["sec"]["companies"][0]["cik"] == NAKA and not got.get("people") and not got.get("organizations")


@pytest.mark.parametrize("q", ["David Bailey", "Bailey David F", "bailey, david"])
def test_an_insider_is_found_by_name_in_any_order(q):
    got = _run("search_dataset", dataset="insider-trades", query=q)["results"]["insiders"]
    assert any(i["key"] == "1843661" for i in got)


def test_list_datasets_says_insider_trades_is_searchable():
    d = next(x for x in public_api.datasets() if x["id"] == "insider-trades")
    assert d["searchable"] is True
    assert "insider-trades" in next(t for t in mcp.TOOLS if t["name"] == "search_dataset")["inputSchema"]["properties"]["dataset"]["enum"]


def test_get_entity_gives_the_company_and_the_insider():
    c = _run("get_entity", kind="sec", key=NAKA)
    assert c["insiders"] and c["filings"] and "cross_links" in c and c["selling_stockholders_url"].endswith("/sellers/issuer/" + NAKA)
    i = _run("get_entity", kind="sec_insider", key="1843661")
    assert any(x["company"] == "Nakamoto Inc." for x in i["companies"]) and i["filings"]
    assert any(d["employer"] in ("BTC", "NAKAMOTO", "BTC INC") for d in i["same_name_donors"])      # the tie to the donor's committee


def test_the_company_page_shows_former_name_and_filings():
    from starlette.testclient import TestClient
    from app import main
    r = TestClient(main.app).get(f"/corporate/company/nakamoto-inc-{NAKA}")
    assert r.status_code == 200 and "Kindly MD, Inc. (until" in r.text and "Latest SEC filings" in r.text and "Insiders" in r.text


# --- donors: any donor, by the key search gives, the URL or the name --------------------------------------------------

DONOR = "78749:andrew yashchuk"


@pytest.mark.parametrize("key", [DONOR, "78749/andrew-yashchuk", "https://furp.org/politics/donor/78749/andrew-yashchuk", "78749|andrew yashchuk",
                                 "Andrew Yashchuk", "Yashchuk, Andrew", "YASHCHUK, ANDREW"])
def test_a_donor_is_found_by_key_url_or_name_with_every_contribution(key):
    d = _run("get_entity", kind="fec_donor", key=key)
    assert d["key"] == DONOR and d["url"].endswith("/politics/donor/78749/andrew-yashchuk")
    assert len(d["contributions"]) >= 6 and {"date", "committee", "amount", "original_url"} <= set(d["contributions"][0])
    assert any(s["company_cik"] == NAKA for s in d["same_name_selling_stockholder"])


def test_a_zip_code_alone_is_refused_with_the_right_key_format():
    with pytest.raises(mcp.Refused, match="ZIP:name"):
        _run("get_entity", kind="fec_donor", key="78749")


@pytest.mark.parametrize("q", ["Yashchuk", "Andrew Yashchuk", "yashchuk, andrew"])
def test_donor_search_takes_a_surname_and_gives_the_key(q):
    got = _run("search_dataset", dataset="politics", query=q)["results"]["donors"]
    assert DONOR in {d["key"] for d in got}


def test_every_donor_in_a_search_opens_by_its_key():
    for q in ("Bloomberg", "John Smith", "O'Brien"):
        got = public_api.dataset_search("politics", q, 5)["results"]["donors"]
        assert got, q
        for d in got[:3]:
            assert sec_search.donors(d["key"]), d["key"]


def test_a_suppressed_donor_stays_hidden_everywhere(monkeypatch):
    monkeypatch.setattr(suppress, "norms", lambda: {"andrew yashchuk"})
    assert politics.search_donors("Andrew Yashchuk") == [] and sec_search.donors(DONOR) == [] and sec_search.sellers("Andrew Yashchuk") == []
    assert not any(d["name_norm"] == "andrew yashchuk" for d in politics.search_donors("Yashchuk"))
    with pytest.raises(mcp.Refused):
        _run("get_entity", kind="fec_donor", key=DONOR)


# --- ask -------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("q", ["Who are the officers, directors and insiders of Nakamoto Inc in SEC filings?", "Who are the insiders of Nakamoto Inc?",
                               "who are the directors and officers of KindlyMD", "List the insiders at NAKA", "Nakamoto Inc insiders",
                               "Who are the officers of Nakamoto Inc. according to the SEC?"])
def test_ask_reads_officer_and_insider_questions_without_a_model(q, monkeypatch):
    monkeypatch.setattr(ask, "translate_post", lambda *a, **k: pytest.fail("no model needed"))
    monkeypatch.setattr(ask, "post", lambda *a, **k: pytest.fail("no model needed"))
    monkeypatch.setattr(mcp.store, "over", lambda *a, **k: False)
    got = mcp._plain_question({"question": q}, USER)
    assert got["company"]["cik"] == NAKA and {"Bailey David F"} <= {r["name"] for r in got["rows"]}


@pytest.mark.parametrize("q", ["Who are the directors of the American Red Cross?", "Who is on the board of the Ford Foundation?", "top paid executives in Ohio",
                               "Who funds food banks in Ohio?", "Which insiders sold the most stock?", "Did Boeing insiders sell during buybacks?"])
def test_ask_leaves_other_questions_alone(q):
    assert sec_search.asked(q) is None


def test_the_website_shows_the_same_answer():
    from starlette.testclient import TestClient
    from app import main
    r = TestClient(main.app).get("/ask", params={"intent": "sec_insiders", "company": "Nakamoto Inc"})
    assert r.status_code == 200 and "Bailey David F" in r.text


# --- the loader ------------------------------------------------------------------------------------------------------

def _sub(**k):
    return {"cik": "1946573", "name": "Nakamoto Inc.", "sic": "6199", "tickers": ["NAKA"], "entityType": "operating", "ein": "843829824",
            "formerNames": [{"name": "Kindly MD, Inc.", "from": "2022-09-15T00:00:00Z", "to": "2025-12-18T00:00:00Z"}],
            "filings": {"recent": {"form": ["4", "10-Q"], "filingDate": ["2026-12-01", "2026-11-10"], "accessionNumber": ["a", "b"], "primaryDocument": ["x", "y"]}}} | k


def test_a_filer_row_carries_former_names_ticker_and_filings():
    r = sec_filers.facts(_sub(), set())
    assert r["squash"] == ["kindlymd", "nakamoto"] and r["tickers"] == ["NAKA"] and r["last_annual"] == "2026-11-10" and r["on_furp"] is False
    assert [f["form"] for f in json.loads(r["filings"])] == ["10-Q"] and [f["form"] for f in json.loads(r["insider_filings"])] == ["4"]


def test_a_person_who_files_is_not_a_company_unless_furp_has_them():
    person = _sub(sic="", tickers=[], entityType="other", name="Bailey David F", formerNames=[])
    assert sec_filers.facts(person, set()) is None and sec_filers.facts(person, {1946573})["on_furp"] is True


def test_the_table_is_complete():
    from app import db
    with db.conn() as conn:
        r = conn.execute("SELECT count(*) AS n, count(*) FILTER (WHERE tickers <> '{}') AS t FROM sec_filers").fetchone()
        assert r["n"] > 50000 and r["t"] > 5000
        gone = conn.execute("""SELECT count(*) AS n FROM (SELECT DISTINCT issuer_cik::bigint AS cik FROM sec_insider_filings WHERE issuer_cik ~ '^\\d+$') i
                               WHERE NOT EXISTS (SELECT 1 FROM sec_filers f WHERE f.cik = i.cik)""").fetchone()["n"]
        assert gone < 600                      # issuers EDGAR no longer lists
