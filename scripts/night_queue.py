#!/usr/bin/env python3
"""The load queue's runner (owner, 2027-01-02: at most 3 or 4 loads at once, in order of what needs what, spread over the whole window, none of them
running 8:00 to 8:30 in the morning Eastern, each tried again when it fails).

The jobs are the lines of scripts/nightly.sh between QUEUE and QUEUE, one job a line, each under a "#@" line that says what it needs:
  after=a,b    starts when those jobs have ended (well or not); after=* = every job above it in the list
  use=x        two jobs that use the same thing never run together (the same site, the same tables)
  part=evening weekdays: in the evening window instead of the night one
  by=HH:MM     released no later than this (Central), whatever the spacing says
  min=N        minutes it is expected to take, until the real times are known (TIMES, the last run of each job)
  id=x         a name for after=, when two jobs share one
Spacing: every job is released at its own share of the window, by the minutes of the jobs before it. A job whose expected end falls in the quiet half
hour waits until it is over. Nothing starts while the database does not answer: on 2027-01-02 it restarted for four minutes at 3 in the morning and 40 loads,
one after the other, failed against it within seconds.

  python scripts/night_queue.py run               tonight's queue (scripts/nightly.sh, from cron)
  python scripts/night_queue.py run --only a,b --until 18:00
  python scripts/night_queue.py plan [YYYY-MM-DD] when each job would start that day
  python scripts/night_queue.py slot CMD...       another scheduled load: waits for one of the same places, and for the quiet half hour to be over
  python scripts/night_queue.py clear             exit 0 when loads may run now, 1 in the quiet half hour
  python scripts/night_queue.py dbwait            returns when the database answers (and the quiet half hour is over): before a second try
"""
from __future__ import annotations

import datetime as dt
import fcntl
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
SH = ROOT / "scripts" / "nightly.sh"
LOGS = Path("/var/log/np-explorer")
HOME = Path.home()
SLOTS = HOME / ".load-slots"
TIMES = HOME / "furp-config" / "load_times.json"
CHICAGO = ZoneInfo("America/Chicago")
CAP = int(os.environ.get("NP_LOADS", "3"))              # at once on this server; dev's own run (scripts/offhours.py) is the fourth
QUIET = (dt.time(6, 55), dt.time(7, 35))                # Central: 7:55 to 8:35 Eastern, no load runs (the owner's morning text and report)
NIGHT = (dt.time(1, 30), dt.time(6, 30))
EVENING = (dt.time(19, 30), dt.time(22, 45))
END = dt.time(1, 10)                                    # nothing starts after this: the next night begins at 1:30
DEFAULT_MIN = 4.0
OK = (0, 9, 10, 75)


class Job:
    def __init__(self, line: str, opts: dict, above: list["Job"]):
        self.line = line
        self.names = re.findall(r'src "([^"]+)"', line)
        self.id = opts.get("id") or self.names[0]
        self.after = [j.id for j in above] if opts.get("after") == "*" else [a for a in opts.get("after", "").split(",") if a]
        self.use = {u for u in opts.get("use", "").split(",") if u}
        if "scripts/load.py" in line:
            self.use.add("leaderboards")                # they take the same loader lock: waiting for it would hold a place
        self.part, self.by, self.min = opts.get("part", "night"), opts.get("by"), float(opts.get("min", DEFAULT_MIN))
        self.release: dt.datetime | None = None


def jobs(text: str | None = None) -> list[Job]:
    body = re.search(r"<<'QUEUE'\n(.*?)\nQUEUE\n", text or SH.read_text(), re.S)[1]
    out: list[Job] = []
    opts: dict = {}
    for line in body.splitlines():
        line = line.strip()
        if line.startswith("#@"):
            opts = dict(x.split("=", 1) for x in shlex.split(line[2:]))
        elif line and not line.startswith("#"):
            out.append(Job(line, opts, out))
            opts = {}
    return out


def due_today(job: Job, day: dt.date) -> bool:
    """A line that starts with [ "$DOW" = 7 ] runs only when that is true: the others would wait for a turn to do nothing."""
    m = re.match(r'\[ "\$(DOW|DOM)" = (\w+) \] &&', job.line)
    return not m or m[2] == (str(day.isoweekday()) if m[1] == "DOW" else f"{day:%d}")


def times() -> dict:
    try:
        return json.loads(TIMES.read_text())
    except (OSError, ValueError):
        return {}


