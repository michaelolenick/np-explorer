"""The daily finds email ("Get Ideas"): every morning, PER_EMAIL surprising finds from public records for anyone who signs up,
drawn from the home page's nightly pool of checked suggestions (app/ideas.py). Not news stories, though reporters
find story ideas in them (owner, 2026-10-22).

- Signup boxes: the front page (under the suggested searches), the bottom of search result, person, organization and
  leaderboard pages, the footer link and /get-ideas itself. Each posts email + src (where it was); static/site.js
  sends it in place (header X-FURP-Signup) and shows "Check your email to confirm" without leaving the page. src is
  kept on the signup event and counted by location in the usage report.
- A sample email: /get-ideas/sample (a small window from the boxes).

- Signup (/get-ideas): email address only. SINGLE OPT-IN since 2026-11-28 (owner: the confirmation email was not
  reaching people, 1 of 42 signups confirmed): the address is active at once and we send a short welcome email (Postmark,
  transactional stream) with a one-click unsubscribe (List-Unsubscribe headers plus a link). Asking again for an
  active address sends nothing; the page never says whether an address is already on the list. Bot checks: the hidden
  "website" field, a form returned in under 3 seconds, and 5 signups per IP per hour; a form older than a day is NOT a
  bot (cached pages carry old tokens, and silently dropping real people was the worst failure).
- Old confirmation links keep working (/get-ideas/confirm just activates).
- Every morning (cron, deploy/cron/np-ideas) send_daily() emails each active subscriber PER_EMAIL suggestions picked
  at random from that night's pool (a different set per reader, the same set if the job is rerun that day), through
  Postmark's broadcast stream. Each suggestion links to its static search URL on the site. Replies go to
  REPLY_TO.
- Unsubscribe: every email links to /get-ideas/unsubscribe?t=<token>; one press of the button there unsubscribes
  (a plain link would be followed by the link scanners many newsrooms run, unsubscribing people who never asked).
  Postmark's own List-Unsubscribe header gives mail apps a true one-click button; Postmark then rejects sends to that
  address (InactiveRecipient), and we mark it unsubscribed.
- Every signup, verification, send and unsubscribe is a row in idea_email_events; the daily usage report counts them
  (counts()).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import html
import logging
import os
import random
import re
import secrets
import threading
import sys
from urllib.parse import parse_qs, quote

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app import contact, db, mailer, turnstile
from app.config import INFO_EMAIL

# Links in every email point at the real site, whichever server sends it: mail sent from dev once carried dev.furp.org links (2026-11-28).
SITE_URL = os.environ.get("EMAIL_SITE_URL", "https://furp.org")

log = logging.getLogger("np.reporters")
router = APIRouter()

FROM = mailer.address("ideas", "furp.org")
REPLY_TO = "reporters@furp.org"
PER_EMAIL = 5                   # then a link to the day's page; the number is never shown (owner, 2026-10-23)
POSTMARK = "https://api.postmarkapp.com"
BATCH = 400                     # Postmark takes up to 500 messages per batch call
SIGNUP_LIMIT = contact.HourlyLimit(2)                     # per IP: 2 an hour ...
SIGNUP_DAY_LIMIT = contact.HourlyLimit(3, 86400)        # ... and 3 a day (a household or an office is not 24 in a week)
BOT_GMAIL_LIMIT = contact.HourlyLimit(1)
ALLIANCE_URL = f"{SITE_URL}/contact?topic=Join+the+FURP+Alliance"
SOURCES = {"share": "shared links", "home": "front page", "results": "result pages", "person": "result pages", "org": "result pages",
           "leaderboard": "result pages", "footer": "footer", "page": "signup page", "today": "today page"}
INTRO = ("Surprising things in public records, each linked to a search that has already been run and checked on "
         "furp.org. They aren't news stories, though reporters will spot some good story ideas.")
NOTE = ("Using any of this? Please cite furp.org, and tell a friend: it's free, and it stays free when people "
        "spread the word.")


def subject_for(n: int, day: dt.date) -> str:
    return f"Interesting finds from public records, {day:%B} {day.day}"      # no number (owner, 2026-10-23)


def footer_text(unsub: str, with_unsub: bool = True) -> str:
    """The end of every email: support, the Alliance, contact, unsubscribe (once)."""
    return (f"Support FURP and open data: {SITE_URL}/support\nJoin the FURP Alliance: {ALLIANCE_URL}\n"
            f"Contact us: {SITE_URL}/contact\n" + (f"Unsubscribe: {unsub}\n" if with_unsub else ""))


def footer_html(unsub: str, with_unsub: bool = True) -> str:
    return (f'<p><a href="{SITE_URL}/support" style="{BUTTON}">SUPPORT FURP AND OPEN DATA</a></p>'
            f'<p><a href="{html.escape(ALLIANCE_URL)}" style="color:#000">Join the FURP Alliance</a> &middot; '
            f'<a href="{SITE_URL}/contact" style="color:#000">Contact us</a>'
            + (f' &middot; <a href="{html.escape(unsub)}" style="color:#000">Unsubscribe</a>' if with_unsub else "") + '</p>')


# --- sharing (owner, 2026-11-28): every email can be forwarded and every finding shared ------------------------------
BLURB = "furp.org is free public-records search for nonprofits, contractors and companies."
SHORT = "Free public-records search for nonprofits, contractors and companies:"
FORWARD_SUBJECT = "FURP: free public-records search"


def share_tag(url: str, campaign: str) -> str:
    """The URL with utm_source=email&utm_medium=share&utm_campaign=<email type>, so the report counts visits from shares."""
    return url + ("&" if "?" in url else "?") + f"utm_source=email&utm_medium=share&utm_campaign={campaign}"


def _mailto(subject: str, body: str) -> str:
    """A mailto: link, kept short and readable (slashes and colons stay as they are) so it also works as plain text."""
    return f"mailto:?subject={quote(subject, safe='')}&body={quote(body, safe=':/,.')}"


def forward_url(campaign: str) -> str:
    return _mailto(FORWARD_SUBJECT, f"{SHORT} {share_tag(SITE_URL + '/', campaign)}")


def share_links(campaign: str) -> dict:
    """One short set of links that share FURP itself: LinkedIn, X and email (owner, 2026-11-28: short, one line)."""
    page = share_tag(SITE_URL + "/", campaign)
    return {"LinkedIn": "https://www.linkedin.com/sharing/share-offsite/?url=" + quote(page, safe=""),
            "X": "https://twitter.com/intent/tweet?text=" + quote("FURP: free public-records search") + "&url=" + quote(page, safe=""),
            "Email": forward_url(campaign)}


def share_text(campaign: str) -> str:
    return "People are interested. Share FURP: " + " | ".join(f"{k} {v}" for k, v in share_links(campaign).items())


def share_html(campaign: str) -> str:
    links = " &middot; ".join(f'<a href="{html.escape(v)}" style="color:#000;font-weight:bold">{k}</a>'
                              for k, v in share_links(campaign).items())
    return f'<p>People are interested. Share FURP: {links}</p>'


# --- data ---------------------------------------------------------------------------------------

def _event(conn, kind: str, sub_id: int | None, detail: str | None = None) -> None:
    conn.execute("INSERT INTO idea_email_events (kind, subscriber_id, detail) VALUES (%s, %s, %s)",
                 (kind, sub_id, detail))


# Test addresses never count: not in the daily report, not in the owner's signup notices, not in the STUCK check, not in the list's size
# (owner, 2026-12-09 and 2026-12-18). example.com/.org/.net can never be a real inbox; signup-test@furp.org and furp.test@gmail.com are
# the nightly signup e2e (scripts/signup_e2e.py); e2e-* and test-* are tests. They are TAGGED: idea_subscribers.is_test (migration 0085;
# a trigger sets it from this same pattern on any insert, tests and the e2e script set it too) and every count filters on the tag.
TEST_EMAIL_RX = r"(@([a-z0-9-]+\.)*example\.(com|org|net)$|^signup-test@furp\.org$|^furp\.test@gmail\.com$|^(e2e|test)[-_+][^@]*@)"
NOT_TEST = "NOT EXISTS (SELECT 1 FROM idea_subscribers tt WHERE tt.id = {col} AND tt.is_test)"


def is_test_address(email: str) -> bool:
    return bool(re.search(TEST_EMAIL_RX, email or "", re.I))


def mark_test(email: str) -> None:
    """Tag an address as a test (idea_subscribers.is_test); tests and scripts/signup_e2e.py call it for the addresses they create."""
    with db.conn() as conn:
        conn.execute("UPDATE idea_subscribers SET is_test = true WHERE email = %s AND NOT is_test", (email.lower(),))


def delete_test_subscribers(emails: list[str]) -> int:
    """Unsubscribe and delete test subscribers and their events and sends (tests and the nightly e2e clean up after themselves,
    owner 2026-12-18). ONLY rows tagged is_test (or matching the test pattern, which the tag follows) go; a real subscriber is never touched."""
    emails = [e.lower() for e in emails if e]
    if not emails:
        return 0
    with db.conn() as conn:
        ids = [r["id"] for r in conn.execute("SELECT id FROM idea_subscribers WHERE email = ANY(%s) AND is_test", (emails,)).fetchall()]
        if not ids:
            return 0
        conn.execute("UPDATE idea_subscribers SET status = 'unsubscribed', unsubscribed = now() WHERE id = ANY(%s) AND status <> 'unsubscribed'", (ids,))
        conn.execute("DELETE FROM idea_email_events WHERE subscriber_id = ANY(%s)", (ids,))
        conn.execute("DELETE FROM idea_email_sends WHERE subscriber_id = ANY(%s)", (ids,))
        conn.execute("DELETE FROM idea_subscribers WHERE id = ANY(%s)", (ids,))
    return len(ids)


_tl = threading.local()                                  # the Postmark ErrorCode of this thread's last welcome send


def _postmark(path: str, payload) -> tuple[int, object]:
    token = os.environ.get("POSTMARK_SERVER_TOKEN")
    if not token:
        return 0, {"Message": "POSTMARK_SERVER_TOKEN is not set"}
    def post(body):
        r = httpx.post(POSTMARK + path, json=body, timeout=60, headers={
            "X-Postmark-Server-Token": token, "Accept": "application/json", "Content-Type": "application/json"})
        return r.status_code, (r.json() if r.headers.get("content-type", "").startswith("application/json") else {})
    try:
        return post(payload)
    except httpx.HTTPError as e:
        return 0, {"Message": type(e).__name__}


def blocked(conn, email: str) -> bool:
    """Addresses that never get mail: opt-outs (outreach_optouts) and the owner's never-email list."""
    if email in NEVER_EMAIL:
        return True
    try:
        return bool(conn.execute("SELECT 1 FROM outreach_optouts WHERE lower(email) = %s", (email,)).fetchone())
    except Exception:  # noqa: BLE001
        return False


