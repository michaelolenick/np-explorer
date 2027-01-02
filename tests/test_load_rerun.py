"""A load that failed at night and worked later that day is not reported as stalled (owner, 2026-12-28)."""
import datetime as dt
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
UTC = dt.timezone.utc
NIGHT = dt.datetime(2026, 12, 27, 7, 30, tzinfo=UTC)


def _script(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Conn:
    def __init__(self, register, boards):
        self.register, self.boards = register, boards

    def execute(self, sql, args):
        if "dataset_updates" in sql:
            self.rows = [r for r in self.register if r["step"] in args[0]]
        else:
            got = [self.boards[s] for s in args[0] if s in self.boards]
            self.rows = [{"n": len(got), "oldest": min(got, default=None)}]
        return self

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0]


def test_every_board_must_be_newer_than_the_failure():
    h = _script("health")
    slugs = h.board_steps()["device boards"]
    assert len(slugs) == 4 and len(h.board_steps()) > 15
    noon, before = NIGHT + dt.timedelta(hours=6), NIGHT - dt.timedelta(hours=20)
    queued = [{"step": "device boards", "checked": noon, "failed": None}]              # ended well, but only queued its boards
    assert h.put_right(["device boards"], NIGHT, Conn([], dict.fromkeys(slugs, noon))) == {"device boards": noon}
    assert h.put_right(["device boards"], NIGHT, Conn(queued, {**dict.fromkeys(slugs, noon), slugs[0]: before})) == {}
    assert h.put_right(["device boards"], NIGHT, Conn(queued, dict.fromkeys(slugs[1:], noon))) == {}


def test_other_loads_by_the_register():
    h = _script("health")
    ok, bad = NIGHT + dt.timedelta(hours=5), NIGHT + dt.timedelta(hours=2)
    assert h.put_right(["fcc uls"], NIGHT, Conn([{"step": "fcc uls", "checked": ok, "failed": bad}], {})) == {"fcc uls": ok}
    assert h.put_right(["fcc uls"], NIGHT, Conn([{"step": "fcc uls", "checked": bad, "failed": ok}], {})) == {}
    assert h.put_right(["fcc uls"], NIGHT, Conn([], {})) == {}
    assert h.put_right(["nhtsa"], NIGHT, Conn([{"step": "nhtsa", "checked": None, "failed": bad, "down_tried": ok}], {})) == {"nhtsa": ok}


def test_the_site_check_and_the_text_drop_what_was_rerun(tmp_path, monkeypatch):
    d = _script("daily_text")
    h = d.watch_loads
    log = tmp_path / "nightly.log"
    monkeypatch.setattr(h, "LOGS", tmp_path)
    log.write_text("=== nightly run 2026-12-27 07:30 UTC ===\ndevice boards failed (exit 3): \nsam boards failed (exit 3): \n")
    seen = []
    monkeypatch.setattr(h, "put_right", lambda names, since, conn=None: seen.append(since) or {n: NIGHT + dt.timedelta(hours=12) for n in names if n == "device boards"})
    checks = {c.key: c for c in h.check_loads()}
    assert checks["load device boards"].ok and not checks["load sam boards"].ok and seen == [NIGHT]
    line = "- STUCK, failing 1 nights in a row since 2026-12-27: Nightly load: {0}: {0} failed (exit 3):   [data]\n  Repair: none available, needs a person"
    other = "- STUCK, failing 1 nights in a row since 2026-12-27: Nightly loads: other errors: x failed   [data]"
    body = "\n".join(["9 STUCK", "", line.format("device boards"), line.format("sam boards"), other])
    left = d.still_broken(body, NIGHT, list(checks.values()))
    assert "sam boards" in left and "device boards" not in left and "other errors" not in left
    same = h.Check("load other x", "Nightly loads: other errors", False, "x failed   [data] again", kind="data")
    assert "other errors" in d.still_broken(body, NIGHT, [same])


def test_a_named_load_that_ran_again_is_not_texted(tmp_path, monkeypatch):
    """2027-01-02: seven loads of the 53 in the 7:13 text had already run again."""
    h = _script("health")
    (tmp_path / "nightly.log").write_text("=== nightly run 2027-01-02 07:30 UTC ===\nepa failed (exit 1): lost the connection\nferc failed (exit 1): x\n")
    monkeypatch.setattr(h, "LOGS", tmp_path)
    when = dt.datetime(2027, 1, 2, 13, 21, tzinfo=dt.timezone.utc)
    monkeypatch.setattr(h, "put_right", lambda names, since, conn=None: {n: when for n in names if n == "epa"})
    got = {c.key: c for c in h.check_loads()}
    assert got["load epa"].ok and "worked again Jan 2 07:21" in got["load epa"].detail and not got["load ferc"].ok
