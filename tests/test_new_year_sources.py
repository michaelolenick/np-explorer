"""January 1: a new election cycle and a new SEC quarter begin before their first files exist (2027-01-01)."""
import datetime as dt
from contextlib import contextmanager

import pytest

from loader import fec, fetch, s1
from loader.source import SourceDown


class Conn:
    def __init__(self, loaded):
        self.loaded = loaded

    def execute(self, sql, args):
        self.c = args[0]
        return self

    def fetchone(self):
        return (self.loaded.get(self.c),)


def test_a_cycle_the_fec_has_not_posted_does_not_stop_the_others(monkeypatch):
    t = lambda d: dt.datetime(2026, 12, d, tzinfo=dt.timezone.utc)
    have = {2026: t(20)}

    @contextmanager
    def connect():
        yield Conn(have)
    monkeypatch.setattr(fec.db, "connect", connect)
    monkeypatch.setattr(fec, "cycles", lambda: [2026, 2028])
    monkeypatch.setattr(fec.fetch, "head", lambda u: {"last-modified": "Sun, 27 Dec 2026 19:10:20 GMT"} if "2026" in u else {"content-type": "application/xml"})
    said = []
    assert fec.stale(said.append) == [2026] and any("2028" in s and "not posted" in s for s in said)
    have[2028] = t(28)                                 # a cycle we hold whose file is gone is the FEC's outage
    with pytest.raises(SourceDown):
        fec.stale(said.append)


@pytest.mark.parametrize("error", [fetch.FetchError("x: HTTP 403"), SourceDown("x: HTTP 403")])
def test_the_first_days_of_a_quarter_have_no_sec_index(monkeypatch, tmp_path, error):
    class Day(dt.date):
        now = (2027, 1, 1)

        @classmethod
        def today(cls):
            return cls(*cls.now)
    monkeypatch.setattr(s1.dt, "date", Day)
    monkeypatch.setattr(s1, "RAW", tmp_path)
    monkeypatch.setattr(s1, "quarters", lambda: [(2026, 4), (2027, 1)])

    def get(url, p, **kw):
        if "2027" in url:
            raise error
        p.write_bytes(b"x")
        return b"ok"
    monkeypatch.setattr(s1, "_get", get)
    said = []
    s1.download(said.append, companies=False)
    assert any("2027 QTR1: no index yet" in s for s in said)
    Day.now = (2027, 1, 20)                            # three weeks in, a refusal is an outage
    with pytest.raises(type(error)):
        s1.download(said.append, companies=False)
