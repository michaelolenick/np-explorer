"""The alerts: over 5% of questions failing in an hour, or the model key nearly used up."""
import datetime as dt
import importlib.util
from pathlib import Path

from app import nl_health

spec = importlib.util.spec_from_file_location("search_watch", Path(__file__).resolve().parent.parent / "scripts" / "search_watch.py")
watch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(watch)

NOW = dt.datetime(2026, 12, 23, 18, 0, tzinfo=dt.timezone.utc)


def keys(*a):
    return [k for k, _ in watch.alerts(*a, NOW)]


def test_thresholds():
    assert keys(5, 100, 20.0, {}) == []
    assert keys(6, 100, 20.0, {}) == ["errors"]
    assert keys(0, 0, 4.99, {}) == ["key"]
    assert keys(1, 1, 0.0, {}) == ["errors", "key"]


def test_no_repeats_too_soon():
    assert keys(9, 10, 1.0, {"errors": (NOW - dt.timedelta(hours=1)).isoformat(), "key": "2026-12-23"}) == []
    assert keys(9, 10, 1.0, {"errors": (NOW - dt.timedelta(hours=3)).isoformat(), "key": "2026-12-22"}) == ["errors", "key"]


def test_tests_never_count_as_real_failures():
    assert not nl_health.live()
