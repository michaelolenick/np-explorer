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


_db_cache: dict = {}


def db_approved(today: date | None = None) -> bool:
    """The owner approved today on the /admin/openrouter page (a row in openrouter_approvals: both servers share it).
    Looked up at most once a minute per server."""
    import time
    day = today or date.today()
    hit = _db_cache.get(day)
    if hit and time.monotonic() - hit[0] < 60:
        return hit[1]
    ok = False
    try:
        from app import db
        with db.conn() as conn:
            if conn.execute("SELECT to_regclass('openrouter_approvals') AS t").fetchone()["t"]:
                ok = bool(conn.execute("SELECT 1 FROM openrouter_approvals WHERE day = %s AND NOT revoked", (day,)).fetchone())
    except Exception:  # noqa: BLE001 - unsure means no
        ok = False
    _db_cache.clear()
    _db_cache[day] = (time.monotonic(), ok)
    return ok


def allowed(today: date | None = None) -> bool:
    """True while openrouter_ok.txt says `until <date>` (date not passed), or the owner approved today on the web page."""
    if _file_allowed(today):
        return True
    return db_approved(today)


def _file_allowed(today: date | None = None) -> bool:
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


WHY_GENERAL = ("FURP uses its own AI first (Claude, then OpenAI directly). OpenRouter is only the second opinion: when those "
               "could not turn a visitor's plain-English question into a search, other models can be tried through "
               "OpenRouter, which costs credits. Batch jobs (categorizing organizations, ordering funds) can also use it "
               "when you say so. Nothing goes to OpenRouter unless you approve it or the request is from a person, "
               "under the daily cap.")


def ask_owner(what: str, why: str = "", detail: str = "") -> bool:
    """Email the owner once a day (per reason) asking to approve OpenRouter, saying why FURP wanted it and why this
    time, with a link only the owner can use (Google sign-in). True when an email went out."""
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
        from app import db, mailer
        from app.config import SITE_URL
        try:
            with db.conn() as conn:
                conn.execute(REQUESTS_SQL)
                conn.execute("INSERT INTO openrouter_requests (what, why, detail) VALUES (%s, %s, %s)",
                             (what[:300], why[:2000], detail[:4000]))
        except Exception:  # noqa: BLE001 - the page just shows less
            log.exception("llm: recording the request")
        link = f"{SITE_URL}/admin/openrouter"
        body = (f"Something on FURP wanted to use OpenRouter (credits) and has no approval from you, so nothing was sent there.\n\n"
                f"WHAT: {what}\n\n"
                f"WHY THIS ONE: {why or 'no further detail was recorded for this request.'}\n"
                + (f"\n{detail}\n" if detail else "")
                + f"\nWHY FURP USES OPENROUTER AT ALL: {WHY_GENERAL}\n\n"
                f"TO APPROVE TODAY ({day}): open {link} and sign in with Google as yourself (nobody else can open it), then press "
                f"Approve. Or tell Claude \"approve OpenRouter today\". Until then the site answers with its normal error "
                f"and nothing goes to OpenRouter. This email comes at most once a day per reason.")
        return mailer.send({"From": mailer.address("alerts", "FURP"), "To": OWNER,
                            "Subject": f"FURP: approve OpenRouter? {what[:70]}", "TextBody": body})
    except Exception:  # noqa: BLE001 - asking must never break a page
        log.exception("llm: approval email")
        return False


REQUESTS_SQL = """CREATE TABLE IF NOT EXISTS openrouter_requests (
    id bigserial PRIMARY KEY, at timestamptz NOT NULL DEFAULT now(), what text, why text, detail text)"""
APPROVALS_SQL = """CREATE TABLE IF NOT EXISTS openrouter_approvals (
    day date PRIMARY KEY, approved_at timestamptz NOT NULL DEFAULT now(), approved_by text, revoked boolean NOT NULL DEFAULT false)"""


def cap_story() -> tuple[str, str]:
    """(why, detail) for the daily-cap email: what the calls were for today, in plain numbers."""
    try:
        from app import db
        with db.conn() as conn:
            rows = conn.execute("""SELECT at, model, outcome, detail FROM llm_attempts
                                   WHERE at::date = current_date AND step = 'plan' ORDER BY at""").fetchall()
        orr = [r for r in rows if "/" in r["model"] and r["outcome"] != "needs approval"]
        firsts = [r for r in rows if "/" not in r["model"] and not r["model"].startswith("openai:")]
        reasons: dict[str, int] = {}
        for r in firsts:
            reasons[r["outcome"]] = reasons.get(r["outcome"], 0) + 1
        person = sum(1 for r in firsts if (r["detail"] or "").startswith("person:"))
        nonperson = sum(1 for r in firsts if (r["detail"] or "").startswith("non-person:"))
        qs: dict[str, int] = {}
        for r in firsts:
            d = (r["detail"] or "")
            q = d.split(": ", 1)[1] if ": " in d else ""
            if q:
                qs[q] = qs.get(q, 0) + 1
        top = sorted(qs.items(), key=lambda kv: -kv[1])[:5]
        why = (f"Visitors typed plain-English questions into the search box. For {len(firsts)} of them, FURP's own first "
               f"model could not turn the question into a supported search ("
               + ", ".join(f"{n} x '{k}'" for k, n in reasons.items()) + "), so each was retried on OpenRouter models: "
               f"{len(orr)} OpenRouter calls today, which is the daily cap.")
        lines = []
        if person or nonperson:
            lines.append(f"Who asked (judged by browser signals): {person} looked like people, {nonperson} did not.")
        if top:
            lines.append("Most frequent questions today:\n" + "\n".join(f"  {n} x {q[:120]}" for q, n in top))
        if not lines:
            lines.append("The question text was not recorded before today's change; from now on each question and whether it "
                         "looked like a person is saved with the attempt.")
        return why, "\n".join(lines)
    except Exception:  # noqa: BLE001
        return "", ""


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
            # OpenRouter model ids look like vendor/model; the first-model rows (claude-..., no slash) and the direct
            # OpenAI rows ("openai:...") are not OpenRouter calls and no longer count against the cap.
            return conn.execute("SELECT count(*) AS n FROM llm_attempts WHERE at::date = current_date "
                                "AND model LIKE '%%/%%' AND model NOT LIKE 'openai:%%' AND outcome <> 'needs approval'").fetchone()["n"]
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
        why, detail = cap_story()
        ask_owner(f"the daily cap of {DAILY_CAP} OpenRouter backup calls was reached", why, detail)
        return False
    return True


# --- Who may trigger an AI call at all (owner, 2026-12-12) ----------------------------------------------------------
# A verified search crawler, and any client that has not run JavaScript (no furp_js cookie, which static/site.js sets),
# gets no AI call: the cache, the rules and the plain name search answer it. People keep normal access.
JS_COOKIE = "furp_js"
ai_ok = contextvars.ContextVar("ai_client_ok", default=None)     # None: not a web request (nightly jobs, tests)


def client_may_use_ai(request) -> bool:
    return looks_human(request) and request.cookies.get(JS_COOKIE) == "1"
