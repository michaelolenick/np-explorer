"""A base table swapped under a board keeps the board served throughout and ends with the board rebuilt on the new
table; a DROP without CASCADE fails safe (2026-12-18: a CASCADE drop emptied seven live boards). Temp schema only."""
import uuid

import pytest

from loader import boards as LB
from loader import db


@pytest.fixture
def conn():
    c = db.connect()
    schema = "bt_" + uuid.uuid4().hex[:8]
    c.execute(f"CREATE SCHEMA {schema}")
    c.execute(f"SET search_path = {schema}, public")
    c.commit()
    yield c, schema
    c.rollback()
    c.execute("DROP SCHEMA %s CASCADE" % schema)
    c.commit()
    c.close()


def _setup(c, schema):
    c.execute(f"CREATE TABLE {schema}.base AS SELECT g AS id FROM generate_series(1, 5) g")
    c.execute(f"CREATE MATERIALIZED VIEW {schema}.board_x AS SELECT id FROM {schema}.base")
    c.commit()


def test_drop_without_cascade_fails_safe(conn):
    c, schema = conn
    _setup(c, schema)
    with pytest.raises(LB.BoardDependents):
        LB.assert_no_board_dependents(c, [f"{schema}.base"])
    with pytest.raises(Exception):
        c.execute(f"DROP TABLE {schema}.base")
    c.rollback()
    assert c.execute(f"SELECT count(*) FROM {schema}.board_x").fetchone()[0] == 5


def test_swap_keeps_board_served_then_rebuilds_and_drops(conn):
    c, schema = conn
    _setup(c, schema)
    c.execute(f"CREATE TABLE {schema}.base_new AS SELECT g AS id FROM generate_series(1, 9) g")
    old = LB.retire_table(c, f"{schema}.base")
    c.execute(f"ALTER TABLE {schema}.base_new RENAME TO base")
    c.commit()
    assert old.startswith(f"{schema}.base_old_")
    # the old board still serves (from the retired table) right after the swap
    assert c.execute(f"SELECT count(*) FROM {schema}.board_x").fetchone()[0] == 5
    assert LB.dependents(c, [old]) == [f"{schema}.board_x"]
    # the retired table is kept while a view still reads it (never cascades)
    assert LB.drop_retired(c) == [old]
    assert c.execute("SELECT to_regclass(%s) IS NOT NULL", (old,)).fetchone()[0]
    assert c.execute(f"SELECT count(*) FROM {schema}.board_x").fetchone()[0] == 5
    # rebuild the board on the new table (what refresh_board does: build beside, drop + rename in one transaction)
    c.execute(f"CREATE MATERIALIZED VIEW {schema}.board_x__new AS SELECT id FROM {schema}.base")
    c.execute(f"DROP MATERIALIZED VIEW {schema}.board_x")
    c.execute(f"ALTER MATERIALIZED VIEW {schema}.board_x__new RENAME TO board_x")
    c.commit()
    assert c.execute(f"SELECT count(*) FROM {schema}.board_x").fetchone()[0] == 9
    assert LB.drop_retired(c) == []
    assert not c.execute("SELECT to_regclass(%s) IS NOT NULL", (old,)).fetchone()[0]
    assert c.execute("SELECT count(*) FROM board_pending_drops WHERE table_name = %s", (old,)).fetchone()[0] == 0


def test_board_problems_ignores_unbuilt_boards(conn):
    c, _ = conn
    p = LB.board_problems(c)
    assert set(p) == {"missing", "empty", "entries_empty", "retired_kept"}
