"""FCC ULS incremental update: daily files, gaps, and only the differences are written (temp tables, fake files, no network)."""
import datetime as dt
import zipfile

import pytest

from loader import db, fcculs as fc


def hd(usi, status="A"):
    p = ["HD", str(usi), "", "", f"CALL{usi}", status, "IG", "01/02/2026", "", ""]
    return "|".join(p) + "\n"


def en(usi, name="Acme Radio Inc", first=""):
    p = [""] * 24
    p[0], p[1], p[5], p[7], p[8], p[16], p[17], p[22] = "EN", str(usi), "L", name, first, "Austin", "TX", "0001234567"
    return "|".join(p) + "\n"


def test_records_marks_individuals_to_drop():
    got = dict(fc.rows_of("cell", [hd(1), hd(2), hd(3)], [en(1), en(2, first="Jo")]))
    assert got[1][:3] == (1, "CALL1", "cell") and got[2] is None and 3 not in got


def test_day_without_changes(tmp_path):
    z = tmp_path / "d.zip"
    with zipfile.ZipFile(z, "w") as f:
        f.writestr("counts", "x")
    assert list(fc.read_zip("cell", z)) == []


def test_pending_and_gaps():
    t = lambda d, h=8: dt.datetime(2026, 12, d, h)                                                      # noqa: E731
    days = {"l_cl_mon.zip": t(22), "l_cl_tue.zip": t(23), "l_cl_sun.zip": t(21), "l_lp_tue.zip": t(23), "l_cl_wed.zip": t(17)}
    assert [f for _, f in fc.pending("cell", days, t(20, 11))] == ["l_cl_sun.zip", "l_cl_mon.zip", "l_cl_tue.zip"]
    assert fc.pending("cell", days, t(23)) == []
    assert fc.pending("cell", days, t(19)) is None and fc.pending("cell", days, None) is None


def test_http_date_round_trip():
    assert fc._http(fc._eastern("Sun, 27 Dec 2026 15:03:45 GMT")) == "Sun, 27 Dec 2026 15:03:45 GMT"


def test_apply_writes_only_differences():
    try:
        conn = db.connect()
    except Exception:
        pytest.skip("no database")
    with conn:
        conn.execute("CREATE TEMP TABLE t_lic (LIKE fcc.licenses INCLUDING ALL)")
        first = list(fc.rows_of("cell", [hd(1), hd(2), hd(3)], [en(1), en(2), en(3)]))
        assert fc.apply(conn, "cell", first, "t_lic") == {"deleted": 0, "changed": 0, "added": 3}
        assert fc.apply(conn, "cell", first, "t_lic") == {"deleted": 0, "changed": 0, "added": 0}
        day = list(fc.rows_of("cell", [hd(1, "C"), hd(2), hd(4)], [en(1), en(2, first="Jo"), en(4)]))
        assert fc.apply(conn, "cell", day, "t_lic") == {"deleted": 1, "changed": 1, "added": 1}
        whole = [r for r in day if r[1] is not None] + [r for r in first if r[0] == 3]
        assert fc.apply(conn, "cell", whole[:-1], "t_lic", full=False)["deleted"] == 0
        with pytest.raises(RuntimeError):
            fc.apply(conn, "cell", whole[:1], "t_lic", full=True)
        conn.rollback()
