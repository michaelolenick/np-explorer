"""The load queue (owner, 2027-01-02): 3 at once, in order, spread over the window, none around 8 in the morning Eastern, tried again when they fail."""
import datetime as dt
import importlib.util
import io
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_s = importlib.util.spec_from_file_location("night_queue", ROOT / "scripts/night_queue.py")
q = importlib.util.module_from_spec(_s)
_s.loader.exec_module(q)
SUN, MON = dt.date(2027, 1, 3), dt.date(2027, 1, 4)


class Proc:
    def __init__(self, ends, clock):
        self.ends, self.clock = ends, clock

    def poll(self):
        return 0 if self.clock() >= self.ends else None


def night(tmp_path, monkeypatch, items, day, took, downs=()):
    """Runs the queue on a made-up clock. Returns [(job, start, end)], and what it printed."""
    now = [q.at(day, dt.time(1, 30))]
    clock = lambda: now[0]                                        # noqa: E731
    ran, out = [], io.StringIO()
    monkeypatch.setattr(q, "LOGS", tmp_path)
    monkeypatch.setattr(q, "TIMES", tmp_path / "t.json")
    monkeypatch.setattr(q, "times", lambda: dict(took))

    def sleep(s):
        now[0] += dt.timedelta(seconds=max(s, 20))

    def start(j, log, began, slot):
        end = clock() + dt.timedelta(minutes=took.get(j.id, j.min))
        ran.append((j, clock(), end))
        log.write_text("")
        return Proc(end, clock)
    up = lambda: not any(a <= clock().time() < b for a, b in downs)      # noqa: E731
    q.run([j for j in items if q.due_today(j, day)], now[0], clock=clock, sleep=sleep, up=up, start_job=start, slots=lambda: io.StringIO(), out=out)
    return ran, out.getvalue()


def check(ran):
    for j, a, b in ran:
        others = [(k, c, d) for k, c, d in ran if k is not j and c <= a < d]
        assert len(others) < q.CAP, (j.id, a)
        assert not any(k.use & j.use for k, _, _ in others), (j.id, [k.id for k, _, _ in others])
        for k, _, d in ran:
            assert k.id not in j.after or d <= a, f"{j.id} started before {k.id} ended"
        assert not (a.time() < q.QUIET[1] and b.time() > q.QUIET[0] and a.date() == b.date() and a.hour >= 1), (j.id, a, b)


def test_every_night_of_the_week_keeps_the_rules(tmp_path, monkeypatch):
    items = q.jobs()
    for day in (SUN, MON):
        ran, _ = night(tmp_path, monkeypatch, items, day, {})
        check(ran)
        assert len(ran) == len([j for j in items if q.due_today(j, day)])
        first = [a for _, a, _ in ran if a < ran[0][1] + dt.timedelta(minutes=30)]
        assert len(first) <= 8                                    # not all at the start
    hours = {a.hour for _, a, _ in night(tmp_path, monkeypatch, items, SUN, {})[0]}
    assert len(hours) >= 16                                       # the weekend: all day
    evening = [a for j, a, _ in night(tmp_path, monkeypatch, items, MON, {})[0] if j.part == "evening"]
    assert all(q.EVENING[0] <= a.time() for a in evening)


def test_a_night_twice_as_long_still_keeps_clear_of_the_morning(tmp_path, monkeypatch):
    items = q.jobs()
    ran, _ = night(tmp_path, monkeypatch, items, MON, {j.id: j.min * 2 for j in items})
    check(ran)


def test_a_database_restart_stops_nothing(tmp_path, monkeypatch):
    """2027-01-02: down from 3:00 to 3:04, and 40 loads failed against it one after the other."""
    ran, said = night(tmp_path, monkeypatch, q.jobs(), MON, {}, downs=[(dt.time(3, 0), dt.time(3, 10))])
    assert not any(dt.time(3, 0) <= a.time() < dt.time(3, 10) for _, a, _ in ran)
    assert "loads wait for it" in said and "answers again" in said and "failed" not in said


def test_the_list_is_sound():
    items = q.jobs()
    ids = [j.id for j in items]
    assert len(ids) == len(set(ids)) > 60
    for i, j in enumerate(items):
        assert all(a in ids[:i] for a in j.after), j.id
        assert subprocess.run(["sh", "-n", "-c", j.line]).returncode == 0, j.id
    by = {j.id: j for j in items}
    assert {"gdelt daily", "usasub"} <= set(by["xlinks"].after) and "xlinks" in by["xref sweep"].after      # cross-references after their sources
    assert set(by["load check"].after) == set(ids[:ids.index("load check")])
    assert "leaderboards" in by["sbir"].use and "leaderboards" in by["irs nightly"].use


SRC = re.search(r"^src\(\) \{.*?^\}", (ROOT / "scripts/nightly.sh").read_text(), re.M | re.S)[0].replace(".venv/bin/python", "true")


def sh(tmp_path, line, **env):
    return subprocess.run(["sh", "-c", SRC + "\n" + line], cwd=tmp_path, capture_output=True, text=True, env={"PATH": "/usr/bin:/bin", "NP_BACKOFF": "0", **env})


def test_a_failed_load_is_tried_again(tmp_path):
    line = 'src "cups" sh -c \'echo x >> n; echo "Traceback (most recent call last)" >&2; [ $(wc -l < n) -ge 3 ]\'; echo "rc $?"'
    r = sh(tmp_path, line, NP_TRIES="4")
    assert r.stdout == "rc 0\n" and r.stderr.count("backing off before retry") == 2 and "failed (exit" not in r.stderr
    keep, tries = q.split_tries(r.stderr)
    assert keep.count("Traceback") == 1 and tries.count("Traceback") == 2       # only the last try is in the night's log
    (tmp_path / "n").unlink()
    r = sh(tmp_path, 'src "cups" sh -c "echo x >> n; exit 1"', NP_TRIES="4")
    assert (tmp_path / "n").read_text() == "x\n" * 4 and "cups failed (exit 1)" in r.stderr
    for name, tries in (("fsis recalls", "4"), ("cups", "1")):                  # one request a night; and a retry by hand is one try
        (tmp_path / "n").unlink()
        sh(tmp_path, f'src "{name}" sh -c "echo x >> n; exit 1"', NP_TRIES=tries)
        assert (tmp_path / "n").read_text() == "x\n"


def test_nothing_new_and_source_down_are_not_tried_again(tmp_path):
    for body in ("exit 9", "echo source down: x >&2; exit 1"):
        assert "retry 2" not in sh(tmp_path, f'src "cups" sh -c "{body}"', NP_TRIES="4").stderr


def test_every_scheduled_load_goes_through_the_queue():
    for f, n in (("np-funders", 3), ("np-student-loans", 1), ("np-ideas", 1)):
        assert (ROOT / "deploy/cron" / f).read_text().count("night_queue.py slot .") + (ROOT / "deploy/cron" / f).read_text().count("night_queue.py slot sh") == n, f
    assert "night_queue.py slot" in (ROOT / "scripts/retry_sources.sh").read_text()


def test_the_text_says_the_cause_not_fifty_names():
    from app.load_why import grouped
    said = grouped([(f"load {i}", "lost the database connection") for i in range(53)])
    assert said == ["53 loads (" + ", ".join(f"load {i}" for i in range(8)) + " and 45 more) failed last night: lost the database connection"]