NEVER_EMAIL = {"lschust1@oberlin.edu"}


WELCOME_FINDS = 5


def welcome_message(email: str, token: str, ideas: list[dict] | None = None) -> dict:
    """The welcome email. Owner, 2026-12-03: show the finds IN the email, then a click to see more."""
    unsub = f"{SITE_URL}/get-ideas/unsubscribe?t={token}"
    camp = "welcome"
    ideas = ideas or []
    more_url = f"{SITE_URL}/today"
    sender = FROM.split('<')[-1].rstrip('>')
    finds_text = ("Here are a few finds to start with, each linked to a search that has already been run and checked:\n\n"
                  + "\n\n".join(f"{i + 1}. {x['question']}\n   {SITE_URL}{x['url']}" for i, x in enumerate(ideas))
                  + f"\n\nSee more finds: {more_url}\n\n") if ideas else f"See today's finds: {more_url}\n\n"
    text = (f"You're subscribed. Every morning you'll get a few surprising finds from public records on furp.org "
            f"({SITE_URL}). More arrive tomorrow morning.\n\n{finds_text}"
            f"If this landed in spam, please click \u201cNot spam\u201d and add {sender} to your contacts, so the daily email reaches your inbox.\n\n"
            f"Didn't sign up, or changed your mind? Use the unsubscribe link at the bottom: one click and it stops.\n\n"
            f"{share_text(camp)}\n\n"
            f"Questions? Reply to this email or write to {REPLY_TO}.\n\n{footer_text(unsub)}")
    items = "".join(f'<li style="margin:0 0 10px"><a href="{html.escape(SITE_URL + x["url"])}" style="color:#000">'
                    f'{html.escape(x["question"])}</a></li>' for x in ideas)
    finds_html = (f'<p style="font-size:16px;font-weight:bold">A few finds to start with</p>'
                  f'<p>Each is linked to a search that has already been run and checked.</p>'
                  f'<ol style="padding-left:24px">{items}</ol>'
                  f'<p><a href="{more_url}" style="{BUTTON}">SEE MORE FINDS</a></p>') if ideas else \
        f'<p><a href="{more_url}" style="{BUTTON}">SEE TODAY\'S FINDS</a></p>'
    body = _wrap(f"""<p><strong>You're subscribed.</strong></p>
<p>Every morning you'll get a few surprising finds from public records on furp.org. More arrive tomorrow morning.</p>
{finds_html}
<p>If this landed in spam, please click &ldquo;Not spam&rdquo; and add {html.escape(sender)} to your contacts, so the daily email reaches your inbox.</p>
<p>Didn't sign up, or changed your mind? Use <strong>Unsubscribe</strong> at the bottom: one click and it stops.</p>
{share_html(camp)}
<hr style="border:0;border-top:2px solid #000;margin:20px 0">{footer_html(unsub)}""")
    return {"From": FROM, "To": email, "ReplyTo": REPLY_TO, "Subject": "You're subscribed: surprising finds from public records",
            "TextBody": text, "HtmlBody": body, "MessageStream": "outbound", "Tag": "welcome",
            "Headers": [{"Name": "List-Unsubscribe", "Value": f"<{unsub}>"},
                        {"Name": "List-Unsubscribe-Post", "Value": "List-Unsubscribe=One-Click"}]}


