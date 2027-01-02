"""Nightly site check and repair (cron, deploy/cron/np-health, midnight US Eastern; production). Owner, 2026-10-23: "checks and
repairs all the core parts of the site, reporting in email any errors, what they were and if they were fixed".

1. Check every core part: the app, the public pages (status, speed, title and the forms and buttons each must
   contain), nginx's fallback pages, the database, disk space, the TLS certificate, the leaderboards, the daily
   insights pool, the daily email, the nightly loads, the sitemap, the cron files and the dev server.
2. Repair what failed, with fixed, known-safe steps only, matched to the kind of failure (owner, 2026-10-28:
   "restart is not a repair for a missing element or a slow query"):
   - process (the app down, 5xx, the server out of memory): restart the app. Only these get a restart.
   - content or speed (a page missing a form or section, a slow page): no restart; reported for a code or data fix.
   - data loads (a nightly loader failed, or a folder or file it needs is missing): create the missing folders and
     log files, retry the load once, and only then escalate.
   - the rest: re-render the fallback pages, rebuild a missing leaderboard or the insights pool, renew the
     certificate, reinstall a cron file, rebuild a missing key index.
   It never edits code, deletes data or deploys.
3. Check everything again, so a repair that broke something else shows up too.
4. Email the report: each problem, what it was, what was tried, and whether it is fixed now. A check failing three
   nights in a row is STUCK: it leads the report and the subject ("1 STUCK"), with the date it was first seen
   (history in STATE).

Usage: .venv/bin/python scripts/health.py [--dry-run] [--no-email] [--no-repair]
  --dry-run   check everything and print what each repair would do; repairs, emails and history are left alone
"""

from __future__ import annotations

import datetime as dt
import filecmp
import html
import json
import os
import re
import shutil
import ssl
import socket
import subprocess
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
SITE = os.environ.get("HEALTH_SITE", "https://furp.org")     # HEALTH_SITE=https://dev.furp.org to try it on dev
LOCAL = "http://127.0.0.1:8000"
DEV = "https://dev.furp.org"
LOGS = Path("/var/log/np-explorer")
SLOW = 5.0                      # seconds: slower than this is a failure
PY = str(ROOT / ".venv/bin/python")
STATE = LOGS / "health-state.json"     # each failing check: first seen, last seen, nights in a row
CENTRAL = ZoneInfo("America/Chicago")
STUCK_NIGHTS = 3
SOURCE = "source "                 # the key of a check about a source that is down: STUCK after 3 days, never before, never texted from here
MIN_MEMORY = 5                  # percent of memory available; less is a process failure
RETRY_TIMEOUT = 3 * 3600        # seconds: one retry of a failed load
NIGHTLY_MARK = "=== nightly run "   # scripts/nightly.sh writes it first: the latest run is what follows

# (path, title must contain, page must contain each of these). The page contents are the forms, buttons and
# sections each page must keep (CLAUDE.md: never lose a form or section silently).
PAGES = [
    # The approved minimal home page (2026-10-23) links "More ideas" and gives the signup form a second class.
    ("/", "furp.org", ['name="q"', 'id="ideas"', 'href="/today"']),
    ("/about", "About", []),
    ("/data", "Data", []),
    ("/support", "Support FURP", ["https://donate.stripe.com/bJe8wR4I12NYcLHdL16sw00", 'id="sponsor"']),
    ("/privacy", "Privacy", []),
    ("/terms", "Terms", []),
    ("/search?q=smith", "Search: smith", ['name="q"', "<table"]),
    ("/search?q=hustle+fund", "Search", ["Hustle Fund"]),
    ("/boards", "Leaderboards", ["/boards/top-paid"]),
    ("/boards/top-paid", "", ["<table", "<tbody"]),
    ("/boards/sec-buyback-spenders", "", ["<tbody"]),
    ("/org/943242767", "", ["<h1"]),
    ("/person/49961934", "", ["<h1"]),
    ("/contractor/62137", "", ["<h1"]),
    ("/today", "", ["<li><a"]),
    ("/about/daily", "", ["/today/"]),
    ("/get-ideas", "", ["<form", 'name="email"']),
    ("/contact", "", ["<form"]),
    ("/federal-spending", "", ["<h1"]),
    ("/corporate", "", ["<h1"]),
    ("/corporate/company/12927", "", ['id="buybacks"']),
    ("/corporate/fund/805-9257018350", "", ["<svg"]),
    ("/politics", "", ["<h1"]),
    ("/lobbying", "", ["<h1"]),
    ("/recalls", "", ["<h1"]),
    ("/student-loans", "", ["<h1"]),
    ("/schools/pay", "", ["<h1"]),
    # What the nightly loaders feed (a load that fails quietly shows up as an empty section or board here).
    ("/boards/patents-universities", "", ["<tbody"]),
    ("/boards/pension-commitments", "", ["<tbody"]),
    ("/boards/sec-formd-unregistered-managers", "", ["<tbody"]),
    ("/business", "", ["<h1"]),
    ("/epa", "Environmental enforcement", ["<table", "/epa/cases"]),
    ("/press", "Press releases", ["Press releases", "/press/sources"]),
    ("/police", "Police press releases", ["Police press releases", "/police/feed.json"]),
    ("/the-wire", "Stories from FURP records", ["<h1"]),
    ("/energy", "Utility and energy dockets", ["<table", "/energy/puc"]),
    ("/gleif", "Legal entity identifiers", ["<table", "/gleif/search"]),
    ("/robots.txt", None, ["Sitemap"]),
    ("/sitemap.xml", None, ["<sitemapindex"]),
    ("/static/furp-logo.png", None, []),
]
# nginx serves these when the app is down: they must keep their content too.
KEY_INDEXES = [("person_clusters", "id"), ("person_cluster_members", "person_id"), ("organizations", "ein"),
               ("filings", "id"), ("people", "id"), ("sec_formd", "accession"), ("sec_insider_filings", "accession")]
FALLBACK = {"index.html": ['name="q"'], "about.html": ["<h1"], "data.html": ["<h1"], "privacy.html": ["<h1"],
            "terms.html": ["<h1"], "404.html": ["<h1"], "500.html": ["<h1"]}


