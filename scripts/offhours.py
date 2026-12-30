"""Off-hours bulk loads for the shared database (cron on the dev box, 07:00 UTC = 02:00 Central).

Prod reads the same Postgres, so heavy writes run one task at a time, in small committed batches with pauses
(loader/usaspending.py honours /tmp/load_pause), with ANALYZE after each table and the dataset's leaderboards rebuilt
when its load completes. A run goes on until everything is loaded, at any hour (owner, 2026-10-25: no run window);
if it is still going at the next night's start, the new run exits (file lock). Each night picks up where the last
stopped:

1. FEC: every cycle reloaded whenever the FEC posts a newer file (one HEAD request per cycle), then person links
   for the reloaded cycles, the summary tables and the campaign contribution boards.
2. Lobbying: the crawl (filings posted since the last run, new and amended, then the backfill of older years)
   is started first, detached, as lda.SHARDS crawlers that share the API's 120/min, and runs at any time of day
   until caught up (API-bound, light on the database; advisory locks keep one crawler per shard and per filing
   period); then parse what has arrived, link and rebuild its boards.
3. USAspending: every fiscal year whose archive file is newer than the one loaded (the monthly archive, around the
   6th), then contract years that have not loaded (usa_runs), newest first; once every year is in, recipient links,
   summaries and the federal spending boards, rebuilt whenever new files have loaded since.
First each night: organizations' alternate names (loader/alt_names.py), and model suggestions for new large filers.

Usage: .venv/bin/python scripts/offhours.py   (logs to /var/log/np-explorer/offhours.log via cron)
"""

from __future__ import annotations

import datetime as dt
import fcntl
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from loader import db  # noqa: E402

LOBBYING_HOURS: float | None = None      # owner, 2026-10-25: no time cap; the crawl runs until it has caught up
FIRST_FY = 2007
LOCK_FILE = Path("/tmp/np-offhours.lock")


def log(msg: str) -> None:
    print(f"{dt.datetime.now(dt.timezone.utc):%Y-%m-%d %H:%M} {msg}", flush=True)


def analyze(*tables: str) -> None:
    with db.connect(autocommit=True) as conn:
        for t in tables:
            conn.execute(f"ANALYZE {t}")


def refresh_group(group: str) -> None:
    from app import boards as B
    from loader import boards as LB
    with db.connect() as conn:
        for b in B.BOARDS:
            if b.group == group:
                log(f"board {b.slug}: {LB.refresh_board(conn, b)} rows")


def done(key: str) -> bool:
    with db.connect() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS offhours_done (key text PRIMARY KEY, at timestamptz DEFAULT now())")
        conn.commit()
        return conn.execute("SELECT 1 FROM offhours_done WHERE key = %s", (key,)).fetchone() is not None


def mark(key: str) -> None:
    with db.connect() as conn:
        conn.execute("INSERT INTO offhours_done (key) VALUES (%s) ON CONFLICT (key) DO UPDATE SET at = now()", (key,))
        conn.commit()


def marked_at(key: str):
    done(key)                                     # creates offhours_done the first time
    with db.connect() as conn:
        r = conn.execute("SELECT at FROM offhours_done WHERE key = %s", (key,)).fetchone()
    return r[0] if r else None


def usaspending() -> int:
    """USAspending's new change files and the summaries of the recipients they touch (loader.usaspending update), then contract years not
    loaded yet. Everything is summarized again only when a whole year was added (owner, 2026-12-27: never re-read a whole dataset)."""
    from loader import usaspending as U
    rc = U.update(log)
    today = dt.date.today()
    current = today.year + (1 if today.month >= 10 else 0)
    with db.connect() as conn:
        have = {r[0] for r in conn.execute("SELECT DISTINCT fiscal_year FROM usa_runs WHERE kind = 'contract'").fetchall()}
    added = [fy for fy in range(current, FIRST_FY - 1, -1) if fy not in have]
    for fy in added:
        log(f"usaspending: contracts FY{fy}")
        U.load([fy], kinds=("contract",), status=log)
    if added:
        U.link_orgs(status=log)
        from app import fedspend
        fedspend.build_summaries(status=log)
        mark("usa-summaries")
    if added or rc == 0:
        analyze("usa_awards", "usa_officers", "usa_recipient_totals", "usa_person_links")
        refresh_group("fedspend")
    return 0 if added else rc


def fec() -> None:
    """Reload every cycle the FEC has posted a newer file for, then relink every cycle loaded since the last link
    build (or all of them, the first time) and rebuild the summary tables and boards."""
    from loader import fec, fec_links
    problem = None
    try:
        fec.refresh(status=log)
    except Exception as e:                        # noqa: BLE001 - relink whatever did load; retried later
        problem = e
    else:
        mark("fec-checked")
    built = marked_at("fec-links")
    with db.connect() as conn:
        newer = [r[0] for r in conn.execute("""SELECT DISTINCT cycle FROM fec_runs WHERE status = 'done'
                                               AND finished > %s ORDER BY 1""",
                                            (built or dt.datetime.min.replace(tzinfo=dt.timezone.utc),)).fetchall()]
    if built and not newer:
        if problem:
            raise problem                         # step() says whether the FEC was down or we failed
        return
    fec_links.build_all(status=log, cycles=newer if built else None)
    analyze("fec_person_links", "fec_committee_totals", "fec_donor_totals", "fec_org_committees")
    refresh_group("politics")
    mark("fec-links")
    if problem:
        raise problem


