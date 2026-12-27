"""loader/usasub.py update: asks only for what was modified since the last update."""
import datetime as dt

from loader import usasub as u


class Conn:
    def __init__(self, windows):
        self.windows, self.saved = windows, []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def commit(self):
        pass

    def execute(self, sql, p=None):
        row = None
        if "split_part" in sql:
            ends = [w.split("..")[1] for w in self.windows if w.startswith("modified:")]
            row = (max(ends) if ends else None,)
        elif "max(loaded)" in sql:
            row = (dt.datetime(2026, 12, 27, 10, 16),)
        elif sql.lstrip().startswith("INSERT INTO usasub.loads"):
            self.saved.append(p)
        return type("R", (), {"fetchone": lambda s: row})()


def test_since():
    assert u.since(Conn([])) == dt.date(2026, 12, 27)
    assert u.since(Conn(["2026-12-01..2026-12-31", "modified:2026-12-20..2027-01-03"])) == dt.date(2027, 1, 3)


def test_nothing_new_is_recorded_and_exits_9(monkeypatch, tmp_path):
    conn, asked = Conn(["modified:2026-12-20..2026-12-27"]), []
    path = tmp_path / "x.zip"
    path.write_text("")
    monkeypatch.setattr(u.db, "connect", lambda: conn)
    monkeypatch.setattr(u.db, "only_one", lambda name: type("L", (), {"close": lambda s: None})())
    monkeypatch.setattr(u, "request_window", lambda a, b, date_type: asked.append((a, date_type)) or path)
    monkeypatch.setattr(u, "load_zip", lambda p, changed: changed.append(0) or 12)
    monkeypatch.setattr(u, "summarize", lambda status: (_ for _ in ()).throw(AssertionError("summarized")))
    assert u.update(status=lambda m: None) == 9
    assert asked == [(dt.date(2026, 12, 24), "last_modified_date")]
    assert conn.saved and conn.saved[0][0].startswith("modified:2026-12-24..") and conn.saved[0][1] == 0
