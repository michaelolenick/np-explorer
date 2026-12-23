#!/usr/bin/env python3
"""Cron every 5 minutes on the DEV server, so it still works when production is down: text the owner when furp.org or
the MCP server fails twice running."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import emergency  # noqa: E402

URLS = {"furp.org": "https://furp.org/", "mcp.furp.org": "https://mcp.furp.org/.well-known/oauth-protected-resource"}
STATE = Path.home() / "furp-config" / "site_watch.json"


def status(url: str) -> int:
    try:
        return httpx.get(url, timeout=25, headers={"User-Agent": "FURP health check (+https://furp.org)"}).status_code
    except httpx.HTTPError:
        return 0


def main() -> None:
    fails = json.loads(STATE.read_text()) if STATE.exists() else {}
    for name, url in URLS.items():
        code = status(url)
        fails[name] = 0 if code == 200 else fails.get(name, 0) + 1
        if fails[name] >= 2:
            emergency.text(f"down-{name}", f"{name} is DOWN ({'no answer' if not code else f'HTTP {code}'}). Nothing restarts the server by itself: tell Claude now.", hours=1)
    STATE.parent.mkdir(exist_ok=True)
    STATE.write_text(json.dumps(fails))


if __name__ == "__main__":
    main()
