"""The front page as a pre-rendered snapshot (owner, 2026-12-17: "make the furp.org front page load very fast for everyone").

A normal hit on "/" (no query string, no session cookie) is answered from a file, with no database query and no template render:
- nginx (deploy/nginx/furp.org, `location = /`) serves snapshots/home.html (and the pre-gzipped home.html.gz) straight from disk;
- the app (app/main.py home(), for a request that reaches it, for example on port 8000 or when nginx falls back) serves the same file
  from memory. With no snapshot the old per-request render runs, so nothing breaks if the file is missing.
Anything personal stays out of the file: it is rendered as an anonymous visitor (no cookies, no query), and a visitor carrying a session
cookie, a ?seen= / ?more= link or any other query string is sent to the app and gets the live page (login state, their own list).

Rebuilds happen in a separate process, never in a visitor's request:
    python -m app.homesnap tick             cron, every minute (deploy/cron/np-homesnap): rebuilds when the snapshot is 5 minutes old, when
                                            something marked it dirty (mark_dirty(), called after the record count, the things-to-try
                                            list or the daily ideas change), or when the template, its partials, the CSS/JS or the
                                            day (Eastern) changed.  Quiet when nothing is due.
    python -m app.homesnap rebuild [--force]  now (deploy.sh, nightly.sh).
    python -m app.homesnap status
A rebuild renders in memory, checks the page is whole, writes a temp file and renames it over the old one (atomic: a reader sees the
old page or the new page, never half of one). A failed rebuild keeps the last good snapshot and logs the error (log and home.json).
When the new page differs, the Cloudflare cache for "/" is purged (CLOUDFLARE_API_TOKEN with Zone.Cache Purge, and CLOUDFLARE_ZONE_ID,
in .env; without them the 5-minute edge TTL does the job and one line says so in the log).
The record count is whatever record_count.total() had at build time (baked in, not real time).
"""

from __future__ import annotations

import fcntl
import gzip
import hashlib
import json
import logging
import os
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from starlette.responses import HTMLResponse

log = logging.getLogger("np.homesnap")

ROOT = Path(__file__).resolve().parent.parent
DIR = Path(os.environ.get("HOME_SNAP_DIR") or ROOT / "snapshots")
INTERVAL = 300                       # seconds: a snapshot older than this is rebuilt by the next tick
SESSION_COOKIES = ("furp_session", "furp_admin", "furp_oauth_state")     # same list as nginx's $np_nocache and app/edgecache.py
HEADER = "x-np-home-snapshot"        # marks the response for app/edgecache.py, which swaps it for CACHE_CONTROL
CACHE_CONTROL = "public, max-age=60, s-maxage=300, stale-while-revalidate=600, stale-if-error=86400"   # keep in step with deploy/nginx/furp.org
MUST_HAVE = ('class="cl-grid"', 'name="q"', 'href="/about"', "</html>")   # a page without these is not published
INPUT_GLOBS = ("templates/index.html", "templates/base.html", "templates/_*.html", "templates/data.html", "static/style.css", "static/site.js", "static/m.js")


def _p(name: str) -> Path:
    return DIR / name


# --- serving --------------------------------------------------------------------------------------------------------------------------

_mem: dict = {"key": None, "body": None}


def _read() -> bytes | None:
    """The snapshot, cached in memory until the file changes (one stat per request)."""
    try:
        st = _p("home.html").stat()
    except OSError:
        return None
    key = (st.st_mtime_ns, st.st_size)
    if _mem["key"] != key:
        try:
            _mem.update(body=_p("home.html").read_bytes(), key=key)
        except OSError:
            return None
    return _mem["body"]


def response(request) -> HTMLResponse | None:
    """The snapshot for a plain anonymous visit to "/", else None (the caller renders the live page)."""
    if request.scope.get("query_string") or any(c in request.cookies for c in SESSION_COOKIES):
        return None
    body = _read()
    if not body:
        return None
    return HTMLResponse(body, headers={HEADER: "1"})


# --- change detection ---------------------------------------------------------------------------------------------------------------------

def mark_dirty() -> None:
    """Something on the front page changed (record count, things to try, daily ideas): the next tick rebuilds. Never raises."""
    try:
        DIR.mkdir(parents=True, exist_ok=True)
        _p("home.dirty").touch()
    except Exception:  # noqa: BLE001
        log.exception("homesnap: could not mark dirty")


