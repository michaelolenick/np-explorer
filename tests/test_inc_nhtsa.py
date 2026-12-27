"""loader.nhtsa update: only newer files, empty files refused, only differences written. No network."""
import pytest

from loader import db, nhtsa

OLD, NEW = "Sat, 26 Dec 2026 10:10:19 GMT", "Sun, 27 Dec 2026 10:09:22 GMT"


def test_plan():
    live = {f: (NEW, 5000) for f in nhtsa.FILES}
    live["inv/FLAT_INV"] = (NEW, 20)
    held = {"FLAT_CMPL": NEW, "FLAT_RCL_PRE_2010": OLD, "FLAT_RCL_POST_2010": NEW, "FLAT_INV": OLD}
    assert nhtsa.plan(live, held) == (["recalls"], ["investigations"])
    assert nhtsa.plan({f: (OLD, 5000) for f in nhtsa.FILES}, {n.split("/")[1]: NEW for n in nhtsa.FILES}) == ([], [])


def test_older_local_files_are_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(nhtsa, "RAW", tmp_path)
    (tmp_path / "FLAT_INV.date").write_text(OLD)
    with pytest.raises(RuntimeError):
        nhtsa.refuse_old_files({"FLAT_INV": NEW}, ["investigations"])
    assert nhtsa.refuse_old_files({"FLAT_INV": OLD}, ["investigations"]) == {"FLAT_INV": OLD}


def test_diff_writes_only_differences():
    conn = db.connect()
    try:
        conn.execute("CREATE TEMP TABLE c (k text PRIMARY KEY, v int)")

        def run(rows):
            out = nhtsa._diff(conn, "c", "k", "k,v", rows)
            conn.execute("DROP TABLE IF EXISTS tmp_nh")
            return out

        rows = [(str(i), i) for i in range(40)]
        assert run(rows) == (40, 0, 0)
        assert run(rows) == (0, 0, 0)
        assert run(rows[1:-1] + [("39", 0), ("new", 1)]) == (1, 1, 1)
        with pytest.raises(RuntimeError):
            run(rows[:5])
    finally:
        conn.rollback()
        conn.close()
