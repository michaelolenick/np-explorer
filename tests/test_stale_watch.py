"""The owner hears about stale data by email, and nothing is held back (scripts/stale_watch.py)."""
import datetime as dt
import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location("stale_watch", Path(__file__).resolve().parent.parent / "scripts" / "stale_watch.py")
W = importlib.util.module_from_spec(spec)
spec.loader.exec_module(W)


def test_reasons_become_datasets():
    assert W.dataset("lobbying: LDA lists 812 filings posted after our newest (2026-12-20)") == "Lobbying filings"
    recent = (dt.date.today() - dt.timedelta(days=100)).isoformat()
    assert W.dataset(f"company 123 filed a newer 10-K on 2026-12-01 (0001); this figure is from {recent}") == "SEC company filings"
    assert W.dataset("company 123 filed a newer 10-K on 2026-12-01 (0001); this figure is from 2017-05-24") is None
    assert W.dataset("clinicaltrials: ClinicalTrials.gov data is dated 2026-12-23T09:00:05; loaded 2026-12-19T09:00:05") == "Clinical trials"
    for r in ("no freshness check is possible for patents: the USPTO release loaded is not recorded", "could not check cms: x was not recorded",
              "there is no check yet for a newer persons-with-significant-control snapshot", "the publisher's release date for this data is not recorded here yet"):
        assert W.dataset(r) is None


def test_told_after_the_wait_then_weekly_then_forgotten():
    d = dt.date(2026, 12, 24)
    tell, st = W.due({"A": "x"}, {}, d)
    assert tell == []
    tell, st = W.due({"A": "x"}, st, d + dt.timedelta(days=8))
    assert tell == ["A"]
    assert W.due({"A": "x"}, st, d + dt.timedelta(days=10))[0] == []
    assert W.due({"A": "x"}, st, d + dt.timedelta(days=15))[0] == ["A"]
    assert W.due({}, st, d + dt.timedelta(days=5)) == ([], {})
    assert W.due({"A": "x"}, {}, d, at_once=True)[0] == ["A"]
    assert W.due({"Police releases: Jura (CH)": "x"}, {}, d)[0]
