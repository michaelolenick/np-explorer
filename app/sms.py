"""Text messages through Twilio, from the verified toll-free number (owner, 2026-12-23). Settings are in .env."""
from __future__ import annotations

import logging
import os
import re

import httpx

from app import config  # noqa: F401 - loads .env

log = logging.getLogger("np.sms")


def normalize(number: str) -> str | None:
    """A number as +15552345678, or None when it isn't one. Ten digits are read as a US number."""
    s = (number or "").strip()
    digits = re.sub(r"\D", "", s)
    if s.startswith("+") and not s.startswith("+1"):
        return "+" + digits if 8 <= len(digits) <= 15 else None
    if len(digits) == 11 and digits[0] == "1":
        digits = digits[1:]
    return "+1" + digits if re.fullmatch(r"[2-9]\d{2}[2-9]\d{6}", digits) else None


def send(to: str, body: str) -> str | None:
    """Send one text. Returns Twilio's message id, or None (logged) when it did not go."""
    sid, token, sender = (os.environ.get(k) for k in ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_PHONE_NUMBER"))
    number = normalize(to)
    if not (sid and token and sender and number):
        log.warning("sms: not sent: %s", "bad number" if sid and token and sender else "not configured")
        return None
    try:
        r = httpx.post(f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json", auth=(sid, token), timeout=30,
                       data={"To": number, "From": sender, "Body": body})
        if r.status_code >= 300:
            log.error("sms: HTTP %s", r.status_code)
            return None
        return r.json().get("sid")
    except (httpx.HTTPError, ValueError) as ex:
        log.error("sms: %s", type(ex).__name__)
        return None


def owner(body: str) -> bool:
    """A text to the owner's phone (OWNER_PHONE)."""
    return bool(send(os.environ.get("OWNER_PHONE", ""), body[:640]))
