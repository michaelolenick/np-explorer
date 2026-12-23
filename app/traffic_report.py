"""The owner's morning email (2026-12-23): "FURP Traffic Report: Wednesday, December 23, 2026". People and bots counted
separately, each against the day before and the week before the Cloudflare bot challenge went off (Dec 16-22), with any
sudden jump at the top. It replaced the daily usage report; queued notices and alerts ride along underneath so nothing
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

from app import analytics, report

log = logging.getLogger("np.traffic")

TO = "mfolenick@gmail.com"
BASE_FIRST, BASE_DAYS = date(2026, 12, 16), 7                      # before the challenge went off (Dec 23, 2026)
BASELINE_FILE = Path.home() / "furp-config" / "traffic_baseline.json"
JUMP = 1.5                                                        # a day this much above the day before, or the baseline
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


def baseline(conn) -> dict:
    """The average day of Dec 16-22, computed once and kept (the logs rotate away)."""
    if BASELINE_FILE.exists():
        return json.loads(BASELINE_FILE.read_text())
    days = [BASE_FIRST + timedelta(days=i) for i in range(BASE_DAYS)]
    logs = read_logs(days)
    nums = [day_numbers(conn, d, logs[d]) for d in days if logs[d]["c"]]
    hours = sorted(n for d in days for n in logs[d]["hours"].values())
    avg = lambda group, k: round(sum(n[group][k] for n in nums) / len(nums))      # noqa: E731
    out = {g: {k: avg(g, k) for k, _ in rows} for g, rows in (("log", LOG_ROWS), ("people", PEOPLE_ROWS), ("mcp", MCP_ROWS))}
    out |= {"days": len(nums), "median_hour": hours[len(hours) // 2], "p90_hour": hours[int(len(hours) * 0.9)],
            "peak_hour": hours[-1]}
    out["mcp"] = {k: 0 for k, _ in MCP_ROWS}                        # there was no connector then
    BASELINE_FILE.parent.mkdir(exist_ok=True)
    BASELINE_FILE.write_text(json.dumps(out))
    return out


def jumps(cur: dict, prev: dict, base: dict) -> list[str]:
    """Big rises only, with a floor so small numbers don't cry wolf."""
    out = []
    checks = [("log", LOG_ROWS, 100_000), ("people", PEOPLE_ROWS, 200), ("mcp", MCP_ROWS, 200)]
    floors = {"accounts": 10, "email_signups": 10, "users": 10}
    for group, rows, floor in checks:
        for k, label in rows:
            n = cur[group][k]
            for name, ref in (("the day before", prev[group][k]), ("the pre-change average", base[group][k])):
                if n >= JUMP * ref and n - ref >= floors.get(k, floor):
                    out.append(f"{label}: {n:,}, up from {ref:,} ({name}).")
                    break
    if cur["peak_hour"] >= 2 * base["p90_hour"]:
        out.append(f"Busiest hour: {cur['peak_hour']:,} requests, over twice the usual busy hour ({base['p90_hour']:,}).")
    return out


def change(n: int, ref: int) -> str:
    if not ref:
        return "-" if not n else "new"
    return f"{100 * (n - ref) / ref:+.0f}%"


def table(cur: dict, prev: dict, base: dict, group: str, rows: list) -> str:
    out = [f"{'':<46}{'Day':>11}{'Day before':>12}{'Change':>8}{'Before*':>11}{'Change':>8}"]
    for k, label in rows:
        n, p, b = cur[group][k], prev[group][k], base[group][k]
        out.append(f"{label:<46}{n:>11,}{p:>12,}{change(n, p):>8}{b:>11,}{change(n, b):>8}")
    return "\n".join(out)


def text_of(day: date, cur: dict, prev: dict, base: dict) -> str:
    up = jumps(cur, prev, base)
    top = "SUDDEN JUMP:\n" + "\n".join("- " + j for j in up) if up else "No sudden jumps."
    hours = (f"Requests an hour: median {cur['median_hour']:,}, busiest {cur['peak_hour']:,}. Day before: {prev['median_hour']:,} "
             f"and {prev['peak_hour']:,}. Before*: median {base['median_hour']:,}, busy hours (90th percentile) "
             f"{base['p90_hour']:,}, peak {base['peak_hour']:,}.")
    crawlers = ", ".join(f"{k} {v:,}" for k, v in cur["crawlers"].items()) or "none"
    return "\n\n".join([
        top, "PEOPLE\n" + table(cur, prev, base, "people", PEOPLE_ROWS),
        "MCP CONNECTOR (signed-in accounts)\n" + table(cur, prev, base, "mcp", MCP_ROWS),
        "ALL TRAFFIC, BY WHO SENT IT\n" + table(cur, prev, base, "log", LOG_ROWS), hours,
        f"Largest crawlers (by the name they give): {crawlers}.",
        f"* Before = the average day of December 16-22, before the Cloudflare bot challenge went off on December 23. The "
        f"291,000 and 620,000 an hour I quoted that morning were wrong: they came from the December 8-14 overload.\n"
        "Counted at our own server (not what Cloudflare serves from its cache or blocks). People are counted by the site's "
        "visit records, so a scraper that imitates a browser well can be counted as a person."])


LAST: dict = {}                                                   # what build() last computed, for the text


def three_lines(conn, left: float | None) -> str:
    """The daily text (owner, 2026-12-23)."""
    from app import nl_health
    day, cur, prev, base = (LAST[k] for k in ("day", "cur", "prev", "base"))
    p, m = cur["people"], cur["mcp"]
    bad, total = nl_health.window(conn, *report.window(day))
    up = len(jumps(cur, prev, base))
    return "\n".join([
        f"FURP {day:%a %b} {day.day}: {p['visitors']:,} people, {p['page_views']:,} pages, {p['searches']:,} searches.",
        f"New: {p['accounts']} accounts, {p['email_signups']} email. MCP: {m['users']} users, {m['calls']} calls. "
        f"Requests {cur['log']['requests']:,} ({change(cur['log']['requests'], prev['log']['requests'])}).",
        f"Search errors {bad}/{total}. OpenRouter " + ("?" if left is None else f"${left:.2f}") + " left. "
        + (f"{up} sudden jump(s), see email." if up else "No sudden jumps.")])


def build(conn, day: date) -> tuple[str, str]:
    before = day - timedelta(days=1)
    logs = read_logs([before, day])
    cur, prev = day_numbers(conn, day, logs[day]), day_numbers(conn, before, logs[before])
    subject = f"FURP Traffic Report: {day:%A}, {day:%B} {day.day}, {day.year}"
    base = baseline(conn)
    LAST.update(day=day, cur=cur, prev=prev, base=base)
    return subject, text_of(day, cur, prev, base)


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
