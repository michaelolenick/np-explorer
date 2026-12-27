"""loader.fdic update: differences only, removals only inside the list that is complete; a fake API, TEMP tables."""
import pytest

from loader import db, fdic


def test_apply_writes_only_differences():
    conn = db.connect()
    try:
        conn.execute("CREATE TEMP TABLE b (y int, k int, v text, PRIMARY KEY (y, k))")
        run = lambda rows, **kw: fdic.apply(conn, "b", ("y", "k"), "y,k,v", rows, **kw)
        rows = [(1, i, "a") for i in range(10)] + [(2, 1, "a")]
        assert run(rows) == (11, 0)
        assert run(rows) == (0, 0)
        assert run([(1, i, "a") for i in range(1, 10)] + [(1, 3, "dup"), (1, None, "x")], scope="y = %s", params=(1,)) == (0, 1)
        with pytest.raises(RuntimeError):
            run([(1, 1, "a")], scope="y = 1")            # a cut off answer removes nothing
        assert conn.execute("SELECT count(*) FROM b").fetchone()[0] == 10
    finally:
        conn.rollback()
        conn.close()


def test_same_index_reads_nothing(monkeypatch):
    asked = []

    def fake(endpoint, **kw):
        asked.append((endpoint, kw["limit"]))
        return {"meta": {"index": {"name": f"{endpoint}_1"}}}

    monkeypatch.setattr(fdic, "_get", fake)

    class Conn:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def execute(self, sql, *a):
            return self

        def fetchall(self):
            return [(n, f"{n}_1") for n in fdic.ENDPOINTS]

        def commit(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(fdic.db, "connect", lambda: Conn())
    monkeypatch.setattr(fdic.db, "only_one", lambda name: Conn())
    assert fdic.update(status=lambda m: None) == 9
    assert asked == [(n, 1) for n in fdic.ENDPOINTS]
