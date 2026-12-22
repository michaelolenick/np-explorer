"""app/freshness/irs990.py and uk.py with the network and the database faked."""
import datetime as dt
from types import SimpleNamespace

import pytest

from app import freshness
from app.freshness import irs990, uk
from loader import fetch

HEADER = "RETURN_ID,FILING_TYPE,EIN,TAX_PERIOD,SUB_DATE,TAXPAYER_NAME,RETURN_TYPE,DLN,OBJECT_ID\n"
TODAY = dt.date(2026, 12, 22)
USED = 202510000000000001


def line(ein, period, oid, kind="990"):
    return f"1,EFILE,{ein},{period},2025,X,{kind},d,{oid}\n"


def filing(oid=USED, end=dt.date(2024, 12, 31), filed=dt.date(2025, 5, 1), superseded=False):
    return {"object_id": oid, "tax_period_end": end, "filed_date": filed, "superseded": superseded}


@pytest.fixture
def irsfake(monkeypatch, tmp_path):
    """index[year] = text of the lines; loaded[ein] = our filings rows."""
    state = SimpleNamespace(index={y: line("999999999", 202212, 1) for y in range(2023, 2027)}, loaded={}, gets=0, status=200)

    def head(method, url, **kw):
        year = int(url.rsplit("_", 1)[1].split(".")[0])
        ok = state.status == 200 and year in state.index
        return SimpleNamespace(status_code=200 if ok else (state.status if state.status != 200 else 404), url=url,
                               headers={"etag": str(hash(state.index.get(year)))})

    def download(url, dest, **kw):
        state.gets += 1
        dest.write_text(HEADER + state.index[int(url.rsplit("_", 1)[1].split(".")[0])])
        return SimpleNamespace(deferred=False)

    monkeypatch.setenv("FURP_FRESH_DIR", str(tmp_path))
    monkeypatch.setattr(irs990, "_today", lambda: TODAY)
    monkeypatch.setattr(fetch, "_do", head)
    monkeypatch.setattr(fetch, "download", download)
    monkeypatch.setattr(irs990, "_filings", lambda eins: {e: state.loaded[e] for e in eins if e in state.loaded})
    return state


COLS = {"ein": "ein", "object_ids": "object_ids"}


def row(ein="111111111", ids=(USED,)):
    return {"ein": ein, "object_ids": list(ids), "filed": "2025-05-01"}


def test_clears_and_downloads_once_a_day(irsfake):
    irsfake.index[2025] += line("111111111", 202412, USED) + line("111111111", 202512, 7, "990T")
    irsfake.loaded["111111111"] = [filing()]
    assert irs990.check([row()], COLS) == [None]
    assert irs990.check([row()], COLS) == [None]
    assert irsfake.gets == 4
    assert irs990.check([{"ein": "11-1111111", "filed": "2025-05-01"}], {"ein": "ein"}) == [None]


@pytest.mark.parametrize("extra,word", [(line("111111111", 202512, 202600000000000009), "newer return"),
                                        (line("111111111", 202412, 202600000000000002), "amended or later")])
def test_holds_what_the_irs_lists(irsfake, extra, word):
    irsfake.index[2026] += extra
    irsfake.loaded["111111111"] = [filing()]
    assert word in irs990.check([row()], COLS)[0]


def test_holds_newer_loaded_superseded_and_unknown(irsfake):
    irsfake.loaded["111111111"] = [filing(), filing(oid=5, end=dt.date(2025, 12, 31))]
    irsfake.loaded["222222222"] = [filing(oid=6, superseded=True)]
    got = irs990.check([row(), row("222222222", [6]), row("333333333", [8]), row(None)], COLS)
    assert "we hold a newer return" in got[0]
    assert "superseded" in got[1]
    assert got[2] and got[3]


def test_every_ein_of_a_row_and_older_years_used(irsfake):
    irsfake.loaded["111111111"] = [filing(oid=3, end=dt.date(2023, 12, 31)), filing()]
    irsfake.loaded["222222222"] = [filing(oid=4)]
    r = {"eins": ["111111111", "222222222"], "object_ids": [3, USED, 4]}
    cols = {"eins": "eins", "object_ids": "object_ids"}
    assert irs990.check([r], cols) == [None]
    assert "could not identify" in irs990.check([{**r, "object_ids": [3, USED]}], cols)[0]