# The nightly loads (scripts/nightly.sh): the line it writes when one fails, the command that retries it, and the
# folders and files it needs (created when missing: they are the first thing to check, not the third night).
USPTO_DATA = Path(os.environ.get("USPTO_DATA", Path.home() / "data" / "uspto"))
LOADS = [
    ("irs", "IRS 990 filings", r"irs nightly failed", [PY, "scripts/load.py", "nightly"], ["/data/xml", "/data/raw"]),
    ("irs_status", "IRS exempt status", r"irs status failed", [PY, "-m", "loader.irs_status"], []),
    ("adv", "SEC Form ADV", r"form adv failed", [PY, "-m", "loader.adv"], ["/bulk/adv"]),
    ("adv_monthly", "SEC Form ADV monthly reports", r"form adv monthly failed", [PY, "-m", "loader.adv", "--monthly"], []),
    ("fund_people", "Form D and ADV people in search", r"fund people failed", [PY, "-m", "loader.fund_people"], []),
    ("similar", "Nearby + Similar tables", r"similar failed", [PY, "-m", "loader.similar"], []),
    ("sec_daily", "Daily insider and Form D filings", r"sec daily failed", [PY, "-m", "loader.sec_daily"], []),
    ("sec_bulk", "SEC insider and Form D data", r"sec refresh failed", [PY, "-m", "loader.sec_bulk", "refresh"],
     ["/data/raw/sec_bulk"]),
    ("buybacks", "Share buybacks", r"buybacks failed", [PY, "-m", "loader.buybacks", "run"], ["/bulk/fsds", "/bulk/form345"]),
    ("registrations", "Securities registration", r"registrations failed", [PY, "-m", "loader.registrations"],
     ["/bulk/bd", "/bulk/iapd"]),
    ("business", "State business registries", r"business registry failed", [PY, "-m", "loader.business_registry"],
     ["/bulk/registry/fl"]),
    ("mn_registry", "Minnesota business registry", r"minnesota registry failed",
     [PY, "-m", "loader.minnesota_registry", "--if-new"], ["/bulk/registry/mn"]),
    ("name_aliases", "Abbreviations and full names", r"name aliases failed", [PY, "-m", "loader.name_aliases"], []),
    ("uspto", "USPTO patents and trademarks", r"uspto (refresh|daily) failed|uspto [A-Z0-9]+ failed",
     [PY, "-m", "loader.uspto", "daily"], [str(USPTO_DATA), str(USPTO_DATA / "api_calls.log")]),
    ("epa", "EPA environmental enforcement", r"epa failed", [PY, "-m", "loader.epa", "nightly"], ["/bulk/echo"]),
    ("ferc", "FERC eLibrary dockets", r"ferc failed", [PY, "-m", "loader.ferc", "nightly"], []),
    ("puc", "State utility commission dockets", r"puc failed", [PY, "-m", "loader.puc", "nightly"], []),
    ("gleif", "GLEIF legal entities and parents", r"gleif failed", [PY, "-m", "loader.gleif", "nightly"], ["/bulk/gleif"]),
    ("ex21", "SEC Exhibit 21 subsidiaries", r"ex21 failed", [PY, "-m", "loader.ex21", "refresh"], []),
    ("pensions", "Public pension reports", r"pensions failed", [PY, "-m", "loader.pensions"], []),
]
# Where a missing file may be created by a repair (never anywhere else).
CREATABLE = ("/data/", "/bulk/", str(Path.home()) + "/", str(LOGS) + "/")
RETRIED: dict[str, tuple[bool, str]] = {}      # load key -> the retry's result, read by the second round of checks


class Check:
    """kind: process (the app or server: the only kind a restart can fix), content, perf, data (a nightly load), or
    infra (the rest)."""

    def __init__(self, key: str, what: str, ok: bool, detail: str = "", repair: str | None = None, arg=None,
                 kind: str = "infra", urgent: bool = False):
        self.key, self.what, self.ok, self.detail, self.repair, self.arg = key, what, ok, detail, repair, arg
        self.kind = kind
        self.urgent = urgent          # leads the report as STUCK from the first night it fails (owner, 2026-11-28)


def _get(client: httpx.Client, url: str):
    t = time.time()
    try:
        r = client.get(url, follow_redirects=True, timeout=30)
        return r.status_code, r.text if "text" in r.headers.get("content-type", "") or "xml" in r.headers.get("content-type", "") else "", time.time() - t
    except Exception as e:  # noqa: BLE001
        return 0, f"{type(e).__name__}: {e}", time.time() - t


# --- checks -----------------------------------------------------------------------------------------------

def check_pages(client) -> list[Check]:
    out = []
    code, body, secs = _get(client, LOCAL + "/")
    out.append(Check("app", "The app answers on the server", code == 200, f"HTTP {code}, {secs:.1f}s", "restart_app",
                     kind="process"))
    for path, title, must in PAGES:
        code, body, secs = _get(client, SITE + path)
        problems = []
        if code != 200:
            problems.append(f"HTTP {code}")
        if code == 200 and secs > SLOW:
            problems.append(f"slow: {secs:.1f}s")
        if code == 200 and title:
            got = (re.search(r"<title>([^<]*)", body) or [None, ""])[1]
            if title not in got:
                problems.append(f"title is \"{html.unescape(got)[:60]}\"")
        missing = [m for m in must if code == 200 and m not in body]
        if missing:
            problems.append("missing " + ", ".join(missing))
        # Only a page that doesn't answer (5xx, no connection) is a process failure a restart can fix. A missing
        # element or a slow page is content or speed: restarting changes nothing (2026-10-25 to 28: three nights of
        # "restarted the app, still failing").
        if code == 0 or code >= 500:
            kind, fix = "process", "restart_app"
        else:
            kind, fix = ("perf" if problems and all(p.startswith("slow") for p in problems) else "content"), None
        out.append(Check(f"page {path}", f"Page {path}", not problems,
                         "; ".join(problems) or f"{secs:.1f}s", fix, kind=kind))
    code, body, secs = _get(client, DEV + "/")
    out.append(Check("dev", "Dev server (dev.furp.org)", code in (200, 401, 403), f"HTTP {code}", None))
    return out


def check_fallback() -> list[Check]:
    out = []
    for name, must in FALLBACK.items():
        p = ROOT / "public" / name
        if not p.exists():
            out.append(Check(f"fallback {name}", f"Fallback page {name}", False, "missing", "render_static"))
            continue
        text = p.read_text(errors="replace")
        missing = [m for m in must if m not in text]
        old = (time.time() - p.stat().st_mtime) / 86400
        problems = (["missing " + ", ".join(missing)] if missing else []) + ([f"{old:.0f} days old"] if old > 3 else [])
        out.append(Check(f"fallback {name}", f"Fallback page {name}", not problems, "; ".join(problems), "render_static"))
    return out


