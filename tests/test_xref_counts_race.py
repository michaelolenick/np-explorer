"""xref_counts is rewritten by several jobs at once. The UK charities nightly died on 2026-12-17 with
'duplicate key value violates unique constraint xref_counts_pkey (fara_principal, uk_charity, uk:fara_principal)': the weekly/2-hourly
xref sweep (refresh_counts) and the UK publisher each did DELETE then INSERT, saw no row, and both inserted. loader.xref.replace_counts
takes one advisory lock and upserts. Rows here carry linker 'test:cnt...' and are deleted afterwards."""
import threading
import time

import psycopg
import pytest

from app.config import DATABASE_URL
from loader import xref

SEL = "SELECT 'a_kind', 'b_kind', %s, 'test rule', 1::bigint, 1::bigint, now()"


@pytest.fixture(autouse=True)
def clean():
    def wipe():
        with psycopg.connect(DATABASE_URL, autocommit=True) as c:
            c.execute("DELETE FROM xref_counts WHERE linker LIKE 'test:cnt%'")
    wipe()
    yield
    wipe()


def _race(first, second):
    """`first` starts and holds its transaction open for a moment; `second` starts meanwhile. Returns second's exception (or None)."""
    started = threading.Event()
    err = {}

    def holder():
        with psycopg.connect(DATABASE_URL) as c:
            first(c)
            started.set()
            time.sleep(1.0)
            c.commit()
    t = threading.Thread(target=holder)
    t.start()
    started.wait(10)
    try:
        with psycopg.connect(DATABASE_URL) as c:
            second(c)
            c.commit()
    except Exception as e:  # noqa: BLE001
        err["e"] = e
    t.join()
    return err.get("e")


def test_the_old_delete_then_insert_collided_two_writers():
    """The reproduction: two writers with the old pattern -> UniqueViolation in the second."""
    def old(c):
        c.execute("DELETE FROM xref_counts WHERE linker LIKE 'test:cnt%'")
        c.execute("INSERT INTO xref_counts (src_kind, dst_kind, linker, rule, n, sources, built) " + SEL % "'test:cnt_old'")
    assert isinstance(_race(old, old), psycopg.errors.UniqueViolation)


def test_replace_counts_survives_a_concurrent_writer():
    def new(c):
        xref.replace_counts(c, "test:cnt%", SEL % "'test:cnt_new'")
    assert _race(new, new) is None
    with psycopg.connect(DATABASE_URL) as c:
        assert c.execute("SELECT count(*) FROM xref_counts WHERE linker = 'test:cnt_new'").fetchone()[0] == 1


def test_replace_counts_replaces_only_its_own_prefix():
    with psycopg.connect(DATABASE_URL) as c:
        xref.replace_counts(c, "test:cnt%", SEL % "'test:cnt_a'")
        xref.replace_counts(c, "test:cnt%", SEL % "'test:cnt_b'")
        c.commit()
        assert [r[0] for r in c.execute("SELECT linker FROM xref_counts WHERE linker LIKE 'test:cnt%'").fetchall()] == ["test:cnt_b"]
