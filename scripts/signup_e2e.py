"""Nightly end-to-end test of the email signup, with real delivery (owner, 2026-11-28).

The example.com test addresses "confirmed" without any email being delivered, so tests passed while real signups failed.
This signs up a real address (FURP_TEST_EMAIL, the furp.test@gmail.com test inbox; its app password is FURP_TEST_APP_PASSWORD in .env) through the public forms exactly as a visitor
would: from the signup page, an organization page and a result page, one after the other. For each it checks that the
address becomes active at once, that a welcome email is accepted and then DELIVERED (Postmark's own message status,
polled for a few minutes), and that the welcome lands in the test inbox and not in spam, that every furp.org link in it loads, that the one-click unsubscribe works (the List-Unsubscribe POST a mail app sends), which
also resets the address for the next source and the next night. The outcome goes to the table signup_e2e; scripts/health.py
turns a failure, or a night without a run, into an urgent (STUCK) alert.

    .venv/bin/python scripts/signup_e2e.py [--address a@b.org] [--base https://furp.org]
"""
from __future__ import annotations

import argparse
import os
import re
import sys
import time

import httpx

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.config  # noqa: E402,F401  (loads .env: FURP_TEST_EMAIL and the inbox password must be known before the address is chosen)

def _imap():
    import imaplib
    u, p = os.environ.get("FURP_TEST_EMAIL"), os.environ.get("FURP_TEST_APP_PASSWORD")
    if not (u and p):
        return None
    m = imaplib.IMAP4_SSL("imap.gmail.com")
    m.login(u, p)
    return m


def find_welcome(m, since_ids: dict, wait: int = 200):
    """Poll the test inbox (INBOX, then Spam) for a welcome email that was not there before. -> (folder, message) or (None, None)."""
    import email
    end = time.time() + wait
    while time.time() < end:
        for folder in ("INBOX", "[Gmail]/Spam"):
            m.select(f'"{folder}"')
            typ, data = m.search(None, '(SUBJECT "subscribed: surprising finds")')
            for num in reversed((data[0] or b"").split()):
                if num in since_ids.get(folder, set()):
                    continue
                typ, msg = m.fetch(num, "(RFC822)")
                return folder, email.message_from_bytes(msg[0][1]), num
        time.sleep(10)
    return None, None, None


def ids_now(m) -> dict:
    out = {}
    for folder in ("INBOX", "[Gmail]/Spam"):
        m.select(f'"{folder}"')
        typ, data = m.search(None, '(SUBJECT "subscribed: surprising finds")')
        out[folder] = set((data[0] or b"").split())
    return out


def check_message(msg, c: httpx.Client, base: str) -> list[str]:
    """Problems in the received welcome: the one-click unsubscribe header, and every furp.org link must load."""
    import email.policy
    bad = []
    lu = msg.get("List-Unsubscribe", "")
    if "get-ideas/unsubscribe?t=" not in lu or "One-Click" not in msg.get("List-Unsubscribe-Post", ""):
        bad.append("List-Unsubscribe headers missing")
    body = ""
    for part in msg.walk():
        if part.get_content_type() == "text/plain":
            body = part.get_payload(decode=True).decode("utf-8", "replace")
    # mailto: and share-intent links carry furp.org URLs URL-encoded inside them; they are not pages to load
    page_body = re.sub(r"(mailto:|https://www\.linkedin\.com/sharing|https://twitter\.com/intent)\S*", " ", body)
    links = sorted({l.rstrip(".,)|") for l in re.findall(r"https://furp\.org[^\s<>\"]*", page_body)})
    for l in links:
        try:
            r = c.get(l)
            if r.status_code >= 400:
                bad.append(f"link {r.status_code}: {l[:80]}")
        except Exception as e:  # noqa: BLE001
            bad.append(f"link {type(e).__name__}: {l[:80]}")
    from urllib.parse import unquote
    # the share line (app/reporters.py share_text, owner 2026-11-28): "People are interested. Share FURP: LinkedIn ... | X ... | Email ..."
    for need in ("People are interested. Share FURP:", "LinkedIn https://www.linkedin.com/sharing", "X https://twitter.com/intent", "Email mailto:"):
        if need not in body:
            bad.append(f"missing text: {need}")
    if "utm_medium=share" not in unquote(body):
        bad.append("share links carry no utm_medium=share")
    if not links:
        bad.append("no furp.org links in the email")
    return bad


# The front page has no signup box (the owner removed it on 2026-12-15 and 2026-12-17: do not add it back), so the e2e uses the signup page instead.
PAGES = [("front page", "/"), ("signup page", "/get-ideas"), ("org", "/org/530196605"), ("results", "/search?q=red+cross+disaster")]
PM = "https://api.postmarkapp.com"


def form_fields(html: str) -> dict:
    m = re.search(r'<form[^>]*data-signup.*?</form>', html, re.S)
    f = m.group(0) if m else ""
    out = {}
    for name in ("src", "t"):
        v = re.search(rf'name="{name}"\s+value="([^"]*)"', f)
        out[name] = v.group(1) if v else ""
    return out


