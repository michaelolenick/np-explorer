"""Tell the owner if traffic jumps after the Cloudflare challenge went off (owner, 2026-12-23: "tell me before
changing anything"). This only reports: it changes nothing.

    python scripts/bot_watch.py baseline     # once, before the change: requests per hour over the past days
    python scripts/bot_watch.py              # cron, hourly: compare the last full hour; email if it at least doubled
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
FACTOR = 2.0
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


def baseline() -> None:
    week = [LOGS + ".1"] + [f"{LOGS}.{i}.gz" for i in range(2, 8)]      # by age: a name sort picks the oldest files
    counts = hourly([p for p in week if Path(p).exists()])
    values = sorted(counts.values())
    high = values[int(len(values) * 0.9)] if values else 0
    STATE.parent.mkdir(exist_ok=True)
    STATE.write_text(json.dumps({"hours": len(values), "median": values[len(values) // 2] if values else 0, "p90": high,
                                 "taken": dt.datetime.now().isoformat(), "alerted": ""}))
    print(STATE.read_text())


def check() -> None:
    if not STATE.exists():
        return
    state = json.loads(STATE.read_text())
    hour = (dt.datetime.now() - dt.timedelta(hours=1)).strftime("%d/%b/%Y:%H")
    n = hourly([p for p in (LOGS, LOGS + ".1") if Path(p).exists()])[hour]
    limit = max(FLOOR, FACTOR * state["p90"])
    print(f"{dt.datetime.now():%F %H:%M} last hour {n} requests, alert above {limit:.0f}")
    today = dt.date.today().isoformat()
    if n <= limit or state.get("alerted") == today:
        return
    from app import emergency, report
    emergency.text("traffic", f"traffic jump: {n:,} requests last hour (usual busy hour {state['p90']:,}). Nothing changed.", hours=12)
    report.REPORT_TO = TO
    body = (f"Traffic jumped after the Cloudflare bot challenge went off.\n\nLast full hour ({hour}): {n:,} requests.\n"
            f"Before the change: median {state['median']:,} an hour, busy hours (90th percentile) {state['p90']:,}.\n\n"
            "Nothing has been changed. Reply to say what you want done.")
    ok, _ = report.send("FURP: traffic is up since the bot challenge went off", body, f"<pre>{body}</pre>")
    if ok:
        state["alerted"] = today
        STATE.write_text(json.dumps(state))


if __name__ == "__main__":
    baseline() if sys.argv[1:] == ["baseline"] else check()
