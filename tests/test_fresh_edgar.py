"""app/freshness/edgar.py with EDGAR faked: what passes, and everything that must be held."""
import datetime as dt

import pytest

from app.freshness import edgar, gate

TODAY = dt.date(2026, 12, 22)


class Resp:
    def __init__(self, status=200, data=None, text=""):
        self.status_code, self._data, self.content = status, data, text.encode("latin-1")

    def json(self):
        if self._data is None:
            raise ValueError("not json")
        return self._data


def block(*filings):
    """(form, filed, accession[, report date])"""
    return {"accessionNumber": [f[2] for f in filings], "filingDate": [f[1] for f in filings],
            "form": [f[0] for f in filings], "reportDate": [f[3] if len(f) > 3 else "" for f in filings],
            "acceptanceDateTime": [f[1] + "T12:00:00.000Z" for f in filings]}


def company(*filings, older=(), street="1 MAIN ST"):
    return {"filings": {"recent": block(*filings), "files": list(older)},
            "addresses": {"business": {"street1": street, "street2": None}}}


@pytest.fixture
def web(monkeypatch):
    pages, asked = {}, []

    def get(url, **kw):
        asked.append(url)
        v = pages.get(url.rsplit("/Archives/edgar/", 1)[-1].rsplit("/submissions/", 1)[-1], Resp(404))
        if isinstance(v, Exception):
            raise v
        return v if isinstance(v, Resp) else Resp(data=v)

    monkeypatch.setattr(edgar.fetch, "get", get)
    monkeypatch.setattr(edgar, "_today", lambda: TODAY)
    edgar.clear()
    pages["asked"] = asked
    yield pages
    edgar.clear()


def put(web, cik, *filings, **kw):
    web[f"CIK{cik:0>10}.json"] = company(*filings, **kw)


K = ["10-K", "10-K/A"]
COLS = {"cik": "cik", "forms": K}
ROW = {"cik": "123", "filed": "2026-02-10"}


def one(row, cols=COLS):
    return edgar.check([row], cols)[0]


def test_nothing_newer_passes_and_the_company_is_asked_once(web):
    put(web, "123", ("10-Q", "2026-05-01", "q"), ("10-K", "2026-02-10", "a"))
    assert edgar.check([ROW, dict(ROW)], COLS) == [None, None]
    assert len(web["asked"]) == 1


@pytest.mark.parametrize("form", ["10-K", "10-K/A"])
def test_newer_or_amending_filing_holds(web, form):
    put(web, "123", (form, "2026-04-01", "b"), ("10-K", "2026-02-10", "a"))
    assert f"newer {form} on 2026-04-01" in one(ROW)


@pytest.mark.parametrize("answer", [Resp(403), Resp(404), Resp(200), {"filings": {"recent": block()}}, {},
                                    ConnectionError("down")])
def test_cannot_check_holds(web, answer):
    web["CIK0000000123.json"] = answer
    assert "could not check EDGAR" in one(ROW)


def test_bad_row_holds(web):
    put(web, "123", ("10-K", "2026-02-10", "a"))
    assert one({"cik": None, "filed": "2026-02-10"})
    assert one({"cik": "123", "filed": None})
    assert "shows no" in one({"cik": "123", "filed": "2026-02-09"})


def test_same_day_pair_is_ambiguous_without_an_accession(web):
    put(web, "123", ("10-K/A", "2026-02-10", "b"), ("10-K", "2026-02-10", "a"))
    assert "cannot tell" in one(ROW)
    acc = {**COLS, "accession": "acc"}
    assert "does not list" in one({**ROW, "acc": "zz"}, acc)
    assert one({**ROW, "acc": None}, acc)


def test_withdrawal_replaces_nothing_in_an_annual_report(web):
    put(web, "123", ("RW", "2026-03-01", "w"), ("10-K", "2026-02-10", "a"))
    assert one({**ROW, "acc": "a"}, {"cik": "cik", "accession": "acc", "forms": K + ["RW"]}) is None
    edgar.clear()
    put(web, "123", ("RW", "2026-03-01", "w"), ("S-1", "2026-02-10", "a"))
    assert "RW" in one({**ROW, "acc": "a"}, {"cik": "cik", "accession": "acc", "forms": ["S-1", "RW"]})


def test_older_pages_are_read_when_recent_does_not_reach_back(web):
    put(web, "123", ("10-K", "2026-06-01", "c"),
        older=[{"name": "CIK0000000123-submissions-001.json", "filingTo": "2026-03-01"}])
    web["CIK0000000123-submissions-001.json"] = block(("10-K", "2026-02-10", "a"))
    assert "newer 10-K on 2026-06-01" in one(ROW)
    edgar.clear()
    del web["CIK0000000123-submissions-001.json"]
    assert "could not check" in one(ROW)


