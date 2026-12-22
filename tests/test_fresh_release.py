"""app/freshness/release.py with the publishers, the database and the raw archive faked: nothing leaves the machine."""
import datetime as dt
import glob
import json
import re
from pathlib import Path

import pytest

from app import freshness
from app.freshness import release as R

NOW = dt.datetime(2026, 12, 22, 15, 0, tzinfo=dt.timezone.utc)
ZIP = "https://download.open.fda.gov/food/enforcement/food-enforcement-0001-of-0001.json.zip"
LM = "Mon, 21 Dec 2026 21:41:46 GMT"
ROW = {"filed": "2026-12-16"}


@pytest.fixture(autouse=True)
def _world(monkeypatch, tmp_path):
    R.clear()
    w = {"sql": [], "archive": {}, "http": {}, "calls": []}

    def query(sql, params=()):
        for part, rows in w["sql"]:
            if part in sql:
                return rows
        raise AssertionError("unexpected SQL " + sql)

    def request(method, url, *, params=None, headers=None):
        w["calls"].append((method, url))
        got = w["http"].get((method, url))
        if got is None:
            raise IOError("no network")
        return got

    monkeypatch.setattr(R, "_query", query)
    monkeypatch.setattr(R, "_request", request)
    monkeypatch.setattr(R, "_archive", lambda s: w["archive"].get(s, []))
    monkeypatch.setattr(R, "_now", lambda: NOW)
    monkeypatch.setattr(R, "FSIS_RAW", tmp_path / "latest.json")
    yield w
    R.clear()


def fda(w, etag='"a"', live='"a"', loaded=NOW, fetched=NOW - dt.timedelta(hours=6)):
    w["sql"] = [("food_recalls", [{"d": loaded}])]
    w["archive"]["recalls_fda"] = [{"url": ZIP, "etag": etag, "last_modified": LM, "size": 10, "fetched_at": fetched}]
    listing = {"results": {"food": {"enforcement": {"partitions": [{"file": ZIP}]}}}}
    w["http"][("GET", "https://api.fda.gov/download.json")] = (200, {}, json.dumps(listing))
    w["http"][("HEAD", ZIP)] = (200, {"etag": live, "last-modified": LM if live == '"a"' else "Tue, 22 Dec 2026 01:00:00 GMT",
                                      "content-length": "10"}, "")


def run(*names, n=1):
    return R.check([ROW] * n, {"sources": list(names)})


def test_same_file_clears_and_is_asked_once(_world):
    fda(_world)
    assert run("fda_food", n=3) == [None] * 3
    assert run("recalls_fda") == [None]                      # the archive's name for it; cached
    assert len(_world["calls"]) == 2


def test_newer_file_holds(_world):
    fda(_world, live='"b"')
    assert "changed since our copy" in run("fda_food")[0]


def test_downloaded_but_not_loaded_holds(_world):
    fda(_world, loaded=NOW - dt.timedelta(days=2))
    assert "newer recalls_fda file" in run("fda_food")[0]


def test_publisher_unreachable_holds_without_leaking_the_url(_world):
    fda(_world)
    _world["http"].clear()
    assert run("fda_food") == ["could not check fda_food (OSError)"]


def test_nothing_to_compare_holds(_world):
    fda(_world)
    _world["http"][("HEAD", ZIP)] = (200, {}, "")
    assert "nothing to compare" in run("fda_food")[0]


def test_unknown_uncheckable_and_unnamed_hold(_world):
    assert "no freshness check exists" in run("made_up")[0]
    assert "no freshness check is possible" in run("patents")[0]
    assert R.check([ROW], {}) == ["no source named for the freshness check"]
    assert not _world["calls"]


def test_one_bad_source_holds_the_row(_world):
    fda(_world)
    assert "patents" in run("fda_food", "patents")[0]


def test_through_the_gate(_world):
    fda(_world)
    got = freshness.gate([ROW], source="FDA food enforcement reports", verb="reported",
                         checks=[("release", {"sources": ["fda_food"]})])
    assert got.rows[0]["cite"] == "FDA food enforcement reports, reported December 16, 2026"


def fsis_world(w, record_date="2026-12-10", loaded="2026-12-10"):
    w["sql"] = [("max(report_date)", [{"d": dt.date.fromisoformat(loaded)}])]
    R.FSIS_RAW.write_text(json.dumps([{"langcode": "English", "field_recall_number": "1", "field_last_modified_date": record_date}]))


def fsis_at(monkeypatch, hours_ago):
    import os
    t = (NOW - dt.timedelta(hours=hours_ago)).timestamp()
    os.utime(R.FSIS_RAW, (t, t))


def test_fsis_nightly_answer_under_a_day_old_clears_and_is_never_called(_world, monkeypatch):
    fsis_world(_world)
    fsis_at(monkeypatch, 10)
    assert run("fsis") == [None] and not _world["calls"]


def test_fsis_old_answer_holds(_world, monkeypatch):
    fsis_world(_world)
    fsis_at(monkeypatch, 25)
    assert "over 24 hours ago" in run("fsis")[0] and not _world["calls"]


def test_fsis_newer_than_loaded_holds(_world, monkeypatch):
    fsis_world(_world, record_date="2026-12-21")
    fsis_at(monkeypatch, 2)
    assert "loaded through 2026-12-10" in run("fsis")[0]


def test_fsis_with_no_record_holds(_world):
    assert "no FSIS nightly request" in run("fsis")[0] and not _world["calls"]


def test_lobbying_newer_filings_hold(_world):
    _world["sql"] = [("lda_filings", [{"d": NOW - dt.timedelta(days=3)}])]
    _world["http"][("GET", "https://lda.gov/api/v1/filings/")] = (200, {}, '{"count": 90}')
    assert "90 filings" in run("lobbying")[0]
    R.clear()
    _world["http"][("GET", "https://lda.gov/api/v1/filings/")] = (200, {}, '{"count": 0}')
    assert run("lobbying") == [None]


def test_usaspending_newer_archive_file_holds(_world):
    _world["sql"] = [("usa_runs", [{"fiscal_year": 2027, "kind": "contract", "file": "FY2027_All_Contracts_Full_20261106.zip"}])]
    url = "https://files.usaspending.gov/award_data_archive/?prefix=FY2027_All_"
    _world["http"][("GET", url)] = (200, {}, "<Key>FY2027_All_Contracts_Full_20261206.zip</Key>")
    assert "published FY2027_All_Contracts_Full_20261206" in run("usaspending")[0]
    R.clear()
    _world["http"][("GET", url)] = (200, {}, "<Key>FY2027_All_Contracts_Full_20261106.zip</Key>")
    assert run("usaspending") == [None]


def test_every_board_group_has_sources_and_every_source_a_rule():
    groups = set()
    for f in glob.glob(str(Path(R.__file__).parent.parent / "*boards*.py")):
        groups |= set(re.findall(r'^GROUP_NAME = "([^"]+)"', Path(f).read_text(), re.M))
    assert groups - set(R.BOARD_SOURCES) == set()
    for names in R.BOARD_SOURCES.values():
        for n in names:
            assert n in R.CHECKERS or n in R.NO_CHECK, n


def test_food_insights_name_a_source_a_check_and_select_filed():
    from app.insights_data import food
    for i in food.INSIGHTS:
        assert i["source"] and i["fresh"] and re.search(r"\bfiled\b", i["sql"]), i["slug"]
        for family, cols in i["fresh"]:
            if family == "release":
                assert cols["sources"] and all(n in R.CHECKERS for n in cols["sources"]), i["slug"]
