"""The owner's morning email (2026-12-23): "FURP Traffic Report: Wednesday, December 23, 2026". People and bots counted
separately, each against the day before and the average of the 7 days before it, with any spike or drop at the top. It replaced the daily usage report; queued notices and alerts ride along underneath so nothing
is lost and there is one email.

People come from the site's own visit records; bots from the web server's log (what reaches our server: pages Cloudflare
serves from its cache or blocks are not in it); connector use from the accounts that signed in.
"""
from __future__ import annotations

import gzip
import json
import logging
import re
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path

from app import analytics, report, traffic_who

log = logging.getLogger("np.traffic")

TO = "mfolenick@gmail.com"
BASE_DAYS = 7                                                     # the days before the one reported
LOG_DAYS_FILE = Path.home() / "furp-config" / "traffic_days.json"
SPIKE = 2.0                                                       # twice the 7-day average, or half of it (owner, 2026-12-30)
TEXTED = {"requests": "Requests", "visitors": "People", "page_views": "Page views", "searches": "Searches", "calls": "MCP calls"}
OURS = ("127.0.0.1", "::1", "20.168.8.141", "20.25.183.168")

SEARCH = re.compile(r"googlebot|google-inspectiontool|bingbot|bingpreview|duckduckbot|applebot(?!-extended)|yandexbot|"
                    r"baiduspider|seznambot|petalbot|qwantify", re.I)
AI = re.compile(r"gptbot|oai-searchbot|chatgpt-user|claudebot|claude-web|claude-user|claude-searchbot|anthropic-ai|"
                r"perplexity|ccbot|bytespider|amazonbot|meta-externalagent|meta-externalfetcher|google-extended|"
                r"applebot-extended|cohere|diffbot|exasearchbot|exabot|youbot|mistralai|ai2bot|timpibot", re.I)
STATIC = re.compile(r"^\S+ (/static/\S*|/favicon\S*|\S+\.(?:css|js|png|jpe?g|svg|ico|gif|webp|woff2?)(?:\?\S*)?) ")
CONNECTOR = re.compile(r"^\S+ /(?:mcp|register|token|revoke|\.well-known/oauth)")

LOG_ROWS = [("requests", "All requests to our server"), ("search", "Search-engine crawlers"), ("ai", "AI crawlers"),
            ("connector", "MCP connector requests"), ("static", "Style, script and image files"),
            ("ours", "FURP's own servers and checks"), ("other", "Everything else: scrapers, unknown bots, rest")]
PEOPLE_ROWS = [("visitors", "Visitors"), ("sessions", "Sessions"), ("page_views", "Page views"), ("searches", "Searches"),
               ("accounts", "New FURP accounts"), ("email_signups", "Daily-email sign-ups")]
MCP_ROWS = [("users", "Signed-in people using it"), ("calls", "Tool calls"), ("connections", "New connections")]


def log_files() -> list[Path]:
    """Newest first: access.log, access.log.1, access.log.2.gz, ..."""
    def age(p: Path) -> int:
        m = re.search(r"\.log\.(\d+)", p.name)
        return int(m.group(1)) if m else 0
    return sorted(report.NGINX.glob("access.log*"), key=age)


def read_logs(days: list[date]) -> dict[date, dict]:
    """Requests per class and per hour for each of these days."""
    want = {d.strftime("%d/%b/%Y"): d for d in days}
    out = {d: {"c": Counter(), "hours": Counter(), "crawlers": Counter()} for d in days}
    out[max(days)]["who"] = traffic_who.Who(traffic_who.Networks.load())      # the day being reported, not the one before
    oldest = datetime.combine(min(days), datetime.min.time(), report.CHICAGO).timestamp()
    for path in log_files():
        if path.stat().st_mtime < oldest:
            break
        opener = gzip.open if path.suffix == ".gz" else open
        with opener(path, "rt", encoding="utf-8", errors="replace") as f:
            for line in f:
                ip, _, rest = line.partition(" ")
                a = rest.find("[")
                day = want.get(rest[a + 1:a + 12])
                if day is None:
                    continue
                d = out[day]
                d["c"]["requests"] += 1
                d["hours"][rest[a + 13:a + 15]] += 1
                parts = line.split('"')
                request, ua = (parts[1], parts[-2]) if len(parts) >= 6 else (parts[1] if len(parts) > 1 else "", "")
                who, status = d.get("who"), parts[2].split(" ")[1] if len(parts) >= 6 and parts[2].count(" ") > 1 else ""
                if who and ip not in OURS and not AI.search(ua) and not SEARCH.search(ua):
                    who.add(ip, request, status, ua)
                request += " "
                if ip in OURS:
                    d["c"]["ours"] += 1
                elif m := AI.search(ua):
                    d["c"]["ai"] += 1
                    d["crawlers"][m.group(0).lower()] += 1
                elif m := SEARCH.search(ua):
                    d["c"]["search"] += 1
                    d["crawlers"][m.group(0).lower()] += 1
                elif CONNECTOR.search(request):
                    d["c"]["connector"] += 1
                elif STATIC.search(request):
                    d["c"]["static"] += 1
    return out