def test_pairs_and_address(web):
    put(web, "1", ("S-1", "2026-02-10", "a"), street="9 Elm St")
    put(web, "2", ("S-1/A", "2026-03-10", "c"), ("S-1", "2026-02-10", "b"), street="9 ELM ST")
    cols = {"pairs": "members", "forms": ["S-1", "S-1/A"], "through": True, "address": "st"}
    assert one({"st": "9 ELM ST", "members": [["1", "2026-02-10"], ["2", "2026-03-10"]]}, cols) is None
    assert "company 2" in one({"st": "9 ELM ST", "members": [["1", "2026-02-10"], ["2", "2026-02-10"]]}, cols)
    assert "address" in one({"st": "4 OAK ST", "members": [["1", "2026-02-10"]]}, cols)
    assert one({"st": "9 ELM ST", "members": []}, cols)


def test_form4_period_and_loaded(web, monkeypatch):
    cols = {"cik": "cik", "forms": ["4", "4/A"], "through": True, "period": "end", "loaded": "form4"}
    row = {"cik": "123", "filed": "2026-06-01", "end": "2026-06-30"}
    put(web, "123", ("4", "2026-08-01", "later", "2026-07-30"), ("4", "2026-06-20", "have", "2026-06-18"),
        ("4", "2026-06-01", "first", "2026-05-29"))
    monkeypatch.setattr(edgar, "_is_loaded", lambda table, acc: acc == "have")
    assert one(row, cols) is None
    monkeypatch.setattr(edgar, "_is_loaded", lambda table, acc: False)
    assert "newer 4" in one(row, cols)


def test_second_filing_supplies_the_older_date_and_source(web):
    put(web, "123", ("DEF 14A", "2026-01-05", "p"), ("10-K", "2026-02-10", "a"))
    cols = {**COLS, "accession": "acc", "second": {"accession": "pay", "what": "pay", "first": "Form 10-K (loss)",
                                                    "forms": ["DEF 14A"]}}
    row = {**ROW, "acc": "a", "pay": "p"}
    assert edgar.check([row], cols) == [None]
    assert gate([row], source="x").rows[0]["cite"] == ("SEC Form DEF 14A (pay, filed January 5, 2026) and Form 10-K (loss) "
                                   "(filed February 10, 2026), the older, filed January 5, 2026")
    assert "date is unknown" in one({**ROW, "acc": "a", "pay": "nope"}, cols)


# ---------------------------------------------------------------- loaded data against the daily index
def idx(*lines):
    head = "Form Type   Company Name   CIK   Date Filed   File Name\n" + "-" * 40 + "\n"
    return Resp(text=head + "".join(
        f"{form:<17}{'ACME CO':<62}{cik:<12}20261221    edgar/data/{cik}/{acc}.txt\n" for form, cik, acc in lines))


A, B = "0000000001-26-000001", "0000000002-26-000002"


@pytest.fixture
def index(web, monkeypatch):
    have, registrants = {A}, set()

    def query(sql, params=()):
        if "max(" in sql:
            return [{"d": dt.date(2026, 12, 18)}]
        if "ipo_companies" in sql:
            return [{"cik": c} for c in params[0] if c in registrants]
        return [{"accession": a} for a in params[0] if a in have]

    monkeypatch.setattr(edgar, "_query", query)
    web["daily-index/2026/QTR4/index.json"] = {"directory": {"item": [{"name": "form.20261221.idx"},
                                                                      {"name": "company.20261221.idx"}]}}
    web["have"], web["registrants"] = have, registrants
    return web


def current(name="formd"):
    return edgar.check([{}, {}], {"current": name})


def test_current_passes_when_every_filing_is_loaded(index):
    index["daily-index/2026/QTR4/form.20261221.idx"] = idx(("D", "1", A), ("10-K", "2", B))
    assert current() == [None, None]


def test_current_holds_all_rows_on_a_missing_filing(index):
    index["daily-index/2026/QTR4/form.20261221.idx"] = idx(("D/A", "2", B))
    assert all("not loaded" in r for r in current())


def test_other_companies_prospectuses_are_not_missing(index):
    index["daily-index/2026/QTR4/form.20261221.idx"] = idx(("424B4", "2", B), ("S-1", "1", A))
    assert current("ipo") == [None, None]
    edgar.clear()
    index["registrants"].add("2")
    assert current("ipo")[0]


@pytest.mark.parametrize("day_file", [Resp(403), Resp(text="<html>slow down</html>"), ConnectionError("x")])
def test_current_holds_when_the_index_cannot_be_read(index, day_file):
    index["daily-index/2026/QTR4/form.20261221.idx"] = day_file
    assert all("could not check" in r for r in current())


def test_current_holds_when_the_index_is_old_or_the_data_far_behind(index, monkeypatch):
    index["daily-index/2026/QTR4/index.json"] = {"directory": {"item": [{"name": "form.20261201.idx"}]}}
    assert "no recent day" in current()[0]
    edgar.clear()
    monkeypatch.setattr(edgar, "_loaded_through", lambda ds: dt.date(2026, 6, 30))
    assert "stop at 2026-06-30" in current()[0]


def test_company_insights_name_a_source_and_a_check():
    from app.insights_data.companies import INSIGHTS
    for ins in INSIGHTS:
        assert ins["source"] and ins["fresh"], ins["slug"]
        assert "filed" in ins["sql"], ins["slug"]
