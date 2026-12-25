"""loader/db.merge_table: a nightly refill that writes only the differences and never blocks readers (2026-12-24). Throwaway schema."""
import os

import pytest

from loader import db, ntee

SCHEMA = f"test_merge_table_{os.getpid()}"


def _connect():
    c = db.connect()
    c.execute(f"SET search_path = {SCHEMA}")
    c.commit()
    return c


@pytest.fixture
def conn():
    with db.connect() as c:
        c.execute(f"CREATE SCHEMA {SCHEMA}")
    with _connect() as c:
        yield c
        c.rollback()
        for t in ("t_new", "t"):
            c.execute(f"DROP TABLE IF EXISTS {t}")
        c.execute(f"DROP SCHEMA {SCHEMA}")


def test_only_differences_are_written_and_readers_never_wait(conn):
    conn.execute("CREATE TABLE t (a text, b int, v text, w real, PRIMARY KEY (a, b))")
    conn.execute("INSERT INTO t VALUES ('same', 1, NULL, 0.5), ('gone', 1, 'x', NULL), ('changed', 1, 'x', NULL)")
    conn.commit()
    conn.execute("CREATE TABLE t_new AS SELECT * FROM (VALUES ('same', 1, NULL, 0.5::real), ('changed', 1, 'y', NULL), ('new', 2, 'z', 1)) x (a, b, v, w)")
    assert db.merge_table(conn, "t", "a, b") == (1, 2)
    with _connect() as reader:                      # the merge has not committed: the old rows, at once
        reader.execute("SET lock_timeout = '1s'")
        assert [r[0] for r in reader.execute("SELECT a FROM t ORDER BY 1").fetchall()] == ["changed", "gone", "same"]
    conn.commit()
    assert conn.execute("SELECT a, b, v, w FROM t ORDER BY 1").fetchall() == [("changed", 1, "y", None), ("new", 2, "z", 1.0), ("same", 1, None, 0.5)]
    assert conn.execute("SELECT to_regclass('t_new')").fetchone()[0] is None


def test_the_categories_job_uses_it():
    src = open(ntee.__file__).read()
    assert 'swap_table(conn, "nonprofit_ntee")' not in src and 'swap_table(conn, "ntee_counts")' not in src
