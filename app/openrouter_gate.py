"""OpenRouter only with the owner's say-so (owner, 2026-11-17: "if you ever need to fall back to openrouter do NOT do it
automatically. ALWAYS ask").

No code path may call OpenRouter unless `allowed()` is true. The approval is a file the owner (or Claude, after the
owner says yes in chat) writes: ~/furp-config/openrouter_ok.txt containing `until YYYY-MM-DD` (server date, inclusive).
Write today's date for a one-day yes; a past date, a missing file or anything else means no. When something needs
OpenRouter and has no approval, `ask_owner(what)` emails mfolenick@gmail.com (once a day per reason) and the caller
shows or logs that the owner was asked; nothing is retried through OpenRouter in the meantime.
"""

from __future__ import annotations

import contextvars
import logging
import os
import re
from datetime import date
from pathlib import Path

log = logging.getLogger("np.llm")
OWNER = "mfolenick@gmail.com"


def _dir() -> Path:
    return Path(os.environ.get("OPENROUTER_APPROVAL_DIR", "~/furp-config")).expanduser()


def allowed(today: date | None = None) -> bool:
    """True only while openrouter_ok.txt says `until <date>` and that date has not passed."""
    try:
        text = (_dir() / "openrouter_ok.txt").read_text()
    except OSError:
        return False
    m = re.search(r"until\s+(\d{4}-\d{2}-\d{2})", text)
    if not m:
        return False
    try:
        return (today or date.today()) <= date.fromisoformat(m.group(1))
    except ValueError:
        return False


def ask_owner(what: str) -> bool:
    """Email the owner once a day (per reason) asking to approve OpenRouter. True when an email went out."""
    day = date.today().isoformat()
    key = re.sub(r"[^a-z0-9]+", "-", what.lower())[:40].strip("-") or "llm"
    marker = _dir() / f"openrouter_asked_{day}_{key}.txt"
    try:
        if marker.exists():
            return False
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(what)
    except OSError:
        return False
    log.warning("llm: OpenRouter needs the owner's approval (%s)", what)
    try:
        from app import mailer
        body = (f"Something on FURP needs OpenRouter and has no approval from you, so it was NOT sent there.\n\n"
                f"What: {what}\n\nTo approve for today, tell Claude \"approve OpenRouter today\" (it writes "
                f"~/furp-config/openrouter_ok.txt with `until {day}`). Until then the site answers with its error "
                f"and nothing goes to OpenRouter. This email comes at most once a day per reason.")
        return mailer.send({"From": mailer.address("alerts", "FURP"), "To": OWNER,
                            "Subject": "FURP: approve OpenRouter? (not used until you say yes)", "TextBody": body})
    except Exception:  # noqa: BLE001 - asking must never break a page
        log.exception("llm: approval email")
        return False


# --- OpenRouter as the BACKUP for people (owner, 2026-12-01: "switch to open router as a backup but do try to filter
# out scrapers or other similar requests by non-humans") ---------------------------------------------------------
# The standing yes covers ONLY a search or question typed by what looks like a person, after every other model
# failed, up to a daily cap. Batch jobs (loader.ntee, loader.formd_order) and the LLM_VIA small calls still need the
# dated openrouter_ok.txt. Off switch: a file ~/furp-config/openrouter_backup_off.txt (any content).
human = contextvars.ContextVar("openrouter_human", default=False)
DAILY_CAP = int(os.environ.get("OPENROUTER_BACKUP_DAILY", "200"))
_PASTED_HINT = re.compile(r"^\s*try a\b|\[place\]|\[name\]|\[state\]", re.I)


def pasted_site_text(question: str) -> bool:
    """Our own hint or placeholder text pasted back into the box (2026-12-01: 'Try a census search like ... [place]')."""
    return bool(_PASTED_HINT.search(question or "")) or len(question or "") > 400


def looks_human(request) -> bool:
    """A browser a person is using: a browser user agent, not judged a script, with the headers every real browser
    sends. Not the cookie: a first visit from a shared link has none."""
    try:
        from app import analytics
        h = request.headers
        if analytics.classify_ua(h.get("user-agent", "")) != "human":
            return False
        if getattr(request.state, "bot_reason", None):
            return False
        if analytics.bot_reason(request, has_cookie=bool(request.cookies.get(analytics.COOKIE))):
            return False
        return bool(h.get("sec-fetch-mode")) or bool(h.get("accept-language"))
    except Exception:  # noqa: BLE001 - unsure means not a person
        return False


def _used_today() -> int:
    try:
        from app import db
        with db.conn() as conn:
            return conn.execute("SELECT count(*) AS n FROM llm_attempts WHERE at::date = current_date "
                                "AND model NOT LIKE 'openai:%%' AND outcome <> 'needs approval'").fetchone()["n"]
    except Exception:  # noqa: BLE001
        return DAILY_CAP


def backup_ok() -> bool:
    """May this request use OpenRouter as the backup? The dated approval always counts; otherwise only a request
    flagged human (set by the search route), with the off switch absent and under the daily cap."""
    if allowed():
        return True
    if not human.get() or (_dir() / "openrouter_backup_off.txt").exists():
        return False
    if _used_today() >= DAILY_CAP:
        ask_owner(f"the daily cap of {DAILY_CAP} OpenRouter backup calls was reached")
        return False
    return True