def check_page(c: httpx.Client, imap, base: str, label: str, path: str, address: str, hdr: dict) -> list[str]:
    """One signup from one page. Returns the problems found; an empty list means every step passed."""
    from app import db, reporters, turnstile
    page = c.get(base + path)
    f = form_fields(page.text)
    if not f["t"] or not f["src"]:
        return [f"no signup form on {path} (HTTP {page.status_code})"]
    before = ids_now(imap) if imap else {}
    time.sleep(4)                                     # a person takes longer than the form's 3 second bot check
    t0 = time.time()
    r = c.post(base + "/get-ideas", data={"email": address, "src": f["src"], "t": f["t"], "website": ""},
               headers={"X-FURP-Signup": "1", "X-FURP-E2E": turnstile.e2e_key()})
    if r.status_code != 200 or not r.json().get("ok"):
        return [f"signup answered {r.status_code} {r.text[:80]}"]
    reporters.mark_test(address)                      # a test signup is never reported (owner, 2026-12-18)
    with db.conn() as conn:
        row = conn.execute("SELECT id, status, token FROM idea_subscribers WHERE email = %s", (address,)).fetchone()
    if not row or row["status"] != "active":
        return [f"not active after signup ({row['status'] if row else 'no row'})"]
    problems = []
    delivered = None
    for _ in range(24):                               # up to about 4 minutes
        time.sleep(10)
        with db.conn() as conn:
            welcomed = conn.execute("SELECT 1 FROM idea_email_events WHERE subscriber_id = %s AND kind = 'welcome_sent' "
                                    "AND ts > to_timestamp(%s)", (row["id"], t0 - 5)).fetchone()
        if not welcomed:
            continue
        m = httpx.get(PM + "/messages/outbound", headers=hdr, timeout=30,
                      params={"count": 1, "offset": 0, "recipient": address, "tag": "welcome"}).json().get("Messages", [])
        if m:
            det = httpx.get(f"{PM}/messages/outbound/{m[0]['MessageID']}/details", headers=hdr, timeout=30).json()
            types = [e["Type"] for e in det.get("MessageEvents", [])]
            if "Delivered" in types:
                delivered = True
                break
            if "Bounced" in types:
                delivered = False
                break
    if delivered is not True:
        problems.append("welcome email " + ("bounced" if delivered is False else "not delivered within 4 minutes"))
    elif imap:
        folder, msg, num = find_welcome(imap, before)
        if folder is None:
            problems.append("welcome delivered (Postmark) but not found in the test inbox or spam within 200 seconds")
        elif folder != "INBOX":
            problems.append("welcome landed in SPAM")
        else:
            problems += check_message(msg, c, base)[:4]
        if folder is not None:                         # keep the test inbox small
            imap.select(f'"{folder}"')
            imap.store(num, "+FLAGS", "\\Deleted")
            imap.expunge()
    u = c.post(f"{base}/get-ideas/unsubscribe?t={row['token']}", content="List-Unsubscribe=One-Click",
               headers={"content-type": "application/x-www-form-urlencoded"})
    with db.conn() as conn:
        st = conn.execute("SELECT status FROM idea_subscribers WHERE email = %s", (address,)).fetchone()["status"]
    if u.status_code != 200 or st != "unsubscribed":
        problems.append(f"one-click unsubscribe failed (HTTP {u.status_code}, status {st})")
    return problems


def run(address: str, base: str, status=print) -> tuple[bool, str]:
    """One result for the night: one line per page, "ok" only when every step on that page passed."""
    from app import db
    db.pool.open(wait=True)
    token = os.environ.get("POSTMARK_SERVER_TOKEN", "")
    hdr = {"X-Postmark-Server-Token": token, "Accept": "application/json"}
    notes, ok = [], True
    imap = None
    try:
        imap = _imap()
    except Exception as e:  # noqa: BLE001 - a login failure is itself a failed test
        notes.append(f"test inbox login failed: {type(e).__name__}: {str(e)[:80]}")
        ok = False
    if imap is None and ok:
        notes.append("no test inbox configured (FURP_TEST_EMAIL / FURP_TEST_APP_PASSWORD): delivery to a real inbox was NOT checked")
        ok = False
    ua = {"User-Agent": "furp.org signup e2e (owner test)"}
    with httpx.Client(timeout=30, headers=ua, follow_redirects=True) as c:
        for label, path in PAGES:
            try:
                problems = check_page(c, imap, base, label, path, address, hdr)
            except Exception as e:  # noqa: BLE001
                problems = [f"{type(e).__name__}: {str(e)[:120]}"]
            finally:                                      # the address is unsubscribed and deleted again after every page, pass or fail
                try:
                    from app import reporters
                    reporters.mark_test(address)
                    reporters.delete_test_subscribers([address])
                except Exception as e:  # noqa: BLE001
                    notes.append(f"cleanup of {address} failed: {type(e).__name__}")
            if problems:
                ok = False
                notes.append(f"{label}: FAILED: " + "; ".join(problems))
            else:
                notes.append(f"{label}: ok (active, welcome delivered to the inbox, every link loads, unsubscribed)")
    detail = "; ".join(notes)
    with db.conn() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS signup_e2e (at timestamptz NOT NULL DEFAULT now(), ok boolean NOT NULL, detail text)")
        conn.execute("INSERT INTO signup_e2e (ok, detail) VALUES (%s, %s)", (ok, detail[:900]))
    status(("PASS " if ok else "FAIL ") + detail)
    return ok, detail


def main() -> int:
    import fcntl
    ap = argparse.ArgumentParser()
    ap.add_argument("--address", default=os.environ.get("E2E_ADDRESS") or os.environ.get("FURP_TEST_EMAIL"))
    ap.add_argument("--base", default=os.environ.get("SITE_URL", "https://furp.org"))
    a = ap.parse_args()
    if not a.address:
        print("FAIL FURP_TEST_EMAIL is not set: the test cannot read a real inbox")
        return 1
    lock = open(os.path.expanduser("~/.signup_e2e.lock"), "w")        # two runs at once share one address and undo each other
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("another signup e2e run is in progress; this one did not run (no result recorded)")
        return 0
    ok, _ = run(a.address, a.base.rstrip("/"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