def people(conn, day: date) -> dict:
    start, end = report.window(day)
    t, s = report.traffic(conn, start, end), report.searches(conn, start, end)

    def one(sql: str) -> int:
        return conn.execute(sql, (start, end)).fetchone()["n"]

    return {"visitors": t["human_visitors"], "sessions": t["sessions"], "page_views": t["page_views"],
            "searches": s["searches"],
            "accounts": one("SELECT count(*) AS n FROM users WHERE created_at >= %s AND created_at < %s AND auth_method <> 'test'"),
            "email_signups": one("""SELECT count(*) AS n FROM idea_email_events e JOIN idea_subscribers i ON i.id = e.subscriber_id
                                    WHERE e.kind = 'signup' AND NOT i.is_test AND e.ts >= %s AND e.ts < %s""")}


def connector(conn, day: date) -> dict:
    start, end = report.window(day)
    if not conn.execute("SELECT to_regclass('mcp_calls') AS t").fetchone()["t"]:
        return {"users": 0, "calls": 0, "connections": 0}
    r = conn.execute("""SELECT count(DISTINCT user_id) AS users, count(*) AS calls FROM mcp_calls
                        WHERE at >= %s AND at < %s""", (start, end)).fetchone()
    n = conn.execute("""SELECT count(DISTINCT family) AS n FROM mcp_tokens t WHERE created >= %s AND created < %s
                        AND NOT EXISTS (SELECT 1 FROM mcp_tokens o WHERE o.family = t.family AND o.created < %s)""",
                     (start, end, start)).fetchone()["n"]
    return {"users": r["users"], "calls": r["calls"], "connections": n}


