"""The update register behind the "not up to date" lines of the 8:11 report (owner, 2026-12-27)."""
import datetime as dt
import re
from pathlib import Path

from loader import datasets as R

ROOT = Path(__file__).resolve().parent.parent
NOW = dt.datetime(2026, 12, 27, 13, tzinfo=dt.timezone.utc)


class Conn:
    def __init__(self, steps):
        self.steps = steps

    def execute(self, sql, args=None):
        self.sql = sql
        return self

    def commit(self):
        pass

    def fetchall(self):
        return self.steps


def late(monkeypatch, steps, newest=None, **kw):
    d = R.Dataset("Cups", "Cup Office", "daily", "new cups", "cups", newest="SELECT 1" if newest else None, newest_days=7, **kw)
    monkeypatch.setattr(R, "DATASETS", [d])
    monkeypatch.setattr(R, "_one", lambda conn, sql: newest)
    return R.overdue(Conn(steps), NOW)


def ago(days):
    return NOW - dt.timedelta(days=days)


def test_on_time_is_silent_and_a_quiet_night_counts(monkeypatch):
    assert late(monkeypatch, [("cups", ago(1), ago(30), None, None)]) == []


def test_late_never_run_and_failing_are_named(monkeypatch):
    assert late(monkeypatch, []) == ["Cups: no successful update recorded"]
    assert late(monkeypatch, [("cups", ago(5), None, ago(1), "HTTP 503")]) == ["Cups: last updated Dec 22, due every day; last try failed: HTTP 503"]


def test_a_source_that_is_down_has_its_own_line(monkeypatch):
    assert late(monkeypatch, [("cups", None, None, None, "HTTP 500", 1)]) == []
    assert late(monkeypatch, [("cups", ago(5), None, None, None, 0)]) == ["Cups: last updated Dec 22, due every day"]


def test_a_job_that_succeeds_while_its_data_ages_is_named(monkeypatch):
    assert late(monkeypatch, [("cups", ago(1), None, None, None)], newest=dt.date(2026, 10, 20)) == ["Cups: newest record is from Oct 20, 2026"]


def test_every_step_in_the_register_is_really_scheduled():
    sh = (ROOT / "scripts/nightly.sh").read_text() + (ROOT / "scripts/offhours.py").read_text()
    named = set(re.findall(r'src "([^"]+)"', sh)) | set(re.findall(r'datasets record "([^"]+)"', sh)) | set(re.findall(r'step\("([^"]+)"', sh))
    assert {d.step for d in R.DATASETS if d.step} - named == set()


def test_the_report_leads_with_the_late_ones():
    assert "DATA NOT UP TO DATE" in (ROOT / "app/report.py").read_text()
