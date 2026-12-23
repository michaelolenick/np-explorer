#!/usr/bin/env python3
"""The owner's text, EVERY day (owner, 2026-12-23): urgent items first, then usage. Cron 07:10 on the live site, on its
own so a late or failed report never stops it. If the numbers cannot be computed, the text says so.

    python scripts/daily_text.py           # send yesterday's
    python scripts/daily_text.py --show    # print it, send nothing
"""
from __future__ import annotations

import datetime as dt
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import db, nl_health, report, sms, traffic_report  # noqa: E402

spec = importlib.util.spec_from_file_location("search_watch", ROOT / "scripts" / "search_watch.py")
watch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(watch)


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
    head = "URGENT: " + "; ".join(items)[:300] if items else "Nothing urgent."
    return f"{head}\n{people}"


def build() -> str:
    day = dt.datetime.now(report.CHICAGO).date() - dt.timedelta(days=1)
    with db.conn() as conn:
        traffic_report.build(conn, day)
        cur, prev, base = (traffic_report.LAST[k] for k in ("cur", "prev", "base"))
        bad, total = nl_health.window(conn, *report.window(day))
        stuck = [r["subject"][:80] for r in conn.execute(
            "SELECT DISTINCT subject FROM owner_notices WHERE created > now() - interval '24 hours' AND subject ~ 'STUCK'").fetchall()]
    left = watch.key_remaining()
    p, m = cur["people"], cur["mcp"]
    usage = "\n".join([
        f"FURP {day:%a %b} {day.day}: {p['visitors']:,} people, {p['page_views']:,} pages, {p['searches']:,} searches.",
        f"New: {p['accounts']} accounts, {p['email_signups']} email. MCP: {m['users']} users, {m['calls']} calls.",
        f"Requests {cur['log']['requests']:,} ({traffic_report.change(cur['log']['requests'], prev['log']['requests'])}). "
        f"Search errors {bad}/{total}. Key " + ("?" if left is None else f"${left:.2f}") + " left."])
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
    ok = sms.send(text)
    print(f"{dt.datetime.now():%F %H:%M} sent={ok}\n{text}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
