"""loader/xlinks.merge: the nightly rebuild writes only the rows that differ, and never locks readers out of xlinks (the TRUNCATE
it replaced hung every person and organization page for 8 minutes, 2026-12-24). Runs in a throwaway schema, not on the live table."""
import os
import re

import pytest

from loader import db, xlinks

SCHEMA = f"test_xlinks_merge_{os.getpid()}"
COLS = "src_kind, src_key, src_name, src_state, dst_kind, dst_key, dst_name, how, linker, added"
OLD = "2026-01-01"


def _connect():
    c = db.connect()
    c.execute(f"SET search_path = {SCHEMA}")
    c.commit()
    return c


@pytest.fixture
def conn():
    with db.connect() as c:
        c.execute(f"CREATE SCHEMA {SCHEMA}")
        for t in ("xlinks", "xlinks_new"):
            c.execute(f"CREATE TABLE {SCHEMA}.{t} (LIKE public.xlinks INCLUDING ALL)")
        c.commit()
    with _connect() as c:
        yield c
        c.rollback()
        c.execute("DROP TABLE IF EXISTS xlinks_new")
        c.execute("DROP TABLE xlinks")
        c.execute(f"DROP SCHEMA {SCHEMA}")
        c.commit()


def _row(conn, table, key, name="A", linker=None, added=OLD):
    conn.execute(f"INSERT INTO {table} ({COLS}) VALUES ('biz', %s, %s, NULL, 'org', '1', 'Org', 'name', %s, %s)", (key, name, linker, added))


class Spy:
    """The connection, calling `check` just before the first commit, while merge still holds its locks."""

    def __init__(self, conn, check):
        self.conn, self.check = conn, check

    def execute(self, *a):
        return self.conn.execute(*a)

    def commit(self):
        if self.check:
            check, self.check = self.check, None
            check()
        self.conn.commit()


def test_merge_writes_only_differences_and_never_blocks_readers(conn):
    for key, name, linker in (("same", "A", None), ("gone", "A", None), ("changed", "A", None), ("engine", "A", "xref:x")):
        _row(conn, "xlinks", key, name, linker)
    for key, name in (("same", "A"), ("changed", "B"), ("new", "A")):
        _row(conn, "xlinks_new", key, name, added="2026-12-24")
    conn.commit()
    seen = []

    def read_during():
        with _connect() as reader:
            reader.execute("SET lock_timeout = '1s'")
            seen.extend(r[0] for r in reader.execute("SELECT src_key FROM xlinks ORDER BY 1").fetchall())

    assert xlinks.merge(Spy(conn, read_during)) == (1, 2)
    assert seen == ["changed", "engine", "gone", "same"]          # the old rows, read without waiting
    rows = {r[0]: (r[1], r[2], str(r[3])[:10]) for r in conn.execute("SELECT src_key, src_name, linker, added FROM xlinks").fetchall()}
    assert rows["same"][2] <= OLD and rows["changed"][0] == "B" and rows["engine"][1] == "xref:x"
    assert sorted(rows) == ["changed", "engine", "new", "same"]
    assert conn.execute("SELECT to_regclass('xlinks_new')").fetchone()[0] is None


def test_the_rebuild_never_truncates_the_live_links():
    src = open(xlinks.__file__).read()
    assert not re.search(r'swap_table\(conn, "xlinks"\)|TRUNCATE xlinks', src)
