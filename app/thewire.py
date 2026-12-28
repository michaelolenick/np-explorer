"""The Wire's stories from FURP records: the newest five on the front page, all of them on /the-wire (owner, 2026-12-28).

The front page job (app/homesnap.py tick, every minute) reads newsX's feed every 15 minutes into snapshots/wire.json; no visitor's request
ever waits for newsX. Each good read replaces the whole list, an empty one included (the block then disappears). A read that fails (an
error, not JSON, no "items") keeps the last list and is tried again in 5 minutes. Titles are plain text: the templates escape them.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import time
import urllib.request
from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

log = logging.getLogger("np.thewire")
router = APIRouter()
FEED = "https://thewire.newsx.agency/api/public/furp-stories"
EVERY, RETRY = 15 * 60, 5 * 60
ON_HOME = 5
MAX_BYTES = 5_000_000
_mem: dict = {"key": None, "stories": []}


def _file():
    from app import homesnap
    return homesnap.DIR / "wire.json"


def parse(body: bytes) -> list[dict]:
    """The feed's stories, newest first. Raises ValueError when it is not a story feed; a story with no title or web address is left out."""
    j = json.loads(body)
    if not isinstance(j, dict) or not isinstance(j.get("items"), list):
        raise ValueError("no items list in the feed")
    out = []
    for i in j["items"]:
        if not isinstance(i, dict):
            continue
        title, url = " ".join(str(i.get("title") or "").split()), str(i.get("url") or "").strip()
        try:
            ok = urlsplit(url).scheme in ("http", "https") and bool(urlsplit(url).netloc)
        except ValueError:
            ok = False
        if not title or not ok:
            continue
        try:
            when = dt.datetime.fromisoformat(str(i.get("date_published")).replace("Z", "+00:00"))
            when = (when if when.tzinfo else when.replace(tzinfo=dt.timezone.utc)).astimezone(dt.timezone.utc).isoformat()
        except ValueError:
            when = ""
        extra = i.get("_wire") if isinstance(i.get("_wire"), dict) else {}
        out.append({"title": title, "url": url, "at": when, "publication": str(extra.get("publication") or "")})
    return sorted(out, key=lambda s: s["at"], reverse=True)


def _get() -> bytes:
    req = urllib.request.Request(FEED, headers={"User-Agent": "FURP (furp.org)", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        body = r.read(MAX_BYTES + 1)
    if len(body) > MAX_BYTES:
        raise ValueError("feed too large")
    return body


def _load() -> dict:
    try:
        return json.loads(_file().read_text())
    except (OSError, ValueError):
        return {}


def refresh(force: bool = False) -> str:
    """Read the feed if it is due. Returns "not due", "changed", "unchanged" or "failed"; never raises."""
    try:
        old = _load()
        if not force and time.time() < old.get("next", 0):
            return "not due"
        try:
            stories = parse(_get())
            new = {"stories": stories, "read_at": time.time(), "next": time.time() + EVERY - 30, "error": None}
            result = "changed" if stories != old.get("stories", []) else "unchanged"
        except Exception as e:  # noqa: BLE001 - newsX is down or sent something else: keep the last list
            log.warning("thewire: feed not read, keeping the last list: %s: %s", type(e).__name__, str(e)[:200])
            new = {**old, "next": time.time() + RETRY - 30, "error": f"{type(e).__name__}: {e}"[:300]}
            result = "failed"
        f = _file()
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(new))
        os.replace(tmp, f)
        return result
    except Exception:  # noqa: BLE001 - the front page job goes on without it
        log.exception("thewire")
        return "failed"


def stories(limit: int | None = None) -> list[dict]:
    """The stored list (read again only when the file changes)."""
    try:
        st = _file().stat()
        key = (str(_file()), st.st_mtime_ns, st.st_size)
    except OSError:
        return []
    if _mem["key"] != key:
        rows = [{**s, "day": dt.datetime.fromisoformat(s["at"]) if s["at"] else None} for s in _load().get("stories", [])]
        _mem.update(key=key, stories=rows)
    return _mem["stories"][:limit]


@router.get("/the-wire", response_class=HTMLResponse)
def page(request: Request):
    from app.main import render
    return render(request, "thewire.html", stories=stories())