def welcome_finds(sub_id: int) -> list[dict]:
    """Today's finds for a new reader (the same kind the daily email carries); empty when none are ready."""
    try:
        from app.ideas import pool_date
        day = pool_date()
        pool = _pool(day)
        return pick(pool, sub_id, day, WELCOME_FINDS) if len(pool) >= WELCOME_FINDS else []
    except Exception:  # noqa: BLE001 - the welcome still goes out, with the button
        return []


def send_welcome(sub_id: int, email: str, token: str) -> bool:
    """The welcome email; records welcome_sent or welcome_failed. A refused (inactive) address is unsubscribed."""
    status, resp = _postmark("/email", welcome_message(email, token, welcome_finds(sub_id)))
    with db.conn() as conn:
        if status == 200:
            _event(conn, "welcome_sent", sub_id)
        else:
            code = resp.get("ErrorCode") if isinstance(resp, dict) else None
            _tl.code = code
            _event(conn, "welcome_failed", sub_id, f"{status} {code}")
            if code == 300:                                  # Postmark: illegal address. Never retried; the person is told
                conn.execute("UPDATE idea_subscribers SET status = 'unsubscribed', unsubscribed = now() WHERE id = %s", (sub_id,))
                _event(conn, "unsubscribed", sub_id, "postmark 300 invalid address")
            if code == 406:                                  # Postmark: inactive recipient (bounced or unsubscribed there)
                conn.execute("UPDATE idea_subscribers SET status = 'unsubscribed', unsubscribed = now() WHERE id = %s", (sub_id,))
                _event(conn, "unsubscribed", sub_id, "postmark inactive recipient")
    return status == 200