def check_home_snapshot() -> list[Check]:
    """The front page snapshot (app/homesnap.py) is fresh (cron rebuilds it every 5 minutes) and whole."""
    p = ROOT / "snapshots" / "home.html"
    if not p.exists():
        return [Check("home snapshot", "Front page snapshot", False, "missing (python -m app.homesnap rebuild --force)", "home_snapshot")]
    age = (time.time() - p.stat().st_mtime) / 60
    meta = {}
    try:
        meta = json.loads((ROOT / "snapshots" / "home.json").read_text())
    except (OSError, ValueError):
        pass
    built = (time.time() - meta["built_at"]) / 60 if meta.get("built_at") else age
    text = p.read_text(errors="replace")
    problems = [f"missing {m}" for m in ('class="cl-grid"', 'name="q"') if m not in text]
    if built > 20:
        problems.append(f"last build {built:.0f} min ago (cron every 5)")
    if meta.get("last_error"):
        problems.append("last rebuild failed: " + str(meta["last_error"])[:120])
    return [Check("home snapshot", "Front page snapshot", not problems, "; ".join(problems) or f"built {built:.0f} min ago", "home_snapshot")]


def check_db() -> list[Check]:
    from loader import db
    out = []
    try:
        t = time.time()
        with db.connect() as conn:
            conn.execute("SELECT 1").fetchone()
            secs = time.time() - t
            out.append(Check("db", "Database connection", secs < 3, f"{secs:.2f}s"))
            long = conn.execute("""SELECT pid, now() - query_start AS age, left(regexp_replace(query, '\\s+', ' ', 'g'), 80)
                                   FROM pg_stat_activity WHERE state = 'active' AND pid <> pg_backend_pid()
                                     AND now() - query_start > interval '2 hours'""").fetchall()
            out.append(Check("db long", "No queries running over 2 hours", not long,
                             "; ".join(f"pid {p} for {a}: {q}" for p, a, q in long)))
            waiting = conn.execute("""SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock'
                                      AND now() - query_start > interval '5 minutes'""").fetchone()[0]
            out.append(Check("db locks", "No queries stuck on locks over 5 minutes", waiting == 0, f"{waiting} waiting"))
            # The lookups every page depends on (2026-10-23: a re-cluster dropped person_clusters' key and person
            # pages scanned 15 million rows for hours).
            for table, col in KEY_INDEXES:
                ok = conn.execute("""SELECT 1 FROM pg_index i JOIN pg_attribute a ON a.attrelid = i.indrelid
                                     AND a.attnum = i.indkey[0] WHERE i.indrelid = %s::regclass AND i.indisunique
                                     AND i.indisvalid AND i.indnatts = 1 AND a.attname = %s""", (table, col)).fetchone()
                out.append(Check(f"index {table}", f"Unique index on {table} ({col})", bool(ok), "" if ok else "missing",
                                 "create_index", (table, col)))
            # Leaderboards: every visible board built.
            from app import boards
            built = {r[0] for r in conn.execute("SELECT slug FROM board_meta").fetchall()}
            missing = [b.slug for b in boards.visible() if b.slug not in built]
            out.append(Check("boards", "Every leaderboard is built", not missing,
                             ("not built: " + ", ".join(missing)) if missing else f"{len(built)} built", "refresh_boards", missing))
            # Every board that was built with rows still has them (2026-12-18: a CASCADE drop emptied seven boards).
            from loader import boards as loader_boards
            bp = loader_boards.board_problems(conn)
            bad = bp["missing"] + bp["empty"]
            detail = []
            if bad:
                detail.append("missing or empty: " + ", ".join(bad))
            if bp["entries_empty"]:
                detail.append("board_entries empty")
            if bp["retired_kept"]:
                detail.append("retired tables kept: " + ", ".join(bp["retired_kept"]))
            out.append(Check("boards populated", "Every built leaderboard has rows", not detail, "; ".join(detail) or "all populated",
                             kind="data", urgent=True))      # no auto-repair: a board build at peak hours is what offpeak.py avoids
            # Daily insights pool.
            from app import ideas
            # Midnight Eastern is also when the next pool is built: the latest pool must be from today or yesterday.
            day, n = conn.execute("""SELECT pool, count(*) FROM home_ideas WHERE pool = (SELECT max(pool) FROM home_ideas)
                                     GROUP BY 1""").fetchone() or (None, 0)
            fresh = day is not None and (ideas.pool_date() - day).days <= 1
            out.append(Check("ideas", f"Daily insights pool ({day})", fresh and n >= 20, f"{n} insights", "refresh_ideas"))
    except Exception as e:  # noqa: BLE001
        out.append(Check("db", "Database connection", False, f"{type(e).__name__}: {e}"))
    return out


def check_server() -> list[Check]:
    out = []
    for mount in ("/", "/bulk"):
        if os.path.exists(mount):
            u = shutil.disk_usage(mount)
            pct = 100 * u.used / u.total
            out.append(Check(f"disk {mount}", f"Disk space on {mount}", pct < 90, f"{pct:.0f}% used", "clean_disk" if mount == "/" else None))
    try:
        ctx = ssl.create_default_context()
        with socket.create_connection(("furp.org", 443), timeout=10) as s, ctx.wrap_socket(s, server_hostname="furp.org") as t:
            end = dt.datetime.strptime(t.getpeercert()["notAfter"], "%b %d %H:%M:%S %Y %Z")
        days = (end - dt.datetime.now(dt.UTC).replace(tzinfo=None)).days
        out.append(Check("tls", "TLS certificate", days > 14, f"expires in {days} days", "renew_cert"))
    except Exception as e:  # noqa: BLE001
        out.append(Check("tls", "TLS certificate", False, f"{type(e).__name__}: {e}", "renew_cert"))
    # Cron files: the installed ones match the repository's.
    for f in sorted((ROOT / "deploy/cron").iterdir()):
        live = Path("/etc/cron.d") / f.name
        same = live.exists() and filecmp.cmp(f, live, shallow=False)
        out.append(Check(f"cron {f.name}", f"Cron job {f.name} installed", same, "" if same else "differs from the repository",
                         "install_cron", f))
    # Logs of the night's jobs.
    today = dt.date.today()
    log = LOGS / "get-ideas.log"
    sent = log.exists() and any(f"for {today.isoformat()}" in line or f"for {(today - dt.timedelta(days=1)).isoformat()}" in line
                                for line in log.read_text(errors="replace").splitlines()[-20:])
    out.append(Check("email", "The daily insights email went out", bool(sent), "" if sent else "no send logged for today"))
    out += check_loads()
    out += check_signups()
    out += check_snapshot_age() + check_puc_age()
    # LinkedIn: connected, and not about to expire (reconnecting needs the owner: the connect link).
    exp = int(os.environ.get("LINKEDIN_TOKEN_EXPIRES") or 0)
    left = (exp - time.time()) / 86400
    out.append(Check("linkedin", "LinkedIn connected for the daily post", bool(os.environ.get("LINKEDIN_ACCESS_TOKEN")) and left > 7,
                     "not connected" if not exp else f"expires in {left:.0f} days"))
    try:                                   # the sitemaps live in Azure Blob Storage (loader/sitemap.py): age of the last build
        from datetime import datetime as _dt
        from loader import sitemap as _sm
        built = json.loads(_sm.Store().get(_sm.STATE) or b"{}").get("built")
        age = (_dt.now() - _dt.fromisoformat(built)).total_seconds() / 86400 if built else 99
    except Exception:  # noqa: BLE001
        age = 99
    out.append(Check("sitemap", "Sitemap rebuilt in the last two days", age < 2.5, f"{age:.1f} days old"))
    return out