def test_unreadable_index_holds_everything(irsfake):
    irsfake.status = 503
    irsfake.loaded["111111111"] = [filing()]
    got = freshness.gate([row()], source="Form 990", checks=[("irs990", COLS)])
    assert not got.rows and "could not check" in got.held[0][1]


def test_missing_current_year_is_only_allowed_in_january(irsfake, monkeypatch):
    del irsfake.index[2026]
    irsfake.loaded["111111111"] = [filing()]
    with pytest.raises(IOError):
        irs990.check([row()], COLS)
    irsfake.index[2024] = line("999999999", 202212, 1)
    monkeypatch.setattr(irs990, "_today", lambda: dt.date(2026, 1, 5))
    assert irs990.check([row()], COLS) == [None]


@pytest.fixture
def ukfake(monkeypatch):
    state = SimpleNamespace(etag="A", api={}, page='<a href="BasicCompanyDataAsOneFile-2026-12-21.zip">x</a>')
    monkeypatch.setattr(uk, "_cache", {})
    monkeypatch.setattr(uk, "_calls", type(uk._calls)())
    monkeypatch.setattr(fetch, "head", lambda url, **kw: {"etag": f'"{state.etag}"'})
    monkeypatch.setattr(uk, "_loaded_etags", lambda: {t: "A" for t in uk.EXTRACTS})
    monkeypatch.setattr(uk, "_charities", lambda regs: {1: {"status": "Registered", "last_end": dt.date(2025, 3, 31)}})
    monkeypatch.setattr(uk, "_loaded_snapshot", lambda: "BasicCompanyDataAsOneFile-2026-12-21.zip")
    monkeypatch.setattr(uk.uk_officers, "_key", lambda: "k")

    def get(url, **kw):
        if url.endswith(".html"):
            return SimpleNamespace(status_code=200, text=state.page)
        js = state.api.get(url.rsplit("/", 1)[1])
        return SimpleNamespace(status_code=200 if js else 500, json=lambda: js)

    monkeypatch.setattr(fetch, "get", get)
    return state


def test_uk_charity(ukfake):
    cols = {"charity": "reg_number", "fin_end": "fin_end"}
    rows = [{"reg_number": 1, "fin_end": "2025-03-31"}, {"reg_number": 1, "fin_end": "2024-03-31"}, {"reg_number": 2}]
    got = uk.check(rows, cols)
    assert got[0] is None and "later year" in got[1] and "not found" in got[2]
    ukfake.etag = "B"
    uk._cache.clear()
    assert "newer" in uk.check(rows, cols)[0]


def test_uk_company_and_snapshot(ukfake):
    ukfake.api = {"00000001": {"company_status": "liquidation"}, "00000002": {"company_status": "active"}}
    cols = {"company": "n", "status": "s"}
    got = uk.check([{"n": "1", "s": "Liquidation"}, {"n": "2", "s": "Liquidation"}, {"n": "3", "s": "Liquidation"}], cols)
    assert got[0] is None and "now says active" in got[1] and "could not be asked" in got[2]
    assert uk.check([{}], {"snapshot": True}) == [None]
    ukfake.page = '<a href="BasicCompanyDataAsOneFile-2027-01-01.zip">x</a>'
    uk._cache.clear()
    assert "newer" in uk.check([{}], {"snapshot": True})[0]


def test_companies_house_requests_are_capped(ukfake, monkeypatch):
    waits = []

    def sleep(s):
        waits.append(s)
        uk._calls.clear()

    monkeypatch.setattr(uk, "_sleep", sleep)
    for _ in range(uk.CH_MAX + 1):
        uk._wait_for_slot()
    assert len(waits) == 1


def test_companies_house_429_is_waited_out(ukfake, monkeypatch):
    waits, real = [], fetch.get
    busy = [True, True]

    def get(url, **kw):
        if busy:
            busy.pop()
            raise fetch.FetchError(f"{url}: gave up after 1 tries (HTTP 429)")
        return real(url, **kw)

    monkeypatch.setattr(fetch, "get", get)
    monkeypatch.setattr(uk, "_sleep", waits.append)
    ukfake.api = {"00000001": {"company_status": "active"}}
    assert uk.check([{"n": "1"}], {"company": "n"}) == [None]
    assert waits == [20, 40]