def signup(email: str, src: str = "page") -> bool:
    """Single opt-in: the address is active at once and gets a welcome email with a one-click unsubscribe. True when the
    welcome went out (or the address is already active, which gets nothing new)."""
    return signup_result(email, src) == "ok"


def signup_result(email: str, src: str = "page") -> str:
    """"ok", "invalid" (not a sendable address: validated here again, and Postmark's 300 lands here too) or "failed"."""
    from app import emailcheck
    clean, problem = emailcheck.check(email)
    if problem:
        return "invalid"
    email = clean.lower()
    _tl.code = None
    with db.conn() as conn:
        if blocked(conn, email):
            return "ok"                                      # looks like it worked; nothing is ever sent
        if emailcheck.bot_like(email):
            log.warning("signup: dot-salted gmail address flagged")
        # One inbox, one subscription: Gmail dot and plus variants count as the address already on the list.
        twin = None
        if emailcheck.canonical(email) != email or email.split("@")[1] in emailcheck.GMAIL:
            twin = conn.execute("""SELECT id, status FROM idea_subscribers WHERE email <> %s AND email ~* '@(gmail|googlemail)\\.com$'
                                   AND replace(split_part(split_part(lower(email), '@', 1), '+', 1), '.', '') = %s
                                   AND status = 'active' LIMIT 1""",
                                (email, emailcheck.canonical(email).split("@")[0])).fetchone()
        if twin:
            _event(conn, "signup_repeat", twin["id"], f"{src} (same inbox, other spelling)")
            return "ok"
        row = conn.execute("SELECT id, status, token FROM idea_subscribers WHERE email = %s", (email,)).fetchone()
        if row and row["status"] == "active":
            _event(conn, "signup_repeat", row["id"], src)
            return "ok"
        if row:
            conn.execute("""UPDATE idea_subscribers SET status = 'active', confirmed = now(), created = now(),
                            unsubscribed = NULL WHERE id = %s""", (row["id"],))
            sub_id, token = row["id"], row["token"]
        else:
            token = secrets.token_urlsafe(24)
            sub_id = conn.execute("""INSERT INTO idea_subscribers (email, token, status, confirmed, is_test) VALUES (%s, %s, 'active', now(), %s)
                                     RETURNING id""", (email, token, is_test_address(email))).fetchone()["id"]
        _event(conn, "signup", sub_id, src)
    _tell_owner("Email signup", f"{email} subscribed from {src} (active)", email=email)
    if send_welcome(sub_id, email, token):
        return "ok"
    return "invalid" if getattr(_tl, "code", None) == 300 else "failed"


def activate_pending(days: int = 30, status=print, only: list[str] | None = None) -> dict:
    """One-off (owner, 2026-11-28): every signup still pending from the last `days` days becomes active and gets the
    welcome email. Skips example.com test addresses, opt-outs and the never-email list. Safe to rerun: a welcome is sent once."""
    with db.conn() as conn:
        rows = conn.execute("""SELECT id, email, token FROM idea_subscribers WHERE status = 'pending'
                               AND created > now() - make_interval(days => %s)
                               AND (%s::text[] IS NULL OR email = ANY(%s)) ORDER BY id""", (days, only, only)).fetchall()
    out = {"pending": len(rows), "activated": 0, "welcomed": 0, "skipped_test": 0, "skipped_blocked": 0, "failed": 0}
    for r in rows:
        em = r["email"].lower()
        if em.endswith("@example.com") or em.endswith(".example.com"):
            out["skipped_test"] += 1
            continue
        with db.conn() as conn:
            if blocked(conn, em):
                out["skipped_blocked"] += 1
                continue
            conn.execute("UPDATE idea_subscribers SET status = 'active', confirmed = now() WHERE id = %s AND status = 'pending'", (r["id"],))
            _event(conn, "activated_by_owner", r["id"], "single opt-in 2026-11-28")
            done = conn.execute("SELECT 1 FROM idea_email_events WHERE subscriber_id = %s AND kind = 'welcome_sent'", (r["id"],)).fetchone()
        out["activated"] += 1
        if done:
            continue
        if send_welcome(r["id"], em, r["token"]):
            out["welcomed"] += 1
        else:
            out["failed"] += 1
    status(str(out))
    return out


