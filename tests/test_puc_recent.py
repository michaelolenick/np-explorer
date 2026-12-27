"""Florida's utility dockets: this year and last on weeknights, everything on Sundays (owner, 2026-12-27: short daily checks)."""
import datetime as dt
import json
import re

from loader import puc


def fake(monkeypatch, fail=()):
    asked, stored = [], {}
    old, new = (dt.date.today() - dt.timedelta(days=200)).isoformat(), (dt.date.today() - dt.timedelta(days=5)).isoformat()

    def get(url, **k):
        asked.append(url)
        if (m := re.search(r"FromDate=(\d{4})", url)):
            y = m[1]
            return json.dumps({"result": {"result": [{"docketnum": f"{y}-open", "docketedDate": f"{y}-01-02"}, {"docketnum": f"{y}-old", "docketedDate": f"{y}-01-02", "docketCloseDate": old},
                                                     {"docketnum": f"{y}-new", "docketedDate": f"{y}-01-02", "docketCloseDate": new}]}}).encode()
        n = re.search(r"docketNo=([\w-]+)", url)[1]
        if n in fail:
            raise RuntimeError("down")
        return json.dumps({"result": {"result": {"partiesOfRecord": [{"name": "Cup Works (1)"}]}}}).encode()
    monkeypatch.setattr(puc, "get", get)
    monkeypatch.setattr(puc.fetch, "archive_bytes", lambda *a, **k: None)
    monkeypatch.setattr(puc, "put", lambda conn, st, d, p=None, read=None, full=True: stored.update(d=d, p=p, read=read, full=full))
    return asked, stored


def test_a_weeknight_reads_two_years_and_the_live_cases(monkeypatch):
    y = dt.date.today().year
    asked, got = fake(monkeypatch, fail={f"{y}-open"})
    puc.load_fl(None, full=False)
    assert {d[8] for d in got["d"]} == {y, y - 1} and got["full"] is False
    assert set(got["read"]) == {f"{y}-new", f"{y - 1}-open", f"{y - 1}-new"}        # long closed: not asked; failed: its parties are kept


def test_sunday_reads_everything(monkeypatch):
    asked, got = fake(monkeypatch)
    puc.load_fl(None)
    assert {d[8] for d in got["d"]} == set(range(1990, dt.date.today().year + 1)) and got["full"] is True
