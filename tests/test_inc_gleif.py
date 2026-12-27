"""GLEIF incremental update: delta choice, and only the differences are written (temp tables, fake files, no network)."""
import io
import zipfile

import pytest

from loader import db, gleif


def test_pick_delta():
    hwm = "2026-12-01 08:00:00"
    assert gleif.pick_delta(None, hwm) == "full"
    assert gleif.pick_delta(hwm, hwm) is None
    assert gleif.pick_delta(hwm, "2026-12-02 08:00:00") == "LastDay"
    assert gleif.pick_delta(hwm, "2026-12-02 16:00:00") == "LastWeek"
    assert gleif.pick_delta(hwm, "2026-12-30 08:00:00") == "LastMonth"
    assert gleif.pick_delta(hwm, "2027-02-01 08:00:00") == "full"


def test_rows_marks_deleted(tmp_path):
    z = tmp_path / "d.zip"
    with zipfile.ZipFile(z, "w") as f:
        f.writestr("d.csv", "Relationship.StartNode.NodeID,Relationship.EndNode.NodeID,Relationship.RelationshipType,"
                            "Relationship.RelationshipStatus,DeletedAt\nA,B,T,ACTIVE,\nC,D,T,,2026-01-01T00:00:00Z\n")
    assert list(gleif.rows(z, gleif.REL)) == [["A", "B", "T", "ACTIVE", False], ["C", "D", "T", None, True]]


def test_merge_writes_only_differences():
    try:
        conn = db.connect()
    except Exception:
        pytest.skip("no database")
    with conn:
        conn.execute("CREATE TEMP TABLE t_rel (child text, status text)")
        conn.execute("CREATE TEMP TABLE touched (k text)")
        conn.execute("INSERT INTO t_rel VALUES ('same','a'), ('edit','a'), ('dead','a'), ('other','a')")
        delta = [["same", "a", False], ["edit", "b", False], ["dead", "a", True], ["new", "a", False]]
        out = gleif.merge(conn, "t_rel", ["child", "status"], ["child"], delta, False, "touched")
        assert (out["added"], out["changed"], out["deleted"]) == (1, 1, 1)
        assert sorted(r[0] for r in conn.execute("SELECT k FROM touched")) == ["dead", "edit", "new"]
        again = gleif.merge(conn, "t_rel", ["child", "status"], ["child"], delta, False)
        assert (again["added"], again["changed"], again["deleted"]) == (0, 0, 0)
        whole = [["same", "a", False], ["edit", "b", False], ["new", "a", False], ["x1", "a", False]]
        assert gleif.merge(conn, "t_rel", ["child", "status"], ["child"], whole, True)["deleted"] == 1
        with pytest.raises(RuntimeError):
            gleif.merge(conn, "t_rel", ["child", "status"], ["child"], whole[:1], True)
        conn.rollback()
