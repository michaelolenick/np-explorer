import datetime as dt
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import backup as B  # noqa: E402
import restore_test as R  # noqa: E402
import security_watch as S  # noqa: E402

NOW = dt.datetime(2027, 1, 10, 13, tzinfo=dt.timezone.utc)


def _store(monkeypatch, runs, files=("2027-01-10T0500",)):
    monkeypatch.setattr(B, "vault", lambda c: c)
    monkeypatch.setattr(B, "last", lambda box, kind=None: next((r for r in reversed(runs) if not kind or r["kind"] == kind), None))
    monkeypatch.setattr(B, "runs", lambda box: [f"{h}/{f}/manifest.json" for h in ("np-explorer-vm", "np-explorer-dev") for f in files])


def _run(kind, day, failed=()):
    return {"kind": kind, "started": f"2027-01-{day:02d}T04:00:00+00:00", "failed": list(failed)}


def test_good_backups_raise_nothing(monkeypatch):
    _store(monkeypatch, [_run("full", 9), _run("changes", 10)])
    assert B.problems(NOW) == []


def test_missing_and_failed_backups_are_said(monkeypatch):
    _store(monkeypatch, [_run("full", 1), _run("changes", 8, ["public.x: broken"])], ("2027-01-02T0500",))
    p = "\n".join(B.problems(NOW))
    assert "no database backup in the last day" in p and "no full database backup" in p and "public.x" in p and p.count("code and settings") == 2
    _store(monkeypatch, [])
    assert "no database backup" in B.problems(NOW)[0]


def test_new_keys_and_users():
    was = {"SSH key": ["a"], "user with a login": ["root"]}
    assert S.new_access(was, {"SSH key": ["a", "b"], "user with a login": ["root", "eve"]}) == ["new SSH key: b", "new user with a login: eve"]
    assert S.new_access(None, was) == []


def test_mass_changes():
    was = {str(i): [1, 1] for i in range(100)}
    assert S.file_changes("r", was, {**was, "new": [1, 1]}) == []
    assert "deleted" in S.file_changes("r", was, {str(i): [1, 1] for i in range(80)})[0]
    assert "changed" in S.file_changes("r", was, {k: [2, 2] for k in was})[0]
    assert S.table_losses({"t": {"rows": 200_000}, "u": {"rows": 10}}, {"t": {"rows": 100}}) == ["database table t: 200,000 rows, now 100"]


def test_traffic():
    assert S.traffic(60, 24, [60, 55, 70]) == [] and S.traffic(400, 24, [60, 55, 70]) and S.traffic(400, 24, []) == []


def test_restore_reads_pg_dumps_sections():
    sql = "\\restrict x\nSET a;\n--\n-- Name: i; Type: INDEX; Schema: public; Owner: -\n--\n\nCREATE INDEX i ON t (a);\n\n\n--\n-- Name: k; Type: FK CONSTRAINT; Schema: public; Owner: -\n--\n\nALTER x;\n"
    assert [(k, s.strip()) for k, s in R.statements(sql)] == [("INDEX", "CREATE INDEX i ON t (a);"), ("FK CONSTRAINT", "ALTER x;")]


def test_a_cut_off_dump_is_never_saved():
    import os

    class Box:
        def upload_blob(self, name, data, **k):
            while len(data.read(1000)) == 1000:
                pass
            self.saved = True
    box = Box()
    try:
        B.stream(box, "x", ["sh", "-c", "seq 1 100000; echo broke >&2; exit 3"], dict(os.environ))
        raise AssertionError("saved")
    except RuntimeError as e:
        assert "broke" in str(e) and not hasattr(box, "saved")
    assert B.stream(box, "x", ["seq", "1", "1000"], dict(os.environ), True)["rows"] == 1000


def test_a_restore_can_find_the_functions_that_computed_columns_use():
    import restore_test as R
    out = R.readable("\\restrict abc\nSELECT pg_catalog.set_config('search_path', '', false);\nCREATE TABLE public.a (b int);\n")
    assert "'search_path', 'public'" in out and "restrict" not in out and "CREATE TABLE public.a" in out
