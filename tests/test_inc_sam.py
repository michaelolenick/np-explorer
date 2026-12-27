"""loader/sam.py incremental: the database, not the disk, says what is loaded."""
import pytest

from loader import sam


class Conn:
    def __init__(self, stamps):
        self.stamps, self.marks = stamps, []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def commit(self):
        pass

    def execute(self, sql, p=None):
        row = None
        if sql.startswith("SELECT source_date"):
            row = (self.stamps[p[0]],) if p[0] in self.stamps else None
        elif sql.startswith("INSERT INTO sam.loads"):
            self.marks.append((p[0], p[2]))
        return type("R", (), {"fetchone": lambda s: row})()


def test_nothing_new_is_checked_not_downloaded(monkeypatch, tmp_path):
    conn = Conn({"entities": "20261206"})
    monkeypatch.setattr(sam, "RAW", tmp_path)
    monkeypatch.setattr(sam.db, "connect", lambda: conn)
    monkeypatch.setattr(sam, "latest", lambda status=print: "SAM_PUBLIC_UTF-8_MONTHLY_V2_20261206.ZIP")
    monkeypatch.setattr(sam.fetch, "download", lambda *a, **k: pytest.fail("downloaded"))
    assert sam.download() is False
    assert conn.marks == [("checked", "20261206")]


def test_old_file_on_disk_is_never_loaded(monkeypatch, tmp_path):
    (tmp_path / "SAM_PUBLIC_UTF-8_MONTHLY_V2_20261101.dat").write_text("")
    monkeypatch.setattr(sam, "RAW", tmp_path)
    monkeypatch.setattr(sam.db, "connect", lambda: Conn({"entities": "20261206"}))
    monkeypatch.setattr(sam.db, "write_differences", lambda *a, **k: pytest.fail("wrote"))
    assert sam.load() is False
    assert sam.load(force=True) is False


def test_unique_keeps_the_first_row_per_uei():
    assert list(sam.unique([("A", 1), ("B", 2), ("A", 3)])) == [("A", 1), ("B", 2)]
