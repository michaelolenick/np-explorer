"""Email addresses: one validator for every box that takes one (owner/Sentry 2026-12-03: Postmark rejected
'hi...liz.zi.e.da.r.de.n' because a loose regex let consecutive dots through).

  check(raw)      -> (clean address as entered, trimmed | None, problem | None)
  canonical(addr) -> the inbox key for duplicate checks (Gmail: lowercase, no dots, nothing after "+"); never stored
  bot_like(addr)  -> Gmail local parts salted with single-letter dot segments
"""
from __future__ import annotations

import re

from email_validator import EmailNotValidError, validate_email

PROBLEM = "Please check your email address."
GMAIL = {"gmail.com", "googlemail.com"}
_ASCII_LOCAL = re.compile(r"^[A-Za-z0-9!#$%&'*+/=?^_`{|}~.-]+$")   # what Postmark accepts; no quotes, no unicode


def check(raw: str | None) -> tuple[str | None, str | None]:
    """(address, None) when sendable, else (None, message to show)."""
    e = (raw or "").strip()
    if not e or len(e) > 254 or any(c.isspace() or c in '<>",;()[]\\' for c in e):
        return None, PROBLEM
    try:
        v = validate_email(e, check_deliverability=False, allow_smtputf8=False, allow_quoted_local=False,
                           allow_domain_literal=False, allow_empty_local=False, globally_deliverable=False, test_environment=True)
    except EmailNotValidError:
        return None, PROBLEM
    if "." not in v.domain:
        return None, PROBLEM
    local = e.rsplit("@", 1)[0]
    if not _ASCII_LOCAL.match(local) or ".." in local or local.startswith(".") or local.endswith("."):
        return None, PROBLEM
    return f"{local}@{v.domain}", None


def canonical(addr: str) -> str:
    local, _, domain = (addr or "").strip().lower().rpartition("@")
    if domain in GMAIL:
        return local.split("+", 1)[0].replace(".", "") + "@gmail.com"
    return f"{local}@{domain}"


def bot_like(addr: str) -> bool:
    """Gmail only: 4+ one-letter dot segments, or dots making up over a third of a 10+ character local part."""
    local, _, domain = (addr or "").strip().lower().rpartition("@")
    if domain not in GMAIL:
        return False
    local = local.split("+", 1)[0]
    segs = local.split(".")
    return sum(len(s) == 1 for s in segs) >= 4 or (len(local) >= 10 and local.count(".") / len(local) > 0.3)
