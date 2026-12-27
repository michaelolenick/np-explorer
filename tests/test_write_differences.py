"""Whole-file sources write only what differs (owner, 2026-12-27: never reload an entire dataset)."""
import pytest

from loader import db

COLS = ["id", "name", "seen"]


@pytest.fixture
def conn():
    with db.connect() as c:
        c.execute("CREATE TEMP TABLE wd_t (id int, name text, seen text)")
        c.execute("INSERT INTO wd_t VALUES (1, 'a', 'mon'), (2, 'b', 'mon'), (3, NULL, 'mon'), (3, NULL, 'mon')")
        yield c
        c.rollback()


def now(c):
    return sorted(c.execute("SELECT id, coalesce(name, '-'), seen FROM wd_t").fetchall())


def test_only_the_differences(conn):
    before = dict(conn.execute("SELECT ctid::text, id FROM wd_t").fetchall())
    assert db.write_differences(conn, "wd_t", COLS, [(1, "a", "mon"), (2, "B", "mon"), (3, None, "mon"), (3, None, "mon"), (4, "d", "mon")]) == (2, 1)
    assert now(conn) == [(1, "a", "mon"), (2, "B", "mon"), (3, "-", "mon"), (3, "-", "mon"), (4, "d", "mon")]
    after = dict(conn.execute("SELECT ctid::text, id FROM wd_t").fetchall())
    assert {k: v for k, v in before.items() if v != 2}.items() <= after.items()          # untouched rows stayed where they were


def test_a_moving_file_date_is_not_a_change(conn):
    same = [(1, "a", "tue"), (2, "b", "tue"), (3, None, "tue"), (3, None, "tue")]
    assert db.write_differences(conn, "wd_t", COLS, same, ignore=("seen",)) == (0, 0)


@pytest.mark.parametrize("rows", [[], [(1, "a", "mon")]])
def test_a_cut_off_file_changes_nothing(conn, rows):
    with pytest.raises(RuntimeError):
        db.write_differences(conn, "wd_t", COLS, rows)
    assert len(now(conn)) == 4
