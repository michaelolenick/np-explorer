"""Tell the owner at once when an hour has twice the requests of the average hour of the past 7 days (owner, 2026-12-23: "tell me before
changing anything"; 2026-12-30: against the trailing 7 days, not a fixed week). This only reports: it changes nothing.

    python scripts/bot_watch.py              # cron, hourly: compare the last full hour; at most one text and email a day
"""
from __future__ import annotations

import collections
import datetime as dt
import gzip
import json
import re
import subprocess
import sys
from pathlib import Path

LOGS = "/var/log/nginx/access.log"
STATE = Path.home() / "furp-config" / "bot_watch.json"
STAMP = re.compile(r"\[(\d\d/\w{3}/\d{4}:\d\d):")
FACTOR, DAYS = 2.0, 7
FLOOR = 3000            # requests an hour below which a doubling is noise
TO = "mfolenick@gmail.com"


def lines(path: str):
    data = subprocess.run(["sudo", "-n", "cat", path], capture_output=True, check=True).stdout
    yield from (gzip.decompress(data) if path.endswith(".gz") else data).decode("utf-8", "replace").splitlines()


def hourly(paths: list[str]) -> collections.Counter:
    c: collections.Counter = collections.Counter()
    for path in paths:
        for line in lines(path):
            m = STAMP.search(line)
            if m:
                c[m.group(1)] += 1
    return c


def when(key: str) -> dt.datetime:
    return dt.datetime.strptime(key, "%d/%b/%Y:%H")


def usual(by_hour: dict[str, int], hour: dt.datetime) -> tuple[float, int]:
    """(average requests an hour over the 7 days before this hour, how many hours that is)."""
    past = [n for k, n in by_hour.items() if hour - dt.timedelta(days=DAYS) <= when(k) < hour]
    return (sum(past) / len(past) if past else 0.0), len(past)


def baseline() -> dict[str, int]:
    """The hours of the past week from the logs: once, or after a gap. After that each run adds its own hour."""
    week = [LOGS, LOGS + ".1"] + [f"{LOGS}.{i}.gz" for i in range(2, DAYS + 2)]      # by age: a name sort picks the oldest files
    return dict(hourly([p for p in week if Path(p).exists()]))


def check() -> None:
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    now = dt.datetime.now().replace(minute=0, second=0, microsecond=0)
    hour = now - dt.timedelta(hours=1)
    recent = hourly([p for p in (LOGS, LOGS + ".1") if Path(p).exists()])
    n = recent[hour.strftime("%d/%b/%Y:%H")]
    by_hour = {**state.get("by_hour", {}), **recent}
    if usual(by_hour, hour)[1] < 24 * (DAYS - 1):
        by_hour = {**baseline(), **by_hour}
    by_hour = {k: v for k, v in by_hour.items() if now - dt.timedelta(days=DAYS + 1) <= when(k) < now}
    avg, _ = usual(by_hour, hour)
    limit = max(FLOOR, FACTOR * avg)
    print(f"{dt.datetime.now():%F %H:%M} last hour {n} requests, 7-day average {avg:.0f}, alert from {limit:.0f}")
    state = {"by_hour": by_hour, "alerted": state.get("alerted", "")}
    today = dt.date.today().isoformat()
    if n >= limit and state["alerted"] != today:
        from app import emergency, report
        emergency.text("traffic", f"traffic spike: {n:,} requests last hour, {n / max(avg, 1):.1f} times the 7-day average ({avg:,.0f}). Nothing changed.", hours=12)
        report.REPORT_TO = TO
        body = (f"Traffic spike.\n\nLast full hour ({hour:%b} {hour.day}, {hour:%H}:00): {n:,} requests.\n"
                f"Average hour over the 7 days before: {avg:,.0f}.\n\nNothing has been changed. Reply to say what you want done.")
        ok, _ = report.send("FURP: traffic spike", body, f"<pre>{body}</pre>")
        if ok:
            state["alerted"] = today
    STATE.parent.mkdir(exist_ok=True)
    STATE.write_text(json.dumps(state))


if __name__ == "__main__":
    check()
