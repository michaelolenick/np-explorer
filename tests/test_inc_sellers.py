"""Nightly resale-filing update (loader.sellers update): the daily index is parsed and only new filings are listed."""
import datetime as dt

from loader import sellers

IDX = """Description:           Daily Index of EDGAR Dissemination Feed by Form Type
Form Type   Company Name                                                  CIK         Date Filed  File Name
---------------------------------------------------------------------------------------------------------------
10-K             Other Co                                                      1     20261223    edgar/data/1/0000000001-26-000001.txt
S-1              Lantern Pharma Inc.                                           1763950     20261223    edgar/data/1763950/0001493152-26-058221.txt
POS AM           Two  Spaces Fund                                              22     20261223    edgar/data/22/0000000022-26-000002.txt
424B3            Co Registrant                                                 33     20261223    edgar/data/33/0000000022-26-000002.txt
"""


class R:
    def __init__(self, body=None, content=b""):
        self.status_code, self._body, self.content = 200, body, content

    def json(self):
        return self._body

    def raise_for_status(self):
        pass


def test_parse_daily():
    got = sellers.parse_daily(IDX)
    assert [(d["form"], d["cik"]) for d in got] == [("S-1", 1763950), ("POS AM", 22), ("424B3", 33)]
    assert got[0]["filed"] == "2026-12-23" and got[0]["accession"] == "0001493152-26-058221"


def test_daily_items_only_dates_since(monkeypatch):
    urls = []

    def get(url, **kw):
        urls.append(url)
        if url.endswith("index.json"):
            return R({"directory": {"item": [{"name": "form.20261218.idx"}, {"name": "form.20261223.idx"}, {"name": "company.20261223.idx"}]}})
        return R(content=IDX.encode())
    monkeypatch.setattr(sellers.fetch, "get", get)
    monkeypatch.setattr(sellers.fetch, "archive_bytes", lambda *a, **k: None)
    got = sellers.daily_items(dt.date(2026, 12, 21), dt.date(2026, 12, 24))
    assert [u.rsplit("/", 1)[1] for u in urls] == ["index.json", "form.20261223.idx"]
    assert len(got) == 2      # the co-registrant line is the same accession
