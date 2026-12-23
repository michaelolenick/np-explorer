"""Open Data Alliance applications (/join, owner 2026-12-22): stored, then emailed to the owner with the applicant as
reply-to. No auto-approval. Spam: the contact form's honeypot and timing check (app/contact.py), no CAPTCHA."""
from __future__ import annotations

import logging

from app import contact, db, emailcheck, mailer
from app.config import REPORT_TO

log = logging.getLogger("np-explorer.alliance")

FIELDS = (("name", 200), ("email", 254), ("location", 200), ("organization", 200), ("how", 5000), ("why", 5000))
REQUIRED = {"name": "Your name", "email": "Your email", "location": "Your location", "how": "How you'd like to help",
            "why": "Why public records matter to you"}
TABLE = """CREATE TABLE IF NOT EXISTS alliance_applications (
    id bigserial PRIMARY KEY, created timestamptz NOT NULL DEFAULT now(), name text NOT NULL, email text NOT NULL,
    location text NOT NULL, organization text, how text NOT NULL, why text NOT NULL, emailed boolean NOT NULL DEFAULT false)"""


def validate(raw: dict) -> tuple[dict, list[str]]:
    form = {f: contact._clean(raw.get(f, ""), n) for f, n in FIELDS}
    for f in ("name", "location", "organization"):
        form[f] = " ".join(form[f].split())
    errors = [f"{label} is missing." for f, label in REQUIRED.items() if not form[f]]
    if form["email"] and emailcheck.check(form["email"])[1]:
        errors.append("Please check your email address.")
    errors += [f"Keep \"{REQUIRED.get(f, f)}\" under {n:,} characters." for f, n in FIELDS if len(form[f]) > n]
    return form, errors


def message(form: dict) -> dict:
    body = (f"Name: {form['name']}\nEmail: {form['email']}\nLocation: {form['location']}\n"
            f"Organization: {form['organization'] or '(not given)'}\n\nHow I'd like to help:\n{form['how']}\n\n"
            f"Why public records matter to me:\n{form['why']}\n")
    return {"From": mailer.address("reports"), "To": REPORT_TO, "ReplyTo": form["email"], "TextBody": body,
            "Subject": f"FURP Open Data Alliance application: {form['name'][:80]}", "MessageStream": "outbound"}


def submit(form: dict) -> bool:
    """Store, then email. True when the application is safe in either place."""
    row = None
    try:
        with db.conn() as conn:
            conn.execute(TABLE)
            row = conn.execute("""INSERT INTO alliance_applications (name, email, location, organization, how, why)
                                  VALUES (%s, %s, %s, %s, %s, %s) RETURNING id""",
                               tuple(form[f] or None if f == "organization" else form[f] for f, _ in FIELDS)).fetchone()["id"]
    except Exception as e:  # noqa: BLE001 - the email still goes out
        log.error("alliance application not stored: %s", type(e).__name__)
    sent = mailer.send(message(form))
    if sent and row:
        with db.conn() as conn:
            conn.execute("UPDATE alliance_applications SET emailed = true WHERE id = %s", (row,))
    elif not sent:
        log.error("alliance application %s not emailed", row)
    return sent or row is not None