def confirm(token: str) -> bool:
    with db.conn() as conn:
        row = conn.execute("""UPDATE idea_subscribers SET status = 'active', confirmed = now()
                              WHERE token = %s AND status IN ('pending', 'active') RETURNING id""", (token,)).fetchone()
        if row:
            _event(conn, "verified", row["id"])
            email = conn.execute("SELECT email FROM idea_subscribers WHERE id = %s", (row["id"],)).fetchone()["email"]
    if row:
        _tell_owner("Email signup", f"{email} confirmed (now active)", email=email)
    return bool(row)


def _tell_owner(subject: str, body: str, email: str | None = None) -> None:
    """Owner, 2026-11-06: a quiet line in the owner's daily email for every signup and confirmation, to watch for
    an uptick. Never in the visitor's way: queued, and a failure to queue is only logged. Test addresses are never reported
    (owner, 2026-12-18): by the tag when the subscriber is on the list, else by the address."""
    if email and is_test_address(email):
        return
    try:
        if email:
            with db.conn() as conn:
                row = conn.execute("SELECT is_test FROM idea_subscribers WHERE email = %s", (email.lower(),)).fetchone()
            if row and row["is_test"]:
                return
        from app import mailer
        mailer.notify_owner("Email signups", subject, body)
    except Exception:  # noqa: BLE001
        log.warning("signup notice not queued")


def unsubscribe(token: str, how: str = "link") -> bool:
    with db.conn() as conn:
        row = conn.execute("""UPDATE idea_subscribers SET status = 'unsubscribed', unsubscribed = now()
                              WHERE token = %s AND status <> 'unsubscribed' RETURNING id""", (token,)).fetchone()
        if row:
            _event(conn, "unsubscribed", row["id"], how)
    return bool(row)


def counts(conn, start: dt.datetime, end: dt.datetime) -> dict:
    """For the daily usage report: events in the window, the list's size now, signups and welcome emails by source, and
    visits that came from shared links (utm_medium=share)."""
    by = {r["kind"]: r["n"] for r in conn.execute("""
        SELECT kind, count(*) AS n FROM idea_email_events e WHERE ts >= %s AND ts < %s AND """ + NOT_TEST.format(col="e.subscriber_id") + """ GROUP BY 1""",
                                                  (start, end)).fetchall()}
    subs = conn.execute("SELECT count(*) FILTER (WHERE status = 'active') AS a, "
                        "count(*) FILTER (WHERE status = 'pending') AS p FROM idea_subscribers WHERE NOT is_test").fetchone()
    where = {"front page": 0, "result pages": 0, "footer": 0, "signup page": 0, "today page": 0, "shared links": 0}
    src_rows = conn.execute("""SELECT s.detail AS src, count(*) AS signups,
                                      count(*) FILTER (WHERE EXISTS (SELECT 1 FROM idea_email_events w WHERE w.subscriber_id = s.subscriber_id
                                                                     AND w.kind = 'welcome_sent' AND w.ts >= s.ts)) AS welcomed
                               FROM idea_email_events s WHERE s.kind = 'signup' AND s.ts >= %s AND s.ts < %s AND """ + NOT_TEST.format(col="s.subscriber_id") + """ GROUP BY 1""",
                            (start, end)).fetchall()
    by_source = {}
    for r in src_rows:
        k = SOURCES.get(r["src"] or "page", "signup page")
        where[k] = where.get(k, 0) + r["signups"]
        d = by_source.setdefault(k, {"signups": 0, "welcomed": 0})
        d["signups"] += r["signups"]
        d["welcomed"] += r["welcomed"]
    no_welcome = conn.execute("""SELECT count(*) AS n FROM idea_email_events s WHERE s.kind = 'signup' AND s.ts >= %s AND s.ts < %s
                                   AND s.ts < now() - interval '30 minutes' AND NOT EXISTS (
                                     SELECT 1 FROM idea_email_events w WHERE w.subscriber_id = s.subscriber_id
                                     AND w.kind = 'welcome_sent' AND w.ts >= s.ts) AND """ + NOT_TEST.format(col="s.subscriber_id"),
                             (start, end)).fetchone()["n"]
    shares = {}
    try:
        for r in conn.execute("""SELECT coalesce(meta->>'utm_campaign', '?') AS c, count(*) AS n, count(DISTINCT visitor_id) AS v FROM events
                                 WHERE name = 'page' AND ts >= %s AND ts < %s AND meta->>'utm_source' = 'email'
                                 AND meta->>'utm_medium' = 'share' AND ua_class = 'human' GROUP BY 1""", (start, end)).fetchall():
            shares[r["c"]] = {"visits": r["n"], "visitors": r["v"]}
    except Exception:  # noqa: BLE001
        conn.rollback()
    return {"signups": by.get("signup", 0), "verifications": by.get("verified", 0), "welcomes_sent": by.get("welcome_sent", 0),
            "welcomes_failed": by.get("welcome_failed", 0), "signups_without_welcome": no_welcome, "emails_sent": by.get("sent", 0),
            "send_failures": by.get("send_failed", 0), "unsubscribes": by.get("unsubscribed", 0),
            "active_subscribers": subs["a"], "pending_confirmation": subs["p"], "by_source": by_source, "share_visits": shares,
            **{f"signups_{k.replace(' ', '_')}": v for k, v in where.items()}}