def inputs_key() -> str:
    """Hash of what the page is made from outside the database: the front page template, base template and partials, the CSS/JS (their
    hash is the asset version in every page), and today's date in US Eastern (the daily things to try change at midnight there)."""
    h = hashlib.sha1()
    for pat in INPUT_GLOBS:
        for f in sorted(ROOT.glob(pat)):
            st = f.stat()
            h.update(f"{f.name}:{st.st_mtime_ns}:{st.st_size};".encode())
    h.update(datetime.now(ZoneInfo("America/New_York")).date().isoformat().encode())
    return h.hexdigest()


def _meta() -> dict:
    try:
        return json.loads(_p("home.json").read_text())
    except (OSError, ValueError):
        return {}


def _save_meta(**kw) -> None:
    m = _meta()
    m.update(kw)
    tmp = _p("home.json.tmp")
    tmp.write_text(json.dumps(m, indent=1))
    os.replace(tmp, _p("home.json"))


def is_due() -> str | None:
    """Why a rebuild is due, or None."""
    m = _meta()
    if not _p("home.html").exists() or not m.get("built_at"):
        return "no snapshot"
    if time.time() - m["built_at"] >= INTERVAL:
        return "5 minutes old"
    if _p("home.dirty").exists():
        return "marked dirty"
    if m.get("inputs") != inputs_key():
        return "template, assets or day changed"
    return None


# --- building -----------------------------------------------------------------------------------------------------------------------------

def render_html() -> str:
    """The page exactly as an anonymous visitor's live request renders it (the same home() route, a request with no cookies or query)."""
    from starlette.requests import Request

    from app import db, main
    from app.config import SITE_URL
    try:
        db.pool.open()
    except Exception:  # noqa: BLE001 - already open, or no DB (the checks below refuse a page without its content)
        pass
    host = SITE_URL.split("://", 1)[-1].rstrip("/")
    scope = {"type": "http", "method": "GET", "path": "/", "raw_path": b"/", "query_string": b"", "root_path": "",
             "scheme": "https", "server": (host, 443), "client": ("127.0.0.1", 0), "http_version": "1.1",
             "headers": [(b"host", host.encode()), (b"user-agent", b"furp-home-snapshot")],
             "app": main.app, "router": main.app.router, "state": {}, "homesnap_build": True}
    resp = main.home(Request(scope))
    if resp.status_code != 200:
        raise RuntimeError(f"home() returned HTTP {resp.status_code}")
    if resp.headers.get("set-cookie"):
        raise RuntimeError("the front page set a cookie: not a shareable page")
    return resp.body.decode("utf-8")


def validate(html: str, previous: bytes | None) -> None:
    for m in MUST_HAVE:
        if m not in html:
            raise RuntimeError(f"rendered page lacks {m}")
    if previous and len(html) < len(previous) * 0.6:
        raise RuntimeError(f"rendered page is {len(html)} bytes, the last good one {len(previous)}: refusing a page that shrank by 40%")
    for bad in ("Logged in as", 'name="csrf"'):
        if bad in html:
            raise RuntimeError(f"rendered page contains visitor-specific text: {bad}")


def _atomic(name: str, data: bytes) -> None:
    tmp = _p(name + ".tmp")
    tmp.write_bytes(data)
    tmp.chmod(0o644)
    os.replace(tmp, _p(name))