def day_numbers(conn, day: date, logs: dict) -> dict:
    p, c = people(conn, day), dict(logs["c"])
    accounted = sum(c.get(k, 0) for k in ("search", "ai", "connector", "static", "ours"))
    c["other"] = max(0, c.get("requests", 0) - accounted - p["page_views"])
    hours = sorted(logs["hours"].values())
    return {"log": {k: c.get(k, 0) for k, _ in LOG_ROWS}, "people": p, "mcp": connector(conn, day),
            "median_hour": hours[len(hours) // 2] if hours else 0, "peak_hour": hours[-1] if hours else 0,
            "crawlers": dict(logs["crawlers"].most_common(8))}


def week_logs(day: date, fresh: dict[date, dict]) -> dict[date, dict]:
    """The log counts of the 7 days before `day`. Finished days are kept in LOG_DAYS_FILE, so each morning only yesterday is read."""
    try:
        kept = json.loads(LOG_DAYS_FILE.read_text())
    except (OSError, ValueError):
        kept = {}
    for d, x in ((d, x) for d, x in fresh.items() if x["c"] and d < datetime.now(report.CHICAGO).date()):      # finished days only
        kept[d.isoformat()] = {k: dict(x[k]) for k in ("c", "hours", "crawlers")}
    days = [day - timedelta(days=i) for i in range(1, BASE_DAYS + 1)]
    missing = [d for d in days if d.isoformat() not in kept]
    if missing:
        for d, x in read_logs(missing).items():
            if x["c"]:                                              # no log for that day: left out of the average
                kept[d.isoformat()] = {k: dict(x[k]) for k in ("c", "hours", "crawlers")}
    LOG_DAYS_FILE.parent.mkdir(exist_ok=True)
    LOG_DAYS_FILE.write_text(json.dumps({k: kept[k] for k in sorted(kept)[-30:]}))
    return {d: {k: Counter(kept[d.isoformat()][k]) for k in ("c", "hours", "crawlers")} for d in days if kept.get(d.isoformat(), {}).get("c")}


def baseline(conn, day: date, fresh: dict[date, dict]) -> dict:
    """The average of the 7 days before `day` (owner, 2026-12-30: it was a fixed week, December 16 to 22, so every morning was a jump).
    People are counted again each time: a visit found to be a bot later leaves the average too."""
    logs = week_logs(day, fresh)
    nums = [day_numbers(conn, d, x) for d, x in logs.items()]
    hours = sorted(n for x in logs.values() for n in x["hours"].values()) or [0]
    avg = lambda group, k: round(sum(n[group][k] for n in nums) / max(1, len(nums)))      # noqa: E731
    out = {g: {k: avg(g, k) for k, _ in rows} for g, rows in (("log", LOG_ROWS), ("people", PEOPLE_ROWS), ("mcp", MCP_ROWS))}
    return out | {"days": len(nums), "median_hour": hours[len(hours) // 2], "p90_hour": hours[int(len(hours) * 0.9)], "peak_hour": hours[-1]}


def jumps(cur: dict, base: dict, text: bool = False) -> list[str]:
    """What is at least twice its 7-day average, or at most half of it, with a floor so small numbers don't cry wolf. text=True: only the
    totals worth a text message (TEXTED); the breakdown by kind of bot stays in the email."""
    if not base["days"]:
        return []
    out = []
    floors = {"accounts": 10, "email_signups": 10, "users": 10, "connections": 10}
    for group, rows, floor in (("log", LOG_ROWS, 100_000), ("people", PEOPLE_ROWS, 200), ("mcp", MCP_ROWS, 200)):
        for k, label in rows:
            n, ref = cur[group][k], base[group][k]
            if (text and k not in TEXTED) or abs(n - ref) < floors.get(k, floor):
                continue
            label = TEXTED[k] if text else label
            if n >= SPIKE * ref:
                out.append(f"{label} {n:,}, " + (f"{n / ref:.1f} times the 7-day average ({ref:,})" if ref else "none in the 7 days before"))
            elif n * SPIKE <= ref:
                out.append(f"{label} {n:,}, down {100 * (ref - n) / ref:.0f}% from the 7-day average ({ref:,})")
    if not text and cur["peak_hour"] >= SPIKE * base["p90_hour"]:
        out.append(f"Busiest hour {cur['peak_hour']:,} requests, over twice the usual busy hour ({base['p90_hour']:,})")
    return out


def change(n: int, ref: int) -> str:
    if not ref:
        return "-" if not n else "new"
    return f"{100 * (n - ref) / ref:+.0f}%"


def table(cur: dict, prev: dict, base: dict, group: str, rows: list) -> str:
    out = [f"{'':<46}{'Day':>11}{'Day before':>12}{'Change':>8}{'7-day avg':>11}{'Change':>8}"]
    for k, label in rows:
        n, p, b = cur[group][k], prev[group][k], base[group][k]
        out.append(f"{label:<46}{n:>11,}{p:>12,}{change(n, p):>8}{b:>11,}{change(n, b):>8}")
    return "\n".join(out)


def text_of(day: date, cur: dict, prev: dict, base: dict, who: str = "") -> str:
    up = jumps(cur, base)
    top = "SPIKE OR DROP:\n" + "\n".join(f"- {j}." for j in up) if up else "No spikes or drops."
    hours = (f"Requests an hour: median {cur['median_hour']:,}, busiest {cur['peak_hour']:,}. Day before: {prev['median_hour']:,} "
             f"and {prev['peak_hour']:,}. The 7 days before: median {base['median_hour']:,}, busy hours (90th percentile) "
             f"{base['p90_hour']:,}, peak {base['peak_hour']:,}.")
    crawlers = ", ".join(f"{k} {v:,}" for k, v in cur["crawlers"].items()) or "none"
    return "\n\n".join([
        top, *([who] if who else []), "PEOPLE\n" + table(cur, prev, base, "people", PEOPLE_ROWS),
        "MCP CONNECTOR (signed-in accounts)\n" + table(cur, prev, base, "mcp", MCP_ROWS),
        "ALL TRAFFIC, BY WHO SENT IT\n" + table(cur, prev, base, "log", LOG_ROWS), hours,
        f"Largest crawlers (by the name they give): {crawlers}.",
        "7-day avg = the average of the 7 days before this one. A spike is at least twice that, a drop at most half.\n"
        "Counted at our own server (not what Cloudflare serves from its cache or blocks). People are counted by the site's "
        "visit records, so a scraper that imitates a browser well can be counted as a person."])


LAST: dict = {}                                                   # what build() last computed, for the text


def build(conn, day: date) -> tuple[str, str]:
    before = day - timedelta(days=1)
    logs = read_logs([before, day])
    cur, prev = day_numbers(conn, day, logs[day]), day_numbers(conn, before, logs[before])
    subject = f"FURP Traffic Report: {day:%A}, {day:%B} {day.day}, {day.year}"
    base = baseline(conn, day, logs)
    who = logs[day]["who"]
    LAST.update(day=day, cur=cur, prev=prev, base=base, who=who.line())
    return subject, text_of(day, cur, prev, base, who.text())


def send(conn, subject: str, text: str) -> tuple[bool, str]:
    """One email: the report, then whatever notices and alerts were queued for the owner (marked sent only if it goes)."""
    rows = conn.execute("""SELECT id, topic, subject, body, reply_to FROM owner_notices WHERE sent_at IS NULL
                           ORDER BY created""").fetchall()
    if rows:
        stuck = sum(int(m.group(1)) for r in rows if (m := re.match(r"(\d+) STUCK\b", r["subject"] or "")))
        head = (f"{stuck} STUCK - see below.\n\n" if stuck else "")
        text = head + text + "\n\n\nNOTICES AND ALERTS\n\n" + "\n".join(
            f"== {r['topic']}: {r['subject']} ==\n{r['body'].strip()}\n" for r in rows)
    report.REPORT_TO = TO
    ok, info = report.send(subject, text, report.to_html(text))
    if ok and rows:
        conn.execute("UPDATE owner_notices SET sent_at = now() WHERE id = ANY(%s)", ([r["id"] for r in rows],))
    return ok, info