def check_memory() -> list[Check]:
    try:
        info = {k: int(v.split()[0]) for k, v in (line.split(":", 1) for line in Path("/proc/meminfo").read_text().splitlines())}
        pct = 100 * info["MemAvailable"] / info["MemTotal"]
    except Exception:  # noqa: BLE001 - not Linux
        return []
    return [Check("memory", "Server memory", pct >= MIN_MEMORY, f"{pct:.0f}% available", "restart_app", kind="process")]


LOADER_FAILED = re.compile(r"^([A-Za-z0-9][\w /+.&-]*?) failed \(exit \d+\)")      # what src() in scripts/nightly.sh writes
COUNT_LINE = re.compile(r"^\s*\{.*\}\s*$")        # a printed dict/JSON summary line
ZERO_FAILED = re.compile(r"\b(?:0|no) failed\b")   # "gov_payroll: 19 rows changed, 0 sources down, 0 failed" worked, and was texted as an error (2026-12-30)


def site_is_down(line: str) -> bool:
    """A download that failed because the source did not answer: no text (owner, 2026-12-30). A refusal or a missing file (4xx) is not that."""
    from app.load_why import SITE_DOWN, known
    return "download failed" in line and known(line).startswith(SITE_DOWN)


def last_run(lines: list[str]) -> list[str]:
    """The latest nightly run's lines: everything after its start mark (older runs' errors are not tonight's)."""
    starts = [i for i, line in enumerate(lines) if line.startswith(NIGHTLY_MARK)]
    return lines[starts[-1]:] if starts else lines[-400:]


# Snapshot sources that must not go stale: (meta key, label, max age in days). Companies House posts a new file daily and the
# nightly reloads it, so 3 days without a load means the refresh is broken. Dec 2026: a reporter compared FURP to the live
# register; make staleness visible before anyone else finds it.
SNAPSHOT_MAX_AGE = [("table:company", "UK Companies House company data (uk_companies.meta)", 3)]


def check_snapshot_age() -> list[Check]:
    out = []
    try:
        import psycopg
        from app.config import DATABASE_URL
        with psycopg.connect(DATABASE_URL, connect_timeout=10, autocommit=True) as conn:
            for key, label, max_days in SNAPSHOT_MAX_AGE:
                row = conn.execute("SELECT name, loaded, now() - loaded FROM uk_companies.meta WHERE key = %s", (key,)).fetchone()
                if not row or row[1] is None:
                    out.append(Check(f"snapshot {key}", label, False, "never loaded", kind="data", urgent=True))
                    continue
                age = row[2].total_seconds() / 86400
                out.append(Check(f"snapshot {key}", label, age <= max_days,
                                 f"{row[0]} loaded {age:.1f} days ago" + (f" (limit {max_days} days)" if age > max_days else ""),
                                 kind="data", urgent=age > max_days))
    except Exception as e:  # noqa: BLE001
        out.append(Check("snapshot age", "Snapshot freshness", False, f"check failed: {type(e).__name__}: {e}", kind="data"))
    return out


PUC_MAX_NIGHTS = 2


def puc_age_check(loaded: dict[str, float | None]) -> Check:
    """{state: days since its last load}: the data itself, whatever the log says (the loader used to exit 0 when a state failed)."""
    old = {s: d for s, d in loaded.items() if d is None or d > PUC_MAX_NIGHTS}
    nights = max((int(d) for d in old.values() if d is not None), default=0)
    detail = f"stalled {nights} nights: {', '.join(sorted(old))}" if old else "every state loaded in the last 2 nights"
    return Check("age puc", "State utility commission dockets", not old, detail, kind="data", urgent=bool(old))


def check_puc_age() -> list[Check]:
    try:
        import psycopg
        from app.config import DATABASE_URL
        with psycopg.connect(DATABASE_URL, connect_timeout=10, autocommit=True) as conn:
            rows = conn.execute("""SELECT state, (extract(epoch FROM now() - loaded) / 86400)::float FROM puc.sources
                                   WHERE status <> 'blocked'""").fetchall()
        return [puc_age_check(dict(rows))]
    except Exception as e:  # noqa: BLE001
        return [Check("age puc", "State utility commission dockets", False, f"check failed: {type(e).__name__}: {e}", kind="data")]


def check_signups() -> list[Check]:
    """Email signups (app/reporters.py): every signup in the last 36 hours that is older than 30 minutes has a welcome email
    accepted by Postmark, and the welcomes the nightly end-to-end test sent were delivered. Urgent: the signup path broke
    for weeks once (Nov 2026) and nobody saw it. Test signups (idea_subscribers.is_test, owner 2026-12-18) are not counted here;
    the nightly e2e is judged by its own line below."""
    try:
        import psycopg
        from app.config import DATABASE_URL
        with psycopg.connect(DATABASE_URL, connect_timeout=10, autocommit=True) as conn:
            q = conn.execute("""SELECT count(*), count(*) FILTER (WHERE NOT EXISTS (
                                  SELECT 1 FROM idea_email_events w WHERE w.subscriber_id = s.subscriber_id AND w.kind = 'welcome_sent' AND w.ts >= s.ts))
                                FROM idea_email_events s WHERE s.kind = 'signup' AND s.ts > now() - interval '36 hours'
                                  AND NOT EXISTS (SELECT 1 FROM idea_subscribers tt WHERE tt.id = s.subscriber_id AND tt.is_test)
                                  AND s.ts < now() - interval '30 minutes'
                                  AND NOT EXISTS (SELECT 1 FROM idea_subscribers b JOIN idea_email_events u ON u.subscriber_id = b.id AND u.kind = 'unsubscribed'
                                                  WHERE b.id = s.subscriber_id AND u.detail = 'postmark inactive recipient')""").fetchone()
            total, missing = q
            by = conn.execute("""SELECT coalesce(s.detail, '?'), count(*), count(*) FILTER (WHERE EXISTS (
                                   SELECT 1 FROM idea_email_events w WHERE w.subscriber_id = s.subscriber_id AND w.kind = 'welcome_sent' AND w.ts >= s.ts))
                                 FROM idea_email_events s WHERE s.kind = 'signup' AND s.ts > now() - interval '36 hours' AND NOT EXISTS (SELECT 1 FROM idea_subscribers tt WHERE tt.id = s.subscriber_id AND tt.is_test) GROUP BY 1""").fetchall()
            e2e = conn.execute("SELECT ok, detail, at FROM signup_e2e ORDER BY at DESC LIMIT 1").fetchone() if conn.execute(
                "SELECT to_regclass('signup_e2e')").fetchone()[0] else None
        src = ", ".join(f"{k}: {n} signups, {w} welcomed" for k, n, w in by) or "no signups"
        out = [Check("signup welcome", "Email signups with no welcome email delivered", missing == 0,
                     f"{missing} of {total} signups (36 h) have no welcome email; by source: {src}", kind="data", urgent=True)]
        if e2e is not None:
            age = (dt.datetime.now(dt.timezone.utc) - e2e[2]).total_seconds() / 3600
            out.append(Check("signup e2e", "Nightly end-to-end signup test (real delivery)", bool(e2e[0]) and age < 30,
                             e2e[1] if not e2e[0] else f"last run {age:.0f} hours ago: {e2e[1]}", kind="data", urgent=True))
        else:
            out.append(Check("signup e2e", "Nightly end-to-end signup test (real delivery)", False, "never run", kind="data", urgent=True))
        return out
    except Exception as e:  # noqa: BLE001
        return [Check("signup welcome", "Email signups with no welcome email delivered", False, f"check failed: {type(e).__name__}: {e}",
                      kind="data", urgent=True)]