def at(day: dt.date, t: dt.time) -> dt.datetime:
    return dt.datetime.combine(day, t, CHICAGO)


def quiet_end(now: dt.datetime, minutes: float = 0) -> dt.datetime | None:
    """When the quiet half hour that a job of this length, started now, would run into is over; None when it would not."""
    a, b = at(now.date(), QUIET[0]), at(now.date(), QUIET[1])
    return b if now < b and now + dt.timedelta(minutes=minutes) > a else None


def space(items: list[Job], start: dt.datetime, end: dt.datetime, took: dict) -> None:
    """Each job's release: its share of the window, by the minutes of those before it. The quiet half hour is not part of the window."""
    a, b = at(start.date(), QUIET[0]), at(start.date(), QUIET[1])
    gap = (b - a) if start < a and end > b else dt.timedelta(0)
    mins = [max(1.0, float(took.get(j.id, j.min))) for j in items]
    total, before = sum(mins) or 1, 0.0
    for j, m in zip(items, mins):
        t = start + (end - start - gap) * (before / total)
        if gap and t >= a:
            t += gap
        if j.by:
            t = min(t, max(start, at(start.date(), dt.time(*map(int, j.by.split(":"))))))
        j.release = t
        before += m


def schedule(items: list[Job], start: dt.datetime, took: dict, until: dt.datetime | None = None) -> None:
    day = start.date()
    if until:
        space(items, start, until, took)
    elif day.isoweekday() >= 6:                          # the weekend: one window, all day
        space(items, start, at(day, EVENING[1]), took)
    else:
        space([j for j in items if j.part != "evening"], start, max(at(day, NIGHT[1]), start + dt.timedelta(minutes=30)), took)
        space([j for j in items if j.part == "evening"], max(start, at(day, EVENING[0])), at(day, EVENING[1]), took)


def db_up(seconds: int = 10) -> bool:
    import psycopg
    sys.path.insert(0, str(ROOT))
    from app.config import DATABASE_URL
    try:
        with psycopg.connect(DATABASE_URL, connect_timeout=seconds) as c:
            return c.execute("SELECT NOT pg_is_in_recovery()").fetchone()[0]
    except Exception:  # noqa: BLE001 - any trouble means: not now
        return False


def db_wait(say=print, up=db_up, sleep=time.sleep) -> None:
    """Returns when the database has answered twice, 20 seconds apart (it came back for a moment before it restarted on 2027-01-02)."""
    if up():
        return
    t = time.monotonic()
    say("queue: the database does not answer; loads wait for it")
    while not (up() and (sleep(20) or up())):
        sleep(20)
    say(f"queue: the database answers again after {(time.monotonic() - t) / 60:.0f} min")


def take_slot():
    """One of the CAP places on this server (a file lock: a job that dies gives it back), or None."""
    SLOTS.mkdir(exist_ok=True)
    for i in range(CAP):
        f = open(SLOTS / str(i), "a")
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return f
        except BlockingIOError:
            f.close()
    return None


def split_tries(text: str) -> tuple[str, str]:
    """(what belongs in the night's log, the lines of tries that were tried again): a first try that failed and then worked is no error."""
    keep, tries, buf = [], [], []
    for line in text.splitlines(keepends=True):
        if re.match(r".+: backing off before retry \d+/\d+ of this load", line):
            tries += buf + [line]
            keep.append(line)
            buf = []
        else:
            buf.append(line)
    return "".join(keep + buf), "".join(tries)


def launch(job: Job, log: Path, now: dt.datetime, slot) -> subprocess.Popen:
    src = re.search(r"^src\(\) \{.*?^\}", SH.read_text(), re.M | re.S)[0]
    env = {**os.environ, "NP_DEFER": "1", "NP_TRIES": "4", "DOW": str(now.isoweekday()), "DOM": f"{now:%d}"}
    with open(log, "w") as f:
        return subprocess.Popen(["sh", "-c", f"{src}\n{job.line}"], cwd=ROOT, stdout=f, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=env,
                                pass_fds=(slot.fileno(),))       # the place stays taken while the job lives, even if this script dies


def pick(waiting: list[Job], running: list[Job], over: set[str], now: dt.datetime, took: dict) -> Job | None:
    """The first job in the list whose time has come, whose needs have ended, and that shares nothing with what runs."""
    busy = set().union(*(j.use for j in running)) if running else set()
    left = {j.id for j in waiting} | {j.id for j in running}
    for j in waiting:
        if j.release <= now and not (set(j.after) & left) and not (j.use & busy) and not quiet_end(now, float(took.get(j.id, j.min)) * 1.2):
            return j
    return None


