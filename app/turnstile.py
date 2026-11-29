"""Cloudflare Turnstile (invisible) for the signup forms (owner, 2026-11-29: bots flooded /get-ideas).

The widget is rendered by Cloudflare's script into every signup form and puts a one-time token in the form field
`cf-turnstile-response`; the server checks it with Cloudflare before the address is stored. Keys: TURNSTILE_SITE_KEY
(public, in the page) and TURNSTILE_SECRET (server only), both in .env. Until both are set the widget is not drawn and
nothing is checked, so the honeypot, the speed check and the per-IP limit are the only guards.

If Cloudflare itself cannot be reached the signup is allowed (those other guards still apply): a real reader is not
turned away because of someone else's outage. A token Cloudflare answers "no" to is always refused.

The nightly end-to-end signup test (scripts/signup_e2e.py) proves who it is with e2e_key(), an HMAC of the Postmark
token that only our own servers can compute, and skips both Turnstile and the IP limit.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os

import httpx

log = logging.getLogger("furp.turnstile")
VERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"


def site_key() -> str:
    return os.environ.get("TURNSTILE_SITE_KEY", "").strip()


def enabled() -> bool:
    return bool(site_key() and os.environ.get("TURNSTILE_SECRET", "").strip())


def e2e_key() -> str:
    seed = os.environ.get("POSTMARK_SERVER_TOKEN", "")
    return hmac.new(seed.encode(), b"furp-signup-e2e", hashlib.sha256).hexdigest() if seed else ""


def is_e2e(header: str) -> bool:
    k = e2e_key()
    return bool(k) and hmac.compare_digest(k, header or "")


def verify(token: str, ip: str = "") -> bool:
    """True when Cloudflare says the token is good, or when Cloudflare cannot be asked. Never raises."""
    if not enabled():
        return True
    if not token:
        return False
    try:
        r = httpx.post(VERIFY_URL, data={"secret": os.environ["TURNSTILE_SECRET"].strip(), "response": token[:2048],
                                         "remoteip": ip}, timeout=5)
        return bool(r.json().get("success"))
    except Exception as e:  # noqa: BLE001 - outage on their side: let the other guards decide
        log.warning("turnstile siteverify unreachable: %s", e)
        return True