def tracebacks_of_failed(run: list[str]) -> set[str]:
    """The error lines a failed loader printed just before its own "... failed (exit N)" line. That line reports them; counted again as
    "other errors" they made different one-night failures look like one load failing for six nights (2026-12-25)."""
    out: set[str] = set()
    for i, line in enumerate(run):
        if not re.search(r"\bfailed \(exit \d+\)", line):
            continue
        for j in range(i - 1, max(-1, i - 400), -1):
            if re.search(r"\bfailed \(exit \d+\)", run[j]):
                break
            if "Traceback (most recent call last)" in run[j]:            # can follow a progress line with no line end
                chained = any("exception" in x and ("During handling" in x or "direct cause" in x) for x in run[max(0, j - 3):j])
                out.update(x for x in run[j:i] if "Traceback (most" in x or "Error:" in x)
                if not chained:
                    break
    return out


def board_steps(script: Path | None = None) -> dict[str, list[str]]:
    """{nightly step: the leaderboards it rebuilds}, read from scripts/nightly.sh."""
    text = (script or ROOT / "scripts" / "nightly.sh").read_text()
    return {m[1]: m[2].split(",") for m in re.finditer(r'src "([^"]+)" [^;&|\n]*?load\.py boards --only ([\w,-]+)', text)}


def put_right(names, since: dt.datetime, conn=None) -> dict[str, dt.datetime]:
    """{load: when it worked} for the loads that failed after `since` and have worked again: the log only knows the night, so a rerun during the day
    was reported as still stalled the next morning (owner, 2026-12-28). Boards: every one rebuilt since the failure. Other loads: the update register."""
    if conn is None:
        import psycopg
        from psycopg.rows import dict_row
        from app.config import DATABASE_URL
        try:                                    # its own connection: the website's pool is not open in this script
            with psycopg.connect(DATABASE_URL, row_factory=dict_row, connect_timeout=15) as c:
                return put_right(names, since, c)
        except Exception as e:  # noqa: BLE001 - cannot tell: the failure stays in the report
            print(f"could not check for reruns: {type(e).__name__}")
            return {}
    reg = {r["step"]: r for r in conn.execute("SELECT step, checked, failed, down_tried FROM dataset_updates WHERE step = ANY(%s)", (list(names),)).fetchall()}
    boards, out = board_steps(), {}
    for name in names:
        r = reg.get(name) or {"checked": None, "failed": None}
        after = max(since, r["failed"] or since)
        if name in boards:                      # a step that only queued its boards for 19:05 also ends well: the boards themselves are asked
            b = conn.execute("SELECT count(*) AS n, min(refreshed_at) AS oldest FROM board_meta WHERE slug = ANY(%s)", (boards[name],)).fetchone()
            when = b["oldest"] if b["n"] == len(boards[name]) else None
        else:
            when = max(filter(None, (r["checked"], r.get("down_tried"))), default=None)     # a source that is down is not a failure: it has its own line
        if when and when > after:
            out[name] = when
    return out


def run_start(run: list[str]) -> dt.datetime | None:
    m = re.search(r"(\d{4}-\d\d-\d\d \d\d:\d\d) UTC", run[0]) if run else None
    return dt.datetime.strptime(m[1], "%Y-%m-%d %H:%M").replace(tzinfo=dt.timezone.utc) if m else None


