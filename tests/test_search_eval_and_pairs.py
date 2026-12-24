"""2026-12-24: the search test set was refused AI as a bot; two-request scrapers counted as people; Sierra Club lost to Sierra."""
import datetime as dt
import importlib.util
import json
import pathlib

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _script(name):
    spec = importlib.util.spec_from_file_location(name + "_mod", ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_set_runs_as_a_person_and_names_new_failures(tmp_path):
    assert "openrouter_gate.client_may_use_ai" in (ROOT / "scripts" / "search_eval.py").read_text()
    log = tmp_path / "e.log"
    log.write_text(json.dumps({"failed": ["the met"]}) + "\n")
    m = _script("search_eval")
    assert m.newly_failing(["the met", "who leads npr"], log) == ["who leads npr"]
    assert m.newly_failing(["x"], tmp_path / "none.log") == []


class _Conn:
    def __init__(self, rows): self.rows = rows
    def execute(self, sql, p=None):
        self.got = self.rows if "SELECT visitor_id, ts" in sql else []
        return self
    def fetchall(self): return self.got


def _visits(n, extra=()):
    t = dt.datetime(2026, 12, 23, 12, tzinfo=dt.timezone.utc)
    rows = [{"visitor_id": i, "ts": t, "path": p, "referrer": None, "country": "US"} for i in range(n)
            for p in ("/records-request", "/api/foia/context")]
    return rows + [{"visitor_id": "p", "ts": t, "path": p, "referrer": None, "country": "US"} for p in extra]


def test_two_request_scrapers_are_not_people():
    from app import report
    t = dt.datetime(2026, 12, 23, tzinfo=dt.timezone.utc)
    got = report.traffic(_Conn(_visits(150, ("/org/1", "/org/2"))), t, t + dt.timedelta(days=1))
    assert got["human_visitors"] == 1 and got["page_views"] == 2 and got["single_hit_visitors_counted_as_automated"] == 150
    assert report.traffic(_Conn(_visits(5)), t, t + dt.timedelta(days=1))["human_visitors"] == 5      # a quiet day: people
    assert _script("reclass_bots").PAIR_FLOOD == report.PAIR_FLOOD


@pytest.mark.parametrize("q,ein", [("Sierra Club Austin", "941153307"), ("Nature Conservancy Texas", "530242652"), ("ULI Austin", "530159845")])
def test_a_filed_name_is_the_parent(q, ein):
    from app import aliases, db
    db.pool.open(wait=True)
    m = aliases.alt_matches(q)
    if not m:
        pytest.skip("alternate names not built")
    assert m["orgs"][0]["ein"] == ein and m["chapter"]
