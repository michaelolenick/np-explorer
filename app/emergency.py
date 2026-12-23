"""An emergency goes to the owner by short text, at once (owner, 2026-12-23: "not in the middle of a giant email").
One text per problem (key) every `hours`. Never raises: a failed text must not break the check that found the problem."""
from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path

from app import sms

log = logging.getLogger("np.sms")
STATE = Path.home() / "furp-config" / "emergency.json"


def text(key: str, message: str, hours: float = 6) -> bool:
    if "PYTEST_CURRENT_TEST" in os.environ:
        return False
    try:
        sent = json.loads(STATE.read_text()) if STATE.exists() else {}
        if time.time() - sent.get(key, 0) < hours * 3600:
            return False
        if not sms.owner(("FURP: " + " ".join(message.split()))[:300]):
            return False
        sent[key] = time.time()
        STATE.parent.mkdir(exist_ok=True)
        STATE.write_text(json.dumps(sent))
        return True
    except Exception:  # noqa: BLE001
        log.exception("emergency text failed")
        return False