def check_loads(log_path: Path | None = None) -> list[Check]:
    """Each nightly load: its folders and files exist, and the latest run didn't fail. Failures go to repair_load
    (create what's missing, retry once, then escalate)."""
    out = []
    for key, name, _, _, needs in LOADS:
        missing = [p for p in needs if not os.path.exists(p)]
        out.append(Check(f"files {key}", f"Folders and files for {name}", not missing,
                         ("missing " + ", ".join(missing)) if missing else "", "create_paths" if missing else None,
                         missing, kind="data"))
    nl = log_path or LOGS / "nightly.log"
    if not nl.exists():
        return out + [Check("nightly", "The nightly data loads", False, f"{nl} missing", kind="data")]
    age = (time.time() - nl.stat().st_mtime) / 3600
    out.append(Check("nightly", "The nightly data loads ran", age < 30, f"log not written for {age:.0f} hours"
                     if age >= 30 else f"last written {age:.0f} hours ago", kind="data"))
    run = last_run(nl.read_text(errors="replace").splitlines())
    claimed = tracebacks_of_failed(run)
    for key, name, fail_re, cmd, _ in LOADS:
        bad = [line for line in run if re.search(fail_re, line)]
        claimed.update(bad)
        if key in RETRIED and RETRIED[key][0]:
            out.append(Check(f"load {key}", f"Nightly load: {name}", True, "failed in the nightly run; " + RETRIED[key][1],
                             kind="data"))
            continue
        # worked since (the retry at the end of the night, or a rerun by day): on 2027-01-02 seven of the 53 loads in the text had already run again
        steps = {m[1] for line in bad if (m := LOADER_FAILED.match(line))}
        since = run_start(run)
        fine = put_right(list(steps), since) if steps and since and log_path is None else {}
        if steps and set(fine) == steps:
            out.append(Check(f"load {key}", f"Nightly load: {name}", True,
                             f"failed in the nightly run; worked again {max(fine.values()).astimezone(CENTRAL):%b %-d %H:%M} Central", kind="data"))
            continue
        missing = sorted({m for line in bad for m in re.findall(r"No such file or directory: '([^']+)'", line)})
        out.append(Check(f"load {key}", f"Nightly load: {name}", not bad, "; ".join(bad[-3:])[:600],
                         "retry_load" if bad else None, (key, cmd, missing), kind="data", urgent=True))
    # Every other loader that failed gets its own line and its own count of nights (2026-12-24: they shared one bucket, so SAM one
    # night and an upload error the next read as one loader stuck for five).
    named: dict[str, list[str]] = {}
    for line in run:
        m = LOADER_FAILED.match(line)
        if m and line not in claimed and m[1] != "render_static":
            named.setdefault(m[1], []).append(line)
    began = run_start(run)
    again = put_right(list(named), began) if named and began and log_path is None else {}      # a log given by hand is read as it is
    for name, bad in named.items():
        claimed.update(bad)
        claimed.update(line for line in run if line.startswith((name + " ", name + ": ")))      # "property NY failed: ..." is the same failure
        out.append(Check(f"load {name}", f"Nightly load: {name}", name in again,
                         f"failed in the nightly run; worked again, or found its source down, {again[name].astimezone(CENTRAL):%b %-d %H:%M} Central" if name in again
                         else "; ".join(bad[-3:])[:600], kind="data", urgent=True))
    up = [line for line in run if line.startswith("raw archive upload failed: ")]
    claimed.update(up)
    claimed.update(line for line in run if line.startswith("raw archive: FAILED"))        # the same uploads, as they happened
    from_ = sorted({line.split(": ", 1)[1].split("/")[0] for line in up})
    out.append(Check("load raw_archive", "Raw file archive uploads", not up,
                     f"{len(up)} uploads failed ({', '.join(from_)}), the last: {up[-1][27:][:300]}" if up else "", kind="data"))
    # Errors no load claims (a traceback with no "... failed" line): reported, not retried.
    # A loader's own progress/summary line ({"built": 0, "cached": 25, "failed": 0}) is a count, not an error: "failed": 0 is a pass,
    # and "built: 0, cached: all" means nothing was new (owner, 2026-11-28: the major-companies preload tripped this every night).
    other = [line for line in run if re.search(r"\bfailed\b|^Traceback|Error:", ZERO_FAILED.sub("", line)) and line not in claimed and "source down" not in line
             and not site_is_down(line)
             and "render_static failed" not in line and "backing off before retry" not in line and not COUNT_LINE.match(line)]
    # counted by the error itself, so a different error the next night is night 1, not "night 6"
    which = " " + re.sub(r"[\W\d]+", " ", other[-1])[:60].strip() if other else ""
    out.append(Check("load other" + which, "Nightly loads: other errors", not other, "; ".join(other[-3:])[:600], kind="data", urgent=True))
    out.append(Check("render_static", "Nightly fallback page render", not any("render_static failed" in x for x in run),
                     "render_static failed", "render_static"))
    return out


def check_sources(conn=None) -> list[Check]:
    """A source that is down is a problem only from its third day on (owner, 2026-12-30); until then it is a note in the 8:11 report."""
    from loader import datasets, db
    try:
        if conn is None:
            with db.connect() as c:
                return check_sources(c)
        out = []
        for o in datasets.outs(conn):
            c = Check(SOURCE + o["name"], f"Source down: {o['name']}", not o["long"],
                      f"down {o['days']} days, our data unchanged, tried again every {datasets.RETRY_HOURS} hours ({o['why']})", kind="data")
            c.since = o["since"].date().isoformat()
            out.append(c)
        return out
    except Exception as e:  # noqa: BLE001 - the database check reports a database that is away
        print(f"could not read the sources that are down: {type(e).__name__}")
        return []


def run_checks() -> list[Check]:
    with httpx.Client(headers={"User-Agent": "furp-health-check"}) as client:
        return check_pages(client) + check_memory() + check_fallback() + check_home_snapshot() + check_db() + check_server() + check_sources()


# --- repairs ------------------------------------------------------------------------------------------------

def _sh(cmd: list[str], timeout: int = 1800) -> tuple[bool, str]:
    try:
        r = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=timeout)
        return r.returncode in (0, 9), (r.stdout + r.stderr).strip()[-300:]
    except Exception as e:  # noqa: BLE001
        return False, f"{type(e).__name__}: {e}"


def _creatable(p: str) -> bool:
    return os.path.abspath(p).startswith(CREATABLE)


def create_paths(paths) -> tuple[bool, str]:
    """Missing folders, and missing log files (created empty): only under CREATABLE."""
    made, refused = [], []
    for p in paths:
        if os.path.exists(p):
            continue
        if not _creatable(p):
            refused.append(p)
            continue
        path = Path(p)
        if path.suffix in (".log", ".txt", ".json", ".csv"):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        else:
            path.mkdir(parents=True, exist_ok=True)
        made.append(p)
    msg = (("created " + ", ".join(made)) if made else "nothing to create") + \
          (("; not allowed to create " + ", ".join(refused)) if refused else "")
    return not refused, msg


def repair_load(key: str, cmd: list[str], missing: list[str]) -> tuple[bool, str]:
    """A failed nightly load: create what it was missing, retry it once (output in health-retries.log)."""
    steps = []
    if missing:
        ok, msg = create_paths(missing)
        steps.append(msg)
    t = time.time()
    try:
        with open(LOGS / "health-retries.log", "a") as f:
            f.write(f"=== {dt.datetime.now():%Y-%m-%d %H:%M} retry {key}: {' '.join(cmd[1:])}\n")
            f.flush()
            env = {**os.environ, "PYTHONPATH": str(ROOT)}
            r = subprocess.run(cmd, cwd=ROOT, stdout=f, stderr=subprocess.STDOUT, timeout=RETRY_TIMEOUT, env=env)
        ok = r.returncode in (0, 9)              # 9 = checked, nothing new
        steps.append(f"retried the load: {'done' if ok else f'failed again (exit {r.returncode})'} in "
                     f"{(time.time() - t) / 60:.0f} min")
    except Exception as e:  # noqa: BLE001
        ok = False
        steps.append(f"retry failed: {type(e).__name__}: {e}")
    if not ok:
        steps.append("escalated: needs a person (see health-retries.log)")
    RETRIED[key] = (ok, "; ".join(steps))
    return ok, "; ".join(steps)


def clear_failure(key: str) -> None:
    """A retry that worked: the register's count of failures in a row starts again (loader/datasets.py)."""
    name = next((x[2] for x in LOADS if x[0] == key), "").removesuffix(" failed")
    if name and "|" not in name:
        subprocess.run([PY, "-m", "loader.datasets", "record", name, "0"], cwd=ROOT, capture_output=True, timeout=120)