def run(items: list[Job], start: dt.datetime, until: dt.datetime | None = None, *, clock=lambda: dt.datetime.now(CHICAGO), sleep=time.sleep,
        up=db_up, start_job=launch, slots=take_slot, out=sys.stdout) -> int:
    def say(s: str) -> None:
        print(s, file=out, flush=True)
    took = times()
    schedule(items, start, took, until)
    stop = at(start.date() + dt.timedelta(days=1), END)
    live = LOGS / "queue"
    live.mkdir(exist_ok=True)
    waiting, over = list(items), set()
    running: dict[str, tuple[Job, subprocess.Popen, object, dt.datetime, Path]] = {}
    say(f"queue: {len(items)} jobs, at most {CAP} at once, {min(j.release for j in items):%H:%M} to {max(j.release for j in items):%H:%M} Central")
    while waiting or running:
        now = clock()
        for k, (j, p, slot, began, log) in list(running.items()):
            if p.poll() is None:
                continue
            del running[k]
            slot.close()
            over.add(j.id)
            keep, tries = split_tries(log.read_text(errors="replace"))
            out.write(keep if not keep or keep.endswith("\n") else keep + "\n")
            if tries:
                with open(LOGS / "nightly-tries.log", "a") as f:
                    f.write(f"=== {now:%Y-%m-%d %H:%M} {j.id}\n{tries}")
            mins = (now - began).total_seconds() / 60
            say(f"queue: {j.id} ended after {mins:.1f} min, {len(running)} running, {len(waiting)} to go")
            if not tries:                                # a run with waits between tries says nothing about its length
                took[j.id] = round(mins, 1)
                try:
                    TIMES.write_text(json.dumps(took, indent=0, sort_keys=True))
                except OSError as e:
                    say(f"queue: times not written: {e.strerror}")
        if now >= stop and waiting:
            for j in waiting:
                say(f"{j.names[0]} failed (exit 4): the night ended before its turn")
            waiting = []
        j = pick(waiting, [r[0] for r in running.values()], over, now, took) if len(running) < CAP else None
        slot = slots() if j else None
        if slot:
            if not up():
                slot.close()
                db_wait(say, up, sleep)
                continue
            waiting.remove(j)
            log = live / (re.sub(r"\W+", "-", j.id) + ".log")
            running[j.id] = (j, start_job(j, log, start, slot), slot, now, log)
            say(f"queue: {j.id} started {now:%H:%M}, {len(running)} running")
            continue
        sleep(5)
    return 0


def main(argv: list[str]) -> int:
    what = argv[0] if argv else ""
    now = dt.datetime.now(CHICAGO)
    if what == "clear":
        return 1 if quiet_end(now) else 0
    if what == "dbwait":
        while quiet_end(dt.datetime.now(CHICAGO)):        # a second try never begins in the quiet half hour either
            time.sleep(10)
        db_wait(lambda s: print(s, file=sys.stderr, flush=True))
        return 0
    if what == "slot":
        while quiet_end(dt.datetime.now(CHICAGO)) or not (slot := take_slot()):
            time.sleep(10)
        db_wait()
        return subprocess.run(argv[1:], cwd=ROOT, pass_fds=(slot.fileno(),)).returncode
    items = jobs()
    if what == "plan":
        day = dt.date.fromisoformat(argv[1]) if len(argv) > 1 else now.date()
        items = [j for j in items if due_today(j, day)]
        schedule(items, at(day, NIGHT[0]), times())
        for j in items:
            print(f"{j.release:%a %H:%M}  {j.id:<24} about {times().get(j.id, j.min):>5} min  " + (f"after {', '.join(j.after[-3:])}" if j.after else ""))
        return 0
    if what != "run":
        print(__doc__)
        return 2
    until = None
    if "--until" in argv:
        until = at(now.date(), dt.time(*map(int, argv[argv.index("--until") + 1].split(":"))))
    if "--only" in argv:
        want = set(argv[argv.index("--only") + 1].split(","))
        items = [j for j in items if want & {j.id, *j.names}]
    items = [j for j in items if due_today(j, now.date())]
    return run(items, now, until) if items else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