def start_lobbying_crawl() -> None:
    """Start the lobbying crawl as lda.SHARDS processes (owner, 2026-10-25: 4, together at the API's 120/min), so
    it runs past the window until caught up; shard 0 also fetches new and amended filings first. A shard still
    running from an earlier night holds its advisory lock, and the new copy logs that and exits."""
    import subprocess
    from loader import lda
    for i in range(lda.SHARDS):
        args = [sys.executable, "-m", "loader.lda", "crawl", "--shard", str(i), "--of", str(lda.SHARDS)]
        if LOBBYING_HOURS:
            args += ["--max-hours", str(LOBBYING_HOURS)]
        # Writes to this script's output (the cron log), from its own session so it outlives this run.
        subprocess.Popen(args, cwd=Path(__file__).resolve().parent.parent, start_new_session=True)
    log(f"lobbying crawl started ({lda.SHARDS} shards)")


def lobbying() -> None:
    from loader import lda
    from app import lobbying as L
    lda.parse(status=log)
    mark("lobbying-parsed")
    lda.link_orgs(status=log)
    L.build(status=log)
    analyze("lda_filings", "lda_activities", "lda_activity_lobbyists", "lda_client_years")
    refresh_group("lobbying")


FAILED: list[str] = []
RETRY = "--retry" in sys.argv


def step(name: str, fn, *args, **kw):
    """One dataset's turn. A failure is logged as one line and never stops the datasets after it (from December 20 to 27, 2026 the
    food recalls step timed out every night, and campaign finance, lobbying and federal awards behind it stopped updating)."""
    before, out, why = len(FAILED), None, ""
    try:
        out = fn(*args, **kw)
    except Exception as e:                        # noqa: BLE001
        from loader import source
        if source.is_down(e):                     # not a failure (owner, 2026-12-28): the data stays, `offhours.py --retry` tries again
            out, why = source.EXIT, source.words(e)
            log(f"{name}: source down, data unchanged, will retry: {why}")
        else:
            FAILED.append(name)
            why = f"{type(e).__name__}: {str(e).splitlines()[0][:300] if str(e) else ''}"
            log(f"{name} failed: {why}")
    try:                                          # the update register (loader/datasets.py)
        from loader import datasets
        with db.connect() as conn:
            if out != 3:                          # 3 = another run is on it; 9 = checked, nothing new
                datasets.record(conn, name, 1 if len(FAILED) > before else out if out in (9, 75) else 0, why, RETRY)
    except Exception as e:                        # noqa: BLE001
        log(f"update register: {type(e).__name__}")
    return out


def recalls() -> None:
    from loader import recalls as food_recalls
    if food_recalls.run(status=log):              # FDA food recalls, firms and links; {} when nothing is new
        refresh_group("recalls")
    mark("recalls-checked")


def retry() -> int:
    """Every hour (deploy/cron/np-source-retry): the loads of this script whose source was down at the last try, 12 hours ago."""
    from loader import datasets
    with db.connect() as conn:
        due = {s for s, _, _, now in datasets.down(conn) if now}
    for name, fn in (("food recalls", recalls), ("campaign finance", fec), ("lobbying", lobbying), ("federal awards", usaspending)):
        if name in due:
            log(f"{name}: trying the source again")
            step(name, fn)
    return 1 if FAILED else 0


def main() -> int:
    if not RETRY:
        step("lobbying crawl", start_lobbying_crawl)  # any time of day
    # One run at a time: if last night's run is still going, this one leaves it to finish. Held until exit; the
    # lobbying crawl started above does not inherit it.
    lock = open(LOCK_FILE, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log(f"an earlier off-hours run is still going (lock held on {LOCK_FILE}); exiting")
        return 0
    if RETRY:
        return retry()
    log("off-hours loads: start")
    # Recipient pages (app/fedspend.recipient) need this index; built once, off-hours (60 GB table).
    def uei_index() -> None:
        with db.connect(autocommit=True) as conn:
            conn.execute("CREATE INDEX CONCURRENTLY IF NOT EXISTS usa_awards_uei ON usa_awards (recipient_uei) "
                         "WHERE recipient_uei IS NOT NULL")
    step("recipient index", uei_index)
    from loader import alt_names
    step("alternate names", alt_names.build, status=log)                                   # short names, acronyms, DBAs (2 minutes)
    step("alternate name suggestions", alt_names.llm_suggest, limit=50_000, status=log)               # new large filers only
    step("food recalls", recalls)
    # Owner, 2026-10-22: leaderboards and ideas should draw from every dataset, so the campaign-money, lobbying and
    # federal-spending boards come first (federal spending from the years loaded so far, rebuilt in full once
    # every contract year is in); the remaining contract years load after.
    step("campaign finance", fec)
    step("lobbying", lobbying)
    def partial_summaries() -> None:
        from loader import usaspending as U
        from app import fedspend
        U.link_orgs(status=log)
        fedspend.build_summaries(status=log)
        analyze("usa_awards", "usa_recipient_totals", "usa_person_links")
        refresh_group("fedspend")
        mark("usa-summaries-partial")
    if not done("usa-summaries-partial"):
        step("federal award summaries", partial_summaries)
    step("federal awards", usaspending)
    log("off-hours loads: done for tonight" + (f"; failed: {', '.join(FAILED)}" if FAILED else ""))
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