def describe(c: Check) -> str:
    """What the repair for this check would do (for --dry-run and the report)."""
    if not c.repair:
        if c.key.startswith(SOURCE):
            return "none needed here: it is tried again by itself until the source answers"
        if c.kind in ("content", "perf"):
            return (f"none: a {'speed' if c.kind == 'perf' else 'content'} problem; a restart would not fix it, "
                    "so it needs a code or data fix")
        return "none available, needs a person"
    if c.repair == "retry_load":
        key, cmd, missing = c.arg
        return (f"create {', '.join(missing)}, then " if missing else "") + \
            f"retry the load once ({' '.join(cmd[1:])}), then escalate if it fails again"
    arg = c.arg
    if c.repair == "refresh_boards":
        return f"rebuild boards {', '.join(arg or [])}"
    if c.repair == "install_cron":
        return f"reinstall /etc/cron.d/{arg.name}"
    if c.repair == "create_index":
        return f"build the unique index on {arg[0]} ({arg[1]})"
    if c.repair == "create_paths":
        return f"create {', '.join(arg or [])}"
    return {"restart_app": "restart the app (a process failure)", "render_static": "re-render the fallback pages", "home_snapshot": "rebuild the front page snapshot",
            "refresh_ideas": "rebuild today's insights pool", "renew_cert": "renew the TLS certificate",
            "clean_disk": "trim old system logs and temporary files"}.get(c.repair, c.repair)


def repair(name: str, arg=None) -> tuple[bool, str]:
    if name == "create_paths":
        return create_paths(arg or [])
    if name == "retry_load":
        ok, msg = repair_load(*arg)
        if ok:
            clear_failure(arg[0])
        return ok, msg
    if name == "restart_app":
        ok, out = _sh(["sudo", "systemctl", "restart", "np-explorer"], 120)
        for _ in range(12):
            time.sleep(5)
            try:
                if httpx.get(LOCAL + "/", timeout=10).status_code == 200:
                    return True, "restarted the app"
            except Exception:  # noqa: BLE001
                pass
        return False, "restarted the app, but it still doesn't answer: " + out
    if name == "home_snapshot":
        ok, out = _sh(["sh", "-c", f"set -a; . ./.env; set +a; {PY} -m app.homesnap rebuild --force"], 300)
        return ok, "rebuilt the front page snapshot" if ok else out
    if name == "render_static":
        ok, out = _sh(["sh", "-c", f"set -a; . ./.env; set +a; {PY} scripts/render_static.py"], 300)
        return ok, "re-rendered the fallback pages" if ok else out
    if name == "refresh_boards":
        from app.boards import BY_SLUG
        from loader import db
        from loader.boards import refresh_board
        done = []
        for slug in arg or []:
            with db.connect() as conn:
                refresh_board(conn, BY_SLUG[slug])
                conn.commit()
            done.append(slug)
        return True, "rebuilt " + ", ".join(done)
    if name == "refresh_ideas":
        ok, out = _sh([PY, "-m", "app.ideas", "refresh"], 1800)
        return ok, "rebuilt today's insights pool" if ok else out
    if name == "renew_cert":
        ok, out = _sh(["sudo", "certbot", "renew", "--quiet"], 600)
        if ok:
            _sh(["sudo", "systemctl", "reload", "nginx"], 60)
        return ok, "renewed the certificate" if ok else out
    if name == "install_cron":
        ok, out = _sh(["sudo", "install", "-m", "644", str(arg), f"/etc/cron.d/{arg.name}"], 60)
        return ok, f"reinstalled /etc/cron.d/{arg.name}" if ok else out
    if name == "create_index":
        import psycopg
        from app.config import DATABASE_URL
        table, col = arg
        try:
            with psycopg.connect(DATABASE_URL, autocommit=True) as conn:
                conn.execute("SET maintenance_work_mem = '2GB'")
                conn.execute(f"CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS {table}_{col}_key_repair ON {table} ({col})")
            return True, f"built the unique index on {table} ({col})"
        except Exception as e:  # noqa: BLE001
            return False, f"{type(e).__name__}: {e}"
    if name == "clean_disk":
        _sh(["sudo", "journalctl", "--vacuum-time=14d"], 300)
        _sh(["sudo", "find", "/tmp", "-type", "f", "-mtime", "+7", "-delete"], 300)
        return True, "trimmed system logs over 14 days old and temporary files over 7 days old"
    return False, "no repair for this"


def rkey(c: Check) -> str:
    if isinstance(c.arg, Path):
        return f"{c.repair} {c.arg.name}"
    if c.repair == "retry_load":
        return f"retry_load {c.arg[0]}"
    if c.repair == "create_paths":
        return f"create_paths {','.join(c.arg)}"
    return f"{c.repair} {'.'.join(c.arg)}" if isinstance(c.arg, tuple) else str(c.repair)


# --- history: how many nights in a row each check has failed --------------------------------------------------------

def load_state(path: Path = STATE) -> dict:
    try:
        return json.loads(path.read_text())
    except Exception:  # noqa: BLE001 - first run, or unreadable: start over
        return {}


def update_state(state: dict, failing: list[Check], today: dt.date) -> dict:
    """{check key: {first, last, nights, what}} for the checks failing now. A check failing again the next night adds
    a night; a gap of more than one night starts over; a second run on the same day changes nothing."""
    out = {}
    for c in failing:
        prev = state.get(c.key)
        last = dt.date.fromisoformat(prev["last"]) if prev else None
        if prev and last == today:
            out[c.key] = prev
        elif prev and (today - last).days == 1:
            out[c.key] = {**prev, "last": today.isoformat(), "nights": prev["nights"] + 1, "what": c.what}
        else:
            out[c.key] = {"first": today.isoformat(), "last": today.isoformat(), "nights": 1, "what": c.what}
    return out


def seed_state(failing: list[Check], today: dt.date) -> dict:
    """No history yet: rebuild it from the nightly site-check notices already sent (owner_notices), so problems that
    were failing before the history existed count their nights from when they started."""
    try:
        import psycopg
        from app.config import DATABASE_URL
        with psycopg.connect(DATABASE_URL, connect_timeout=10) as conn:
            rows = conn.execute("""SELECT created::date, body FROM owner_notices WHERE topic = 'Site check'
                                   AND created > now() - interval '30 days' ORDER BY created DESC""").fetchall()
    except Exception:  # noqa: BLE001
        return {}
    by_day: dict[dt.date, str] = {}
    for day, body in rows:
        by_day.setdefault(day, "")
        by_day[day] += body
    out = {}
    for c in failing:
        nights, day = 0, today - dt.timedelta(days=1)
        while f"- {c.what}:" in by_day.get(day, "") or f"- NEW after repairs: {c.what}:" in by_day.get(day, ""):
            nights, day = nights + 1, day - dt.timedelta(days=1)
        if nights:
            first = today - dt.timedelta(days=nights)
            out[c.key] = {"first": first.isoformat(), "last": (today - dt.timedelta(days=1)).isoformat(),
                          "nights": nights, "what": c.what}
    return out


