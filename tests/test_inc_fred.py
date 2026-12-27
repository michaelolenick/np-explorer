"""loader.fred update: FRED's update list decides what is fetched; only different rows are written. Fake source."""
import datetime as dt

from loader import db, fred


class Feed:
    def __init__(self, items):
        self.items, self.calls = items, []

    def api(self, path, **kw):
        self.calls.append((path, kw["offset"]))
        return {"count": len(self.items), "seriess": self.items[kw["offset"]:kw["offset"] + 2]}


ITEMS = [{"id": "C", "last_updated": "2026-12-27 07:00:00-06"}, {"id": "B", "last_updated": "2026-12-20 07:00:00-06"},
         {"id": "A", "last_updated": "2026-12-15 07:00:00-06"}]


def test_updates_stop_at_the_mark(monkeypatch):
    monkeypatch.setattr(fred, "PAGE", 2)
    f = Feed(ITEMS)
    got, oldest, reached = fred.updates_since(f, dt.datetime(2026, 12, 16, tzinfo=dt.timezone.utc))
    assert list(got) == ["C", "B"] and reached
    got, oldest, reached = fred.updates_since(f, dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc))
    assert list(got) == ["C", "B", "A"] and not reached and oldest.day == 15


def test_only_series_updated_since():
    t = lambda d: dt.datetime(2026, 12, d, 18, tzinfo=dt.timezone.utc)
    held = {"C": (t(20), t(21)), "B": (t(20), t(21))}
    assert fred.changed_series(held, {x["id"]: x for x in ITEMS}, first=False) == ["C"]     # A is not ours, B unchanged


def test_store_writes_only_differences():
    conn = db.connect()
    try:
        conn.execute("CREATE TEMP TABLE s_observations (LIKE fred.observations INCLUDING INDEXES)")
        conn.execute("CREATE TEMP TABLE s_loads (LIKE fred.loads INCLUDING INDEXES)")

        class Shadow:
            def execute(self, sql, *a):
                return conn.execute(sql.replace("fred.", "pg_temp.s_"), *a)

            def cursor(self):
                cur = conn.cursor()

                class C:
                    rowcount = property(lambda _: cur.rowcount)

                    def executemany(_, sql, rows):
                        cur.executemany(sql.replace("fred.", "pg_temp.s_"), rows)
                return C()

            def commit(self):
                pass

        sh = Shadow()
        obs = [("2026-01-01", 1.0), ("2026-02-01", 2.0)]
        assert fred.store_observations(sh, "X", obs, "api") == 2
        assert fred.store_observations(sh, "X", obs, "api") == 0
        assert fred.store_observations(sh, "X", [("2026-01-01", 1.5)], "api", "2026-01-01") == 2     # one revised, one withdrawn
        assert conn.execute("SELECT n_obs FROM s_loads").fetchone()[0] == 1
    finally:
        conn.rollback()
        conn.close()


def test_sync_writes_only_differences():
    conn = db.connect()
    try:
        conn.execute("CREATE TEMP TABLE have (k int, v int)")
        conn.execute("INSERT INTO have VALUES (1, 1), (2, 2), (3, 3)")
        assert fred._sync(conn, "have", ("k",), "SELECT * FROM (VALUES (1, 1), (2, 5), (4, 4)) a(k, v)") == 4   # 2 and 3 out, 2 and 4 in
        assert fred._sync(conn, "have", ("k",), "SELECT 1 AS k, 9 AS v", within="k = 1") == 2
        assert conn.execute("SELECT * FROM have ORDER BY k").fetchall() == [(1, 9), (2, 5), (4, 4)]
    finally:
        conn.rollback()
        conn.close()
