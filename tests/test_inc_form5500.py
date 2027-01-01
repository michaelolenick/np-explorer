"""Nightly Form 5500 check: only files DOL changed after they were loaded are read."""
import datetime as dt

import pytest

from loader import form5500 as f5
from loader.source import SourceDown


def d(day):
    return dt.datetime(2026, 12, day, tzinfo=dt.timezone.utc)


def test_changed_files():
    files = [("a.zip", "5500", 2025), ("b.zip", "H", 2025), ("c.zip", "C1", 2025), ("d.zip", "I", 2026)]
    held = {"a.zip": (None, d(3)), "b.zip": (d(1), d(3)), "c.zip": (d(1), d(3))}
    lm = {"a.zip": d(1), "b.zip": d(1), "c.zip": d(9), "d.zip": None}
    assert [t[0] for t in f5.changed_files(files, held, ask=lambda n, y: lm[n])] == ["c.zip"]
    said = []                    # DOL's file dated before ours: no new data, and the files after it are still looked at
    todo = f5.changed_files([("c.zip", "C1", 2025), ("e.zip", "H", 2025)], {"c.zip": (d(9), d(9)), "e.zip": (d(1), d(1))},
                            ask=lambda n, y: {"c.zip": d(1), "e.zip": d(5)}[n], status=said.append)
    assert [x[0] for x in todo] == ["e.zip"] and "no new data in 1 files" in said[0]
    with pytest.raises(SourceDown):
        f5.changed_files([("c.zip", "C1", 2025)], {"c.zip": (d(9), d(9))}, ask=lambda n, y: None)


def test_all_files():
    names = [n for n, _, _ in f5.all_files(dt.date(2010, 1, 1))]
    assert len(names) == 12 and "F_5500_SF_2009_Latest.zip" in names and "F_SCH_H_2010_Latest.zip" in names


def test_the_run_is_recorded_on_every_load_and_a_broken_run_is_finished():
    """The Dec 31 load wrote everything, then failed on the second-ever 'form5500' row in biz_runs; its later steps would never have run again."""
    import inspect
    from loader import db
    src = inspect.getsource(f5.supplement)
    sql = src.split('conn.execute("""INSERT INTO biz_runs')[1].split('"""')[0]
    assert "ON CONFLICT (source) DO UPDATE" in sql
    up = inspect.getsource(f5.update)
    assert "if changed or unfinished:" in up and "return 0 if changed or unfinished else 9" in up
    with db.connect() as conn:
        conn.execute("CREATE TEMP TABLE form5500_files (loaded timestamptz)")
        conn.execute("CREATE TEMP TABLE form5500_detail_files (loaded timestamptz)")
        conn.execute("CREATE TEMP TABLE form5500_checks (checked_at timestamptz)")
        conn.execute("CREATE TEMP TABLE biz_runs (source text PRIMARY KEY, loaded timestamptz DEFAULT now(), rows integer)")
        conn.execute("CREATE TEMP TABLE f5_be1 (x int)")
        conn.execute("INSERT INTO f5_be1 VALUES (1), (2)")
        for _ in range(2):
            conn.execute("INSERT INTO biz_runs" + sql)
        assert conn.execute("SELECT source, rows FROM biz_runs").fetchall() == [("form5500", 2)]
        ask = lambda: conn.execute(f5.UNFINISHED).fetchone()[0]
        assert ask() is False
        conn.execute("INSERT INTO form5500_checks VALUES (now() - interval '1 day')")
        conn.execute("INSERT INTO form5500_files VALUES (now() - interval '2 days')")
        assert ask() is False
        conn.execute("INSERT INTO form5500_detail_files VALUES (now())")
        assert ask() is True
        conn.rollback()