def save_state(state: dict, path: Path = STATE) -> None:
    try:
        path.write_text(json.dumps(state, indent=1, sort_keys=True))
    except OSError:
        print(f"could not write {path}")


# --- report -------------------------------------------------------------------------------------------------

def report(first: list[Check], repairs: dict, second: list[Check], history: dict | None = None,
           dry_run: bool = False) -> tuple[str, str]:
    history = history or {}
    after = {c.key: c for c in second}
    failed = [c for c in first if not c.ok]
    new = [c for c in second if not c.ok and c.key not in {f.key for f in failed}]
    still = [c for c in failed if not after.get(c.key, c).ok]
    stuck = [c for c in still + new if history.get(c.key, {}).get("nights", 0) >= STUCK_NIGHTS or c.urgent or c.key.startswith(SOURCE)]
    # STUCK first, oldest first, then the rest in check order.
    failed.sort(key=lambda c: (c not in stuck, history.get(c.key, {}).get("first", "9999")))
    if not failed and not new:
        subject = f"Site check, all {len(first)} checks passed"
    else:
        subject = (f"Site check, {len(failed)} problem{'s' if len(failed) != 1 else ''}, "
                   + (f"{len(plan(failed))} repairs planned (dry run)" if dry_run else
                      f"{len(failed) - len(still)} fixed, {len(still) + len(new)} still open"))
    if stuck:
        since = min(getattr(c, "since", None) or history.get(c.key, {}).get("first") or dt.date.today().isoformat() for c in stuck)
        subject = f"{len(stuck)} STUCK since {since}, " + subject
    lines = [("DRY RUN: nothing repaired, emailed or recorded. " if dry_run else "") + subject, ""]
    for c in failed:
        a = after.get(c.key, c)
        fix = repairs.get(rkey(c))
        h = history.get(c.key)
        tag = (f"STUCK since {c.since}: " if c.key.startswith(SOURCE) else
               f"STUCK, failing {h['nights']} nights in a row since {h['first']}: " if c in stuck and h else
               "STUCK (urgent, from the first night): " if c in stuck else
               f"(failing {h['nights']} nights in a row since {h['first']}) " if h and h["nights"] > 1 else "")
        lines.append(f"- {tag}{c.what}: {c.detail or 'failed'}  [{c.kind}]")
        if dry_run:
            lines.append("  Would repair: " + describe(c))
            continue
        lines.append("  Repair: " + (("done: " if fix[0] else "tried, failed: ") + fix[1] if fix else describe(c)
                                     if not c.repair else "not attempted"))
        lines.append(f"  Now: {'FIXED' if a.ok else 'STILL FAILING: ' + (a.detail or 'failed')}")
    for c in new:
        lines.append(f"- NEW after repairs: {c.what}: {c.detail or 'failed'}")
    if failed or new:
        lines.append("")
    lines.append(f"Checked: {len(first)} items (app, {len(PAGES)} pages, memory, fallback pages, database, leaderboards, "
                 f"insights pool, email, {len(LOADS)} nightly loads and their files, sitemap, disk, certificate, cron, "
                 f"dev server).")
    passed = [c.what for c in second if c.ok]
    lines.append(f"Passing now: {len(passed)} of {len(second)}.")
    return subject, "\n".join(lines) + "\n"


def plan(checks: list[Check]) -> list[Check]:
    """The failing checks to repair, each repair once (one restart for many pages). A restart only for process
    failures, whatever repair a check names."""
    out, seen = [], set()
    for c in checks:
        if c.ok or not c.repair or rkey(c) in seen:
            continue
        if c.repair == "restart_app" and c.kind != "process":
            continue
        seen.add(rkey(c))
        out.append(c)
    return out


def text_failed(bad: list[Check]) -> bool:
    """One short text naming every failed load; the same set is not texted twice in 20 hours."""
    from app import emergency
    from app.load_why import grouped
    said = "; ".join(grouped([reason_of(c) for c in bad])).replace("failed last night", "failed tonight")
    return emergency.text("loads " + "|".join(sorted(c.key for c in bad)), f"{said[:270]}. Tell Claude.", hours=20)


def reason_of(c: Check) -> tuple[str, str]:
    """(whose load, why it failed in a few words)."""
    from app.load_why import name_of, why
    name = c.what.removeprefix("Nightly load: ")
    if c.key.startswith("load other"):
        name = name_of(c.detail) or name
    return name, why(c.detail)


def loads_only(log_path: Path | None = None) -> int:
    """--loads, run by scripts/nightly.sh: tonight's failed loads, one retry where there is one, then a text at once."""
    # from the queue (NP_TRIES) every load was already tried again, with waits between: a last long try here would run into the quiet half hour
    for c in [] if os.environ.get("NP_TRIES") else plan([c for c in check_loads(log_path) if c.key.startswith("load ")]):
        repair(c.repair, c.arg)
    bad = [c for c in check_loads(log_path) if not c.ok and c.key.startswith("load ")]
    print("load check:", "; ".join(c.what for c in bad) or "every load worked")
    if bad:
        text_failed(bad)
    return 0


def main() -> int:
    if "--loads" in sys.argv:
        return loads_only()
    from app import mailer
    from app.config import REPORT_FROM, REPORT_TO
    dry = "--dry-run" in sys.argv
    today = dt.date.today()
    first = run_checks()
    repairs: dict[str, tuple[bool, str]] = {}
    if not dry and "--no-repair" not in sys.argv:
        for c in plan(first):
            repairs[rkey(c)] = repair(c.repair, c.arg)
        if repairs:
            time.sleep(20)
    second = run_checks() if repairs else first
    state = load_state()
    failing = [c for c in second if not c.ok]
    history = update_state(state or seed_state(failing, today), failing, today)
    subject, text = report(first, repairs, second, history, dry_run=dry)
    print(text)
    if dry:
        return 0
    save_state(history)
    if "--no-email" not in sys.argv:
        loads_bad = [c for c in failing if c.urgent and c.key.startswith("load ")]
        if loads_bad:
            text_failed(loads_bad)
        now_bad = [c for c in failing if c.urgent and c not in loads_bad]            # the rest is in the 7:10 text, in plain words
        if now_bad:
            from app import emergency
            emergency.text("health", f"{len(now_bad)} nightly check(s) failing: {now_bad[0].what}: {now_bad[0].detail[:110]}. "
                           + ("Auto-repair tried and failed." if repairs else "No auto-repair for this.") + " Tell Claude.", hours=20)
        ok = mailer.notify_owner("Site check", subject, text) or mailer.send({"From": REPORT_FROM, "To": REPORT_TO, "Subject": mailer.report_subject(subject), "TextBody": text,
                          "MessageStream": "outbound"})
        print("emailed" if ok else "email failed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
