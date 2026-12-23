"""Texts to the owner (2026-12-23), from VSTRAT's verified Twilio toll-free number. Settings are in .env."""
from __future__ import annotations

import logging
import os

import httpx

from app import config  # noqa: F401 - loads .env

log = logging.getLogger("np.sms")


def send(text: str) -> bool:
    env = [os.environ.get(k) for k in ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_PHONE_NUMBER", "OWNER_PHONE")]
    if not all(env):
        log.warning("sms: not configured")
        return False
    sid, token, sender, to = env
    try:
        r = httpx.post(f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json", auth=(sid, token), timeout=30,
                       data={"From": sender, "To": to, "Body": text[:600]})
    except httpx.HTTPError as ex:
        log.error("sms: %s", type(ex).__name__)
        return False
    if r.status_code >= 300:
        log.error("sms: HTTP %s", r.status_code)
    return r.status_code < 300
