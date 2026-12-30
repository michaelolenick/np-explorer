#!/usr/bin/env python3
"""The owner's text, EVERY day (owner, 2026-12-23): urgent items first, then usage. Cron 07:10 on the live site, on its
own so a late or failed report never stops it. If the numbers cannot be computed, the text says so.

    python scripts/daily_text.py           # send yesterday's
    python scripts/daily_text.py --show    # print it, send nothing
"""
from __future__ import annotations

import datetime as dt
import importlib.util
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import db, load_why, report, sms, traffic_report  # noqa: E402
from loader import datasets  # noqa: E402

def _script(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


watch = _script("search_watch")
watch_loads = _script("health")


NAMES = {"sam": "federal contractor registry (SAM)", "uk companies": "UK companies", "sbir": "SBIR awards"}
NOTES = Path.home() / "furp-config" / "stuck_actions.json"       # what is being done: {"uk companies": ["text", "date"]}
RECORDED_FROM = dt.datetime(2026, 12, 23, 18, 0, tzinfo=dt.timezone.utc)   # before this, error-page failures were not recorded


def plain_stuck(body: str, notes: dict, day_of_check: dt.date) -> list[str]:
    """'UK companies stalled 4 nights: <what is being done>' for each failing load or check in the last site check."""
    out, false = [], []
    for block in re.split(r"\n(?=- )", body):
        m = re.match(r"- STUCK, failing (\d+) nights in a row[^:]*: (.*)", block, re.S)
        if not m:
            continue
        nights, rest = m.group(1), m.group(2).split("\n")[0]
        real = re.search(r"\bstalled (\d+) nights", rest)            # the age of the data itself, when the check knows it
        nights = real.group(1) if real else nights
        what, _, _ = rest.removeprefix("Nightly load: ").partition(": ")
        loads = list(dict.fromkeys(re.findall(r"(?:^|[;:] )([A-Za-z0-9 /+.&-]+?) failed \(exit", rest)))
        if rest.startswith("Nightly load: ") and len(loads) <= 1:
            items = [(loads[0] if loads else what, NAMES.get(what, what), "stalled")]
        elif loads:
            items = [(n, NAMES.get(n, n), "stalled") for n in loads]
        else:
            items = [(what, what[:70], "stalled" if real else "failing")]
        for key, label, word in items:
            note, when = notes.get(key, ["nobody is fixing it yet: tell Claude", None])
            if when and day_of_check > dt.date.fromisoformat(when) + dt.timedelta(days=1):
                note = "still failing after the fix: tell Claude"
            if note.startswith("false alarm"):
                false.append(f"{label}: {note}")
            else:
                own = re.search(rf"(?:^|[;:] ){re.escape(key)} failed \(exit.*?(?=; [a-z][\w /+.&-]* failed \(exit|$)", rest) if loads else None
                reason = load_why.known(own[0] if own else rest)
                out.append(f"{label} {word} {nights} night{'' if nights == '1' else 's'}, {reason + ', ' if reason else ''}{note}")
    return list(dict.fromkeys(out)) + false          # what is really broken comes first


def still_broken(body: str, since: dt.datetime, checks: list) -> str:
    """Last night's site check without the loads that have worked since: it was written at 23:00, before the 01:30 run (owner, 2026-12-28)."""
    blocks = re.split(r"\n(?=- )", body)
    name = lambda b: (re.match(r"- STUCK[^:]*: Nightly load: ([^:\n]+):", b) or [None, None])[1]      # noqa: E731
    names = [n for n in map(name, blocks) if n]
    fine = set(watch_loads.put_right(names, since)) if names else set()
    tonight = " ".join(c.detail for c in checks if not c.ok and c.key.startswith("load other"))
    other = lambda b: re.match(r"- STUCK[^:]*: Nightly loads: other errors: (.{0,40})", b)      # noqa: E731 - an error that did not come back is over
    return "\n".join(b for b in blocks if not (name(b) in fine or (other(b) and other(b)[1] not in tonight)))


def failed_tonight(checks: list, said: list[str]) -> list[str]:
    """Loads that failed in the run that began at 01:30 today, from its own log: the site check only reads it tonight at 23:00."""
    items = []
    for c in checks:
        if c.ok or not c.key.startswith("load "):
            continue
        name, reason = watch_loads.reason_of(c)
        label = NAMES.get(name, name)
        if not any(label in s for s in said):
            items.append((label, reason))
    return load_why.grouped(items)


def search_counts(conn, start, end) -> tuple[int, int]:
    """(failed, all) searches by people. A failed one is one whose plain-English question got no reading."""
    r = conn.execute("""SELECT count(*) AS n, count(*) FILTER (WHERE fallback_reason IN ('error','unavailable','timeout','off')) AS bad
                        FROM searches WHERE ts >= %s AND ts < %s AND ua_class = 'human'""", (start, end)).fetchone()
    bad, total = r["bad"], r["n"]
    if start < RECORDED_FROM:                                    # add the ones the old error page never recorded
        lost = conn.execute("""SELECT count(*) AS n FROM llm_attempts WHERE step = 'plan' AND model = 'claude-sonnet-5-5'
                               AND outcome ~ '^HTTP ' AND detail LIKE 'person:%%' AND at >= %s AND at < %s""",
                            (start, min(end, RECORDED_FROM))).fetchone()["n"]
        lost = max(0, lost - bad)
        bad, total = bad + lost, total + lost
    return bad, total


def urgent(bad: int, total: int, left: float | None, stuck: list[str], jumps: int) -> list[str]:
    out = []
    if total and bad / total > watch.SHARE:
        out.append(f"search failing ({bad}/{total})")
    if left is None:
        out.append("could not check the OpenRouter key")
    elif left <= watch.NEAR_DOLLARS:
        out.append(f"OpenRouter key has ${max(left, 0):.2f} left")
    out += stuck
    if jumps:
        out.append(f"{jumps} sudden traffic jump(s)")
    return out


def message(day: dt.date, items: list[str], people: str) -> str:
    head = "URGENT: " + "; ".join(items)[:420] if items else "Nothing urgent."
    return f"{head}\n{people}"


def names_email(conn) -> list[str]:
    """The daily police names email to Mike Leidig (~/police/names.py on dev, 08:10) sat stopped for days unnoticed (owner, 2026-12-24)."""
    r = conn.execute("""SELECT max(sent_at) AS last, max(sent_at) < now() - interval '25 hours' AS late FROM police.names_sends""").fetchone()
    return [f"names email to Mike not sent since {r['last'].astimezone(report.CHICAGO):%b %-d}: tell Claude"] if r["late"] else []


LONG_DOWN: list[tuple[str, str, str]] = []


def build() -> str:
    day = dt.datetime.now(report.CHICAGO).date() - dt.timedelta(days=1)
    with db.conn() as conn:
        traffic_report.build(conn, day)
        cur, prev, base, who = (traffic_report.LAST[k] for k in ("cur", "prev", "base", "who"))
        bad, total = search_counts(conn, *report.window(day))
        row = conn.execute("""SELECT body, (created AT TIME ZONE 'America/Chicago')::date AS d FROM owner_notices
                              WHERE topic = 'Site check' AND created > now() - interval '26 hours' AND body LIKE '%Checked: %'
                              ORDER BY created DESC LIMIT 1""").fetchone()
        checks = watch_loads.check_loads()
        # the failures it lists are from the run of that morning at 01:30
        since = dt.datetime.combine(row["d"], dt.time(1, 30), report.CHICAGO) if row else None
        stuck = plain_stuck(still_broken(row["body"], since, checks), json.loads(NOTES.read_text()) if NOTES.exists() else {}, row["d"]) if row else []
        stuck += failed_tonight(checks, stuck)
        stuck += names_email(conn)
        LONG_DOWN[:] = datasets.long_down(conn)                  # a source down for more than 3 days: said once
        stuck += [said for _, _, said in LONG_DOWN]
    left = watch.key_remaining()
    p, m = cur["people"], cur["mcp"]
    usage = "\n".join([
        f"FURP {day:%a %b} {day.day}: {p['visitors']:,} people, {p['page_views']:,} pages, {p['searches']:,} searches.",
        f"New: {p['accounts']} accounts, {p['email_signups']} email. MCP: {m['users']} users, {m['calls']} calls.",
        f"Requests {cur['log']['requests']:,} ({traffic_report.change(cur['log']['requests'], prev['log']['requests'])}). "
        f"Search errors {bad}/{total}. Key " + ("?" if left is None else f"${left:.2f}") + " left.", *([who] if who else [])])
    return message(day, urgent(bad, total, left, stuck, len(traffic_report.jumps(cur, prev, base))), usage)


def main() -> int:
    try:
        db.pool.open(wait=True)
        text = build()
    except Exception as ex:  # noqa: BLE001 - silence is the one thing this must never do
        text = f"URGENT: FURP's daily numbers could not be computed ({type(ex).__name__}). Tell Claude."
    if "--show" in sys.argv:
        print(text)
        return 0
    ok = sms.owner(text)
    for step, name, said in LONG_DOWN if ok else []:
        if said in text:                                         # cut off by a long list: it goes out tomorrow
            with db.conn() as conn:
                datasets.texted(conn, step, name)
    print(f"{dt.datetime.now():%F %H:%M} sent={ok}\n{text}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