# --- the email ----------------------------------------------------------------------------------

FONT = "font-family:'Courier New',Courier,monospace"
BUTTON = (f"{FONT};display:inline-block;border:2px solid #000;padding:8px 16px;color:#000;font-weight:bold;"
          "text-decoration:none")


def _wrap(inner: str) -> str:
    return (f'<!doctype html><html><body style="margin:0;background:#fff;color:#000">'
            f'<div style="{FONT};font-size:14px;line-height:1.5;color:#000;background:#fff;padding:16px;'
            f'max-width:680px">'
            f'<p style="font-weight:bold;letter-spacing:0.05em">FURP.ORG / PUBLIC DATA EXPLORER</p>{inner}'
            f"</div></body></html>")


def pick(pool: list[dict], sub_id: int, day: dt.date, k: int = PER_EMAIL) -> list[dict]:
    """k ideas at random, seeded by reader and day: each reader gets a different set, and a rerun the same day
    sends the same one."""
    seed = int(hashlib.sha256(f"{sub_id}:{day.isoformat()}".encode()).hexdigest()[:16], 16)
    return random.Random(seed).sample(pool, min(k, len(pool)))


PM_UNSUB = "{{{ pm:unsubscribe }}}"      # Postmark's own link on its broadcast stream; placing it ourselves stops it adding a second footer


def render_email(ideas: list[dict], token: str, day: dt.date, broadcast: bool = False) -> tuple[str, str, str]:
    """(subject, text, html) for one reader. broadcast=True (the daily send) puts Postmark's unsubscribe link in our footer,
    so the email has one unsubscribe link, not ours and Postmark's."""
    camp = "daily"
    unsub = PM_UNSUB if broadcast else f"{SITE_URL}/get-ideas/unsubscribe?t={token}"
    subject = subject_for(len(ideas), day)
    lines = [f"{i + 1}. {x['question']}\n   {SITE_URL}{x['url']}" for i, x in enumerate(ideas)]
    talk = (f"Reporters: we like talking to you. Hit reply (it goes to {REPLY_TO}) for help with the data, a source, "
            "an interview, a podcast, or whatever you're working on.")
    all_url = f"{SITE_URL}/today/{day.isoformat()}"
    text = (f"{subject}\n\n{INTRO}\n\n" + "\n\n".join(lines) + f"\n\nMore of today's finds: {all_url}"
            + f"\n\n{share_text(camp)}\n\n{NOTE}\n\n{talk}\n\n{footer_text(unsub)}")
    items = "".join(f'<li style="margin:0 0 10px"><a href="{html.escape(SITE_URL + x["url"])}" '
                    f'style="color:#000">{html.escape(x["question"])}</a></li>' for x in ideas)
    body = _wrap(f"""<p style="font-size:16px;font-weight:bold">Finds from public records</p>
<p>{html.escape(INTRO)}</p>
<ol style="padding-left:24px">{items}</ol>
<p><a href="{html.escape(all_url)}" style="color:#000;font-weight:bold">More of today's finds</a></p>
{share_html(camp)}
<hr style="border:0;border-top:2px solid #000;margin:20px 0">
<p>{html.escape(NOTE)}</p>
<p>{html.escape(talk)}</p>
{footer_html(unsub)}
<p style="font-size:12px">You're getting this because you signed up for the daily finds email at furp.org.</p>""")
    return subject, text, body


def _pool(day: dt.date, check: bool = False) -> list[dict]:
    """That night's pool ({id, question, url}); the latest pool if tonight's isn't there. Only finds that passed the
    freshness gate; check=True (the daily send) asks the sources again first."""
    from app import ideas, insights
    with db.conn() as conn:
        rows = conn.execute("""SELECT id FROM home_ideas
                               WHERE pool = coalesce((SELECT max(pool) FROM home_ideas WHERE pool <= %s),
                                                     (SELECT max(pool) FROM home_ideas))
                               ORDER BY id""", (day,)).fetchall()
    ids = [r["id"] for r in rows]
    if check:
        with db.conn() as conn:
            slugs = conn.execute("SELECT intent->>'slug' AS slug FROM home_ideas WHERE id = ANY(%s) "
                                 "AND intent->>'intent' = 'insight'", (ids,)).fetchall()
        insights.verify([r["slug"] for r in slugs])
    return ideas.fetch(ids, publish=True)


