#!/usr/bin/env python3
"""Cron, every 5 minutes on the live site. Text and email the owner at once when (owner, 2026-12-23):
  - more than 5% of plain-English questions failed in the last hour (repeated every 2 hours while it goes on), or
  - the OpenRouter key is within $5 of its limit (once a day).
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import db, nl_health, report, sms  # noqa: E402

STATE = Path.home() / "furp-config" / "search_watch.json"
SHARE, NEAR_DOLLARS, REPEAT_HOURS = 0.05, 5.0, 2
EMAIL = "mfolenick@gmail.com"


def key_remaining() -> float | None:
    """Dollars left on the OpenRouter key; None when it has no limit or cannot be read."""
    try:
        r = httpx.get("https://openrouter.ai/api/v1/key", timeout=30,
                      headers={"Authorization": "Bearer " + os.environ["OPENROUTER_API_KEY"]})
        left = r.json()["data"].get("limit_remaining")
    except (httpx.HTTPError, KeyError, ValueError):
        print("could not read the key's limit")
        return None
    return None if left is None else float(left)


def doing(why: str) -> str:
    """What is being done about it, honestly: the site retries by itself; money needs the owner."""
    if "402" in why:
        return "OpenRouter is out of credit. You need to add credit."
    if "403" in why:
        return "The OpenRouter key hit its limit. You need to raise it."
    if "401" in why:
        return "The OpenRouter key was refused. You need a new key."
    return "Both models are failing. The site keeps retrying on its own; tell Claude if this repeats."


def alerts(bad: int, total: int, left: float | None, state: dict, now: dt.datetime, why: str = "") -> list[tuple[str, str]]:
    """(state key, message) for what is due now."""
    out = []
    if total and bad / total > SHARE:
        last = state.get("errors")
        if not last or now - dt.datetime.fromisoformat(last) >= dt.timedelta(hours=REPEAT_HOURS):
            out.append(("errors", f"FURP: search is failing, {bad} of {total} questions in the last hour. {doing(why)}"))
    if left is not None and left <= NEAR_DOLLARS and state.get("key") != now.date().isoformat():
        out.append(("key", f"FURP: OpenRouter key has ${max(left, 0):.2f} left. Search stops at $0. You need to raise its limit."))
    return out


def main() -> None:
    now = dt.datetime.now(dt.timezone.utc)
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    with db.conn() as conn:
        bad, total = nl_health.window(conn, now - dt.timedelta(hours=1), now)
        row = conn.execute("SELECT why FROM nl_health WHERE NOT ok ORDER BY at DESC LIMIT 1").fetchone() if bad else None
    for key, message in alerts(bad, total, key_remaining(), state, now, (row or {}).get("why") or ""):
        texted = sms.owner(message)
        report.REPORT_TO = EMAIL
        mailed, _ = report.send(message[:90], message, report.to_html(message))
        print(f"{now:%F %H:%M} {message} text={texted} email={mailed}")
        if texted or mailed:
            state[key] = now.date().isoformat() if key == "key" else now.isoformat()
            STATE.parent.mkdir(exist_ok=True)
            STATE.write_text(json.dumps(state))


if __name__ == "__main__":
    db.pool.open(wait=True)
    main()
