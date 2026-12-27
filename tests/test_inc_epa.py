"""loader.epa update: only newer files, only differing keys rewritten. No network."""
from loader import db, epa

OLD, NEW = "Sun, 13 Dec 2026 10:00:00 GMT", "Sun, 20 Dec 2026 17:39:07 GMT"


def test_newer():
    live = {"echo_exporter": (NEW, 5000), "case_downloads": (OLD, 5000)}
    assert epa.newer(live, {}) == ["echo_exporter", "case_downloads"]
    assert epa.newer(live, {"echo_exporter": OLD, "case_downloads": NEW}) == ["echo_exporter"]
    assert epa.newer(live, {"echo_exporter": NEW, "case_downloads": OLD}) == []


def test_sync_rewrites_only_differing_keys():
    conn = db.connect()
    try:
        conn.execute("CREATE TEMP TABLE have (k text, v int)")
        conn.execute("CREATE TEMP TABLE want (k text, v int)")
        conn.execute("INSERT INTO have VALUES ('a', 1), ('a', 2), ('b', 3), ('c', 4), (NULL, 5)")
        conn.execute("INSERT INTO want VALUES ('a', 2), ('a', 1), ('b', 9), ('d', 6), (NULL, 5)")
        conn.commit = lambda: None
        assert epa.sync(conn, "have", "want", "k") == (2, 2)          # b and c out, b and d in
        assert epa.sync(conn, "have", "want", "k") == (0, 0)
        assert conn.execute("SELECT count(*) FROM have").fetchone()[0] == 5
    finally:
        conn.rollback()
        conn.close()