def send_daily(day: dt.date | None = None, only: str | None = None, status=print) -> int:
    """Email every active subscriber (or only the address `only`) once for `day`. Returns emails sent."""
    from app.ideas import pool_date
    day = day or pool_date()
    pool = _pool(day, check=True)
    if len(pool) < 10:
        status(f"get-ideas: pool too small ({len(pool)}), nothing sent")
        return 0
    with db.conn() as conn:
        subs = conn.execute("""SELECT s.id, s.email, s.token FROM idea_subscribers s
                               WHERE s.status = 'active' AND (%s::text IS NULL OR s.email = %s)
                                 AND NOT EXISTS (SELECT 1 FROM idea_email_sends x
                                                 WHERE x.subscriber_id = s.id AND x.day = %s)
                               ORDER BY s.id""", (only, only, day)).fetchall()
    sent = 0
    for i in range(0, len(subs), BATCH):
        chunk = subs[i:i + BATCH]
        msgs, picks = [], []
        for s in chunk:
            chosen = pick(pool, s["id"], day)
            subject, text, body = render_email(chosen, s["token"], day, broadcast=True)
            msgs.append({"From": FROM, "To": s["email"], "ReplyTo": REPLY_TO, "Subject": subject, "TextBody": text,
                         "HtmlBody": body, "MessageStream": "broadcast", "Tag": "get-ideas"})
            picks.append([x["id"] for x in chosen])
        code, resp = _postmark("/email/batch", msgs)
        results = resp if isinstance(resp, list) else [{"ErrorCode": -1, "Message": str(resp)}] * len(chunk)
        with db.conn() as conn:
            for s, ids, r in zip(chunk, picks, results):
                if code == 200 and r.get("ErrorCode") == 0:
                    conn.execute("INSERT INTO idea_email_sends (subscriber_id, day, idea_ids) VALUES (%s, %s, %s) "
                                 "ON CONFLICT DO NOTHING", (s["id"], day, ids))
                    _event(conn, "sent", s["id"])
                    sent += 1
                elif r.get("ErrorCode") == 406:            # Postmark: inactive recipient (unsubscribed or bounced)
                    conn.execute("UPDATE idea_subscribers SET status = 'unsubscribed', unsubscribed = now() "
                                 "WHERE id = %s", (s["id"],))
                    _event(conn, "unsubscribed", s["id"], "postmark inactive recipient")
                else:
                    _event(conn, "send_failed", s["id"], f"{code} {r.get('ErrorCode')}")
    status(f"get-ideas: {sent} of {len(subs)} emails sent for {day}")
    return sent


# --- pages --------------------------------------------------------------------------------------

def _render(request: Request, template: str, **ctx) -> HTMLResponse:
    from app.main import render  # app.main includes this router, so import at call time
    return render(request, template, **ctx)


def _form(request: Request, email: str = "", errors: list | None = None, status_code: int = 200,
          src: str = "page") -> HTMLResponse:
    return _render(request, "get_ideas.html", status_code=status_code, state="form", email=email,
                   errors=errors or [], token=contact.issue_token(), per_email=PER_EMAIL, reply_to=REPLY_TO,
                   src=src if src in SOURCES else "page")


@router.get("/get-ideas", response_class=HTMLResponse)
def page(request: Request, sent: int = 0, src: str = "page"):
    if request.query_params.get("utm_medium") == "share":
        src = "share"
    if sent:
        return _render(request, "get_ideas.html", state="sent", per_email=PER_EMAIL, reply_to=REPLY_TO)
    return _form(request, src=src)


CHECK_EMAIL = ("You're subscribed. A welcome email is on its way. Check your spam folder: if it is there, "
               "click \u201cNot spam\u201d so tomorrow's email reaches your inbox.")


def is_bot_signup(raw: dict, now: float | None = None) -> bool:
    """The hidden field filled in, or a form returned faster than a person can. NOT a stale or missing token: pages
    served from cache carry old tokens, and dropping a real person silently is worse than letting a bot through
    (the IP limit still applies)."""
    if raw.get("website"):
        return True
    age = contact.token_age(raw.get("t", ""), now)
    return age is not None and age < contact.MIN_SECONDS


