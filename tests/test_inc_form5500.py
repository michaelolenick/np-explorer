"""Nightly Form 5500 check: only files DOL changed after they were loaded are read."""
import datetime as dt

import pytest

from loader import form5500 as f5


def d(day):
    return dt.datetime(2026, 12, day, tzinfo=dt.timezone.utc)


def test_changed_files():
    files = [("a.zip", "5500", 2025), ("b.zip", "H", 2025), ("c.zip", "C1", 2025), ("d.zip", "I", 2026)]
    held = {"a.zip": (None, d(3)), "b.zip": (d(1), d(3)), "c.zip": (d(1), d(3))}
    lm = {"a.zip": d(1), "b.zip": d(1), "c.zip": d(9), "d.zip": None}
    assert [t[0] for t in f5.changed_files(files, held, ask=lambda n, y: lm[n])] == ["c.zip"]
    with pytest.raises(RuntimeError):
        f5.changed_files([("c.zip", "C1", 2025)], {"c.zip": (d(9), d(9))}, ask=lambda n, y: d(1))


def test_all_files():
    names = [n for n, _, _ in f5.all_files(dt.date(2010, 1, 1))]
    assert len(names) == 12 and "F_5500_SF_2009_Latest.zip" in names and "F_SCH_H_2010_Latest.zip" in names