def rebuild(force: bool = False, reason: str = "forced") -> str:
    """Build and publish. Returns "built", "unchanged", "busy" or "failed". Never leaves a half-written or empty snapshot."""
    DIR.mkdir(parents=True, exist_ok=True)
    DIR.chmod(0o755)
    lock = open(_p("home.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return "busy"
    try:
        dirty_at = _p("home.dirty").stat().st_mtime_ns if _p("home.dirty").exists() else None
        inputs = inputs_key()
        started = time.time()
        try:
            previous = _p("home.html").read_bytes() if _p("home.html").exists() else None
            html = render_html()
            validate(html, previous)
            data = html.encode("utf-8")
            changed = data != previous
            if changed:
                _atomic("home.html.gz", gzip.compress(data, 9, mtime=0))     # first: nginx (gzip_static) never sees a newer page behind an older .gz
                _atomic("home.html", data)
            _save_meta(built_at=time.time(), inputs=inputs, bytes=len(data), changed_at=time.time() if changed else _meta().get("changed_at"),
                       sha1=hashlib.sha1(data).hexdigest(), reason=reason, build_seconds=round(time.time() - started, 2),
                       last_error=None, last_error_at=None)
        except Exception as e:  # noqa: BLE001 - keep the last good snapshot; say so
            log.exception("homesnap: rebuild failed, keeping the last good snapshot")
            try:
                _save_meta(last_error=f"{type(e).__name__}: {e}"[:500], last_error_at=time.time())
            except Exception:  # noqa: BLE001
                pass
            return "failed"
        if dirty_at is not None:
            try:
                if _p("home.dirty").stat().st_mtime_ns == dirty_at:      # marked again while rendering: leave it for the next tick
                    _p("home.dirty").unlink()
            except OSError:
                pass
        log.info("homesnap: %s (%s), %d bytes in %.1fs", "published" if changed else "unchanged", reason, len(data), time.time() - started)
        if changed:
            purge_cloudflare()
        return "built" if changed else "unchanged"
    finally:
        lock.close()


# --- Cloudflare -------------------------------------------------------------------------------------------------------------------------

def _cf(method: str, path: str, headers: dict, body: dict | None = None) -> dict:
    req = urllib.request.Request("https://api.cloudflare.com/client/v4" + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={**headers, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.load(r)


def _cf_auth() -> tuple[dict, str | None]:
    """Credentials from the environment (never logged): a scoped CLOUDFLARE_API_TOKEN (+ CLOUDFLARE_ZONE_ID), else the owner's
    CLOUDFLARE_GLOBAL_API_KEY with X-Auth-Email (CLOUDFLARE_EMAIL, else REPORT_TO). ({}, None) when neither is set."""
    import app.config  # noqa: F401 - loads .env
    token = os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()
    if token:
        return {"Authorization": f"Bearer {token}"}, os.environ.get("CLOUDFLARE_ZONE_ID", "").strip() or None
    key = os.environ.get("CLOUDFLARE_GLOBAL_API_KEY", "").strip()
    if key:
        from app.config import REPORT_TO
        return {"X-Auth-Key": key, "X-Auth-Email": os.environ.get("CLOUDFLARE_EMAIL", "").strip() or REPORT_TO}, os.environ.get("CLOUDFLARE_ZONE_ID", "").strip() or None
    return {}, None


def purge_cloudflare() -> str:
    """Purge the edge copy of "/" (only that URL, never everything) after a rebuild with new content. The zone id for furp.org is looked
    up through the API (GET /zones?name=furp.org) and remembered in home.json. Only the production host is purged. Without credentials
    or when the API refuses them: one log line and nothing else (the 5-minute edge TTL covers it). Never raises, never logs a secret."""
    from urllib.parse import urlsplit

    from app.config import SITE_URL
    host = urlsplit(SITE_URL).netloc
    if host not in ("furp.org", "www.furp.org"):
        return "not production"
    headers, zone = _cf_auth()
    if not headers:
        log.warning("homesnap: no Cloudflare credentials in the environment: not purging; the edge copy expires within 5 minutes")
        _save_meta(purge="no credentials", purge_at=time.time())
        return "no credentials"
    files = ["https://furp.org/", "https://www.furp.org/"]
    try:
        zone = zone or _meta().get("cf_zone")
        if not zone:
            found = _cf("GET", "/zones?name=furp.org", headers).get("result") or []
            if not found:
                raise RuntimeError("zone furp.org not found for these credentials")
            zone = found[0]["id"]
            _save_meta(cf_zone=zone)
        ok = _cf("POST", f"/zones/{zone}/purge_cache", headers, {"files": files}).get("success") is True
        out = "purged" if ok else "refused"
    except Exception as e:  # noqa: BLE001 - the message of an HTTPError has no secret; the headers are never in it
        out = f"failed ({type(e).__name__}: {str(e)[:120]})"
    log.info("homesnap: Cloudflare purge of %s: %s", " and ".join(files), out)
    _save_meta(purge=out, purge_at=time.time())
    return out


# --- command line ----------------------------------------------------------------------------------------------------------------------------

def status() -> dict:
    m = _meta()
    age = time.time() - m["built_at"] if m.get("built_at") else None
    return {"exists": _p("home.html").exists(), "age_seconds": round(age) if age is not None else None, "bytes": m.get("bytes"),
            "last_error": m.get("last_error"), "purge": m.get("purge"), "reason": m.get("reason")}


def main_cli(argv: list[str]) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", stream=sys.stdout)
    cmd = argv[0] if argv else "tick"
    if cmd == "status":
        print(json.dumps(status()))
        return 0
    if cmd == "tick":
        from app import thewire
        if thewire.refresh() == "changed":      # The Wire's stories on the front page, read every 15 minutes
            mark_dirty()
        why = is_due()
        if not why:
            return 0
    elif cmd == "rebuild":
        why = "rebuild --force" if "--force" in argv else "rebuild"
    else:
        print(__doc__)
        return 2
    return 0 if rebuild(reason=why) in ("built", "unchanged", "busy") else 1


if __name__ == "__main__":
    sys.exit(main_cli(sys.argv[1:]))