@router.post("/get-ideas", response_class=HTMLResponse)
async def submit(request: Request):
    """A signup from any box. In place (static/site.js sends X-FURP-Signup): JSON {ok, message}. Otherwise the
    page flow: a redirect to "check your email", or the form again with the problem."""
    from fastapi.responses import JSONResponse
    from starlette.concurrency import run_in_threadpool
    inline = request.headers.get("x-furp-signup") == "1"
    body = (await request.body())[:4000].decode("utf-8", "replace")
    raw = {k: v[0] for k, v in parse_qs(body, keep_blank_values=True).items()}
    src = raw.get("src") if raw.get("src") in SOURCES else "page"

    def answer(ok: bool, message: str, status: int = 200, errors: list | None = None):
        if inline:
            return JSONResponse({"ok": ok, "message": message}, status_code=status)
        if ok:
            return RedirectResponse("/get-ideas?sent=1", status_code=303)
        return _form(request, raw.get("email", "")[:254], errors or [message], status, src)

    if is_bot_signup(raw):
        return answer(True, CHECK_EMAIL)                                     # look like it worked
    from app import emailcheck
    email, problem = emailcheck.check((raw.get("email") or "")[:300])
    if problem:
        return answer(False, problem, 400)
    ip = request.client.host if request.client else "unknown"
    if not turnstile.is_e2e(request.headers.get("x-furp-e2e", "")):          # our own nightly test skips both checks
        if not await run_in_threadpool(turnstile.verify, raw.get("cf-turnstile-response", ""), ip):
            return answer(False, "We couldn't confirm you're not a robot. Please try again.", 400)
        if not (SIGNUP_LIMIT.allow(ip) and SIGNUP_DAY_LIMIT.allow(ip)):
            return answer(False, "Too many signups from your connection. Please try again later.", 429)
    if emailcheck.bot_like(email) and not BOT_GMAIL_LIMIT.allow(ip):     # dot-salted Gmail: logged, and one try an hour
        log.warning("signup: dot-salted gmail limited")
        return answer(False, "Too many signups from your connection. Please try again later.", 429)
    result = await run_in_threadpool(signup_result, email, src)
    if result == "invalid":
        return answer(False, "Please check your email address.", 400)
    if result != "ok":
        if inline:
            return JSONResponse({"ok": False, "message": f"Sorry, our mail service didn't answer. Please try again "
                                                        f"in a few minutes, or email {INFO_EMAIL}."}, status_code=502)
        return _render(request, "get_ideas.html", status_code=502, state="failed", info_email=INFO_EMAIL,
                       per_email=PER_EMAIL, reply_to=REPLY_TO)
    return answer(True, CHECK_EMAIL)


@router.get("/get-ideas/sample", response_class=HTMLResponse)
def sample(request: Request):
    """What the morning email looks like: today's pool, a fixed sample of PER_EMAIL."""
    from app.ideas import pool_date
    from app.main import templates
    day = pool_date()
    pool = _pool(day)
    ideas = pick(pool, 0, day) if pool else []
    talk = (f"Reporters: we like talking to you. Hit reply (it goes to {REPLY_TO}) for help with the data, a source, "
            "an interview, a podcast, or whatever you're working on.")
    return templates.TemplateResponse(request, "get_ideas_sample.html", {
        "subject": subject_for(len(ideas), day), "sender": FROM, "ideas": ideas, "intro": INTRO, "note": NOTE,
        "talk": talk, "alliance_url": "/contact?topic=Join+the+FURP+Alliance"})


@router.get("/get-ideas/confirm", response_class=HTMLResponse)
def confirm_page(request: Request, t: str = ""):
    ok = bool(re.fullmatch(r"[A-Za-z0-9_-]{20,64}", t)) and confirm(t)
    return _render(request, "get_ideas.html", state="confirmed" if ok else "bad_link", per_email=PER_EMAIL,
                   reply_to=REPLY_TO, status_code=200 if ok else 404)


@router.get("/get-ideas/unsubscribe", response_class=HTMLResponse)
def unsubscribe_page(request: Request, t: str = ""):
    return _render(request, "get_ideas.html", state="unsubscribe", t=t, per_email=PER_EMAIL, reply_to=REPLY_TO)


@router.post("/get-ideas/unsubscribe", response_class=HTMLResponse)
async def unsubscribe_submit(request: Request):
    body = (await request.body())[:2000].decode("utf-8", "replace")
    t = (parse_qs(body).get("t") or request.query_params.getlist("t") or [""])[0]       # a mail app's one-click POST carries t in the URL
    if re.fullmatch(r"[A-Za-z0-9_-]{20,64}", t):
        unsubscribe(t)
    return _render(request, "get_ideas.html", state="unsubscribed", per_email=PER_EMAIL, reply_to=REPLY_TO)


if __name__ == "__main__":
    db.pool.open(wait=True)
    args = sys.argv[1:]
    if args[:1] == ["activate-pending"]:
        activate_pending(int(args[args.index("--days") + 1]) if "--days" in args else 30)
    if args[:1] == ["send"]:
        only = args[args.index("--only") + 1] if "--only" in args else None
        send_daily(only=only)
