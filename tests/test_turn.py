"""The load queue (owner, 2026-12-27): a load that finds another running waits its turn, in order, and never skips."""
import datetime as dt
import re
from pathlib import Path

import pytest

from loader import turn

ROOT = Path(__file__).resolve().parent.parent


class Line(turn.Place):
    """A place in a queue held in memory."""
    queue: list = []

    def join(self):
        self.id = len(Line.queue) + 1
        Line.queue.append(self)
        self.state = "waiting"

    def first(self):
        return not any(p.lock == self.lock and p.id < self.id and p.state == "waiting" for p in Line.queue)

    def ahead(self):
        return ", ".join(p.name for p in Line.queue if p.lock == self.lock and p.id < self.id and p.state != "done")

    def got(self):
        self.state = "running"

    def finish(self):
        self.over, self.state = True, "done"

    def keep(self, still_held):
        pass


@pytest.fixture(autouse=True)
def empty():
    Line.queue = []


def test_in_the_order_they_asked():
    """b asked before c, so when the lock frees c does not get it, even when c looks first."""
    free, said = [False], []
    b = Line("x", "b")
    b.join()

    def sleep(s):
        free[0] = True
        if len(said) and b.state == "waiting" and len(naps) == 3:
            b.got()
            b.finish()
        naps.append(s)
    naps = []
    assert turn.wait("x", "c", lambda: "lock" if free[0] else None, lambda h: True, say=said.append, sleep=sleep, place=Line("x", "c")) == "lock"
    assert b.state == "done" and len(naps) == 4 and "behind b" in said[0] and "its turn" in said[1]


def test_a_failure_while_waiting_leaves_the_line():
    def stop(s):
        raise KeyboardInterrupt
    p = Line("x", "a")
    with pytest.raises(KeyboardInterrupt):
        turn.wait("x", "a", lambda: None, lambda h: True, say=lambda m: None, sleep=stop, place=p)
    assert p.state == "done"


def test_the_database_being_away_never_stops_a_load(monkeypatch):
    monkeypatch.setattr(turn, "_connect", lambda: (_ for _ in ()).throw(OSError("down")))
    assert turn.wait("x", "a", lambda: "lock", lambda h: False, say=lambda m: None) == "lock"


class Rows:
    def __init__(self, rows):
        self.rows = rows

    def execute(self, *a):
        return self

    def fetchall(self):
        return self.rows


def test_the_report_lines():
    from app import report
    from loader import datasets
    waited = turn.waits(Rows([("fcc boards", dt.timedelta(minutes=64), False), ("sam boards", dt.timedelta(minutes=12), True)]))
    assert waited == ["fcc boards: waited 1 h 4 min, then ran", "sam boards: still waiting, 12 min so far"]
    assert datasets.repeats(type("C", (), {"execute": lambda s, q, a=None: Rows([] if "downs" in q else [("nhtsa", 2, "HTTP 503")])})()) == [
        "nhtsa: failed 2 times in a row: HTTP 503"]
    src = Path(report.__file__).read_text()
    assert "LOADS THAT WAITED THEIR TURN" in src and "REPEAT (" in src


def test_no_loader_lock_is_taken_outside_the_queue():
    """No "already running, giving up" anywhere: a new lock must go through turn.wait."""
    text = (ROOT / "scripts/load.py").read_text() + (ROOT / "loader/boards.py").read_text() + (ROOT / "loader/db.py").read_text()
    assert text.count("turn.wait(") == 3
    assert "return 3" not in (ROOT / "scripts/load.py").read_text()
    assert 'NP_STEP="$_n" "$@"' in (ROOT / "scripts/nightly.sh").read_text()


def test_steps_keep_their_name_and_exit_code():
    import subprocess
    sh = (ROOT / "scripts/nightly.sh").read_text()
    fn = re.search(r"^src\(\) \{.*?^\}", sh, re.M | re.S)[0].replace(".venv/bin/python", "true")
    out = subprocess.run(["sh", "-c", fn + '\nsrc "a b" sh -c \'echo "$NP_STEP"; exit 9\'; echo "rc $?"'], capture_output=True, text=True).stdout
    assert out == "a b\nrc 9\n"
