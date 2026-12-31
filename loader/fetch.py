"""Polite fetching for every loader that downloads (owner, 2026-12-18): a good neighbor to the government sites we pull from.
Every source is downloaded once and kept in the raw archive (loader/rawarchive.py); after that it is rebuilt from the archive.

Use:
    from loader import fetch
    r = fetch.download(URL, RAW / "file.zip", source="orangebook")     # bulk file: conditional, archived, off-peak, throttled
    if r.changed: ...parse r.path...                                   # r.status: downloaded | unchanged | restored | deferred
    resp = fetch.get(url, params=..., source="ferc")                   # one API/page request (a requests.Response), polite, robots-checked
    resp = fetch.post(url, json=...)                                   # same, POST
    h = fetch.head(url)                                                # headers only (Last-Modified, ETag, Content-Length)
    fetch.archive_dir("clinicaltrials", RAW / "pages")                 # bundle a crawled folder of pages into the archive once

Rules (all in one place):
  * User-Agent "FURP.org public-records research (contact: <REPORT_TO>)", built at runtime from app.config.REPORT_TO.
  * One request at a time per host across processes (flock on a per-host file), pause between requests (HOSTS[host]["interval"],
    default 2 s), 429/503 honour Retry-After then back off exponentially, then give up (FetchError); a host that said "slow down"
    is left alone by every process until its Retry-After passes.
  * Conditional GET (If-None-Match / If-Modified-Since from the archive index, else the local file's mtime); 304, or a server that
    ignores the condition but serves the same ETag/Last-Modified/size, is treated as unchanged and the body is not read.
  * Big downloads (>= FURP_FETCH_BIG_MB, default 100) run off peak: loader.offpeak.is_download_quiet = its quiet hours (19:00-02:00 Central,
    weekends) plus nights and weekends U.S. Eastern (19:00-07:00 ET), so the nightly cron (02:30 ET) is inside it (NP_NOW=1 overrides).
    If the window is further away than FURP_FETCH_MAX_WAIT_MIN (default 240) the download is deferred (status "deferred"; tried again
    next run) so a job never sleeps for most of a day.
  * interactive=True (a web request at page time, e.g. app/s1profile.py): never queues behind a bulk transfer or backs off: waits at most
    3 s for the host lock, one try, FetchError otherwise.
  * robots.txt is cached per host (24 h) and checked before crawl-style requests (get/post); bulk files are named files, not crawls.
  * A file already archived with the same hash is never uploaded again; a file missing locally but archived is restored from the
    archive instead of fetched (conditional check first, so a newer publish still wins).
  * `--from-archive <date|latest>` on any converted loader's command line: download() restores from the archive and never touches the
    network (`fetch.cli_init()` strips the flag; it also runs at import when the flag is present).
The FSIS recall fetcher (fixed agreement) and the Companies House fetcher's own limiter are not routed through the pacing here.
"""

from __future__ import annotations

import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.robotparser
from contextlib import nullcontext
from dataclasses import dataclass
from email.utils import formatdate, parsedate_to_datetime
from pathlib import Path
from urllib.parse import unquote, urlparse

from loader import rawarchive
from loader.source import SourceDown

STATE_DIR = Path(os.environ.get("FURP_FETCH_DIR", str(Path.home() / ".cache" / "furp-fetch")))
BIG_MB = float(os.environ.get("FURP_FETCH_BIG_MB", "100"))
MAX_WAIT_MIN = float(os.environ.get("FURP_FETCH_MAX_WAIT_MIN", "240"))
DEFAULT_INTERVAL = 2.0

# Per-host limits. interval = seconds between requests (one at a time); curl = this host 403s python clients, use curl with our UA;
# robots = False for hosts whose robots.txt is not meaningful for named bulk files; own_limiter = the caller paces itself (no wait here).
HOSTS: dict[str, dict] = {
    # SEC fair access: max 10 requests/second, declared User-Agent. One at a time at ~7/s stays well under it.
    "www.sec.gov": {"interval": 0.15, "note": "SEC fair-access policy: <= 10 req/s with a declared UA"},
    "data.sec.gov": {"interval": 0.15, "note": "SEC fair-access policy"},
    "api.adviserinfo.sec.gov": {"interval": 0.5, "note": "IAPD: SEC fair access, well under 10 req/s with a declared UA"},
    "reports.adviserinfo.sec.gov": {"interval": 1.0, "note": "IAPD filing PDFs: one at a time"},
    "efts.sec.gov": {"interval": 0.15, "note": "SEC fair-access policy"},
    "api.fda.gov": {"interval": 0.5, "note": "openFDA: 240 requests/min without a key"},
    "download.open.fda.gov": {"interval": 2.0},
    "clinicaltrials.gov": {"interval": 1.5, "note": "ClinicalTrials.gov API: about 50 requests/min per IP"},
    "api.fdic.gov": {"interval": 1.0},
    "api.usaspending.gov": {"interval": 1.0, "note": "USAspending blocks the dev IP: run from prod"},
    "files.usaspending.gov": {"interval": 2.0},
    "api.regulations.gov": {"interval": 1.0, "note": "api.data.gov key limits"},
    "api.stlouisfed.org": {"interval": 0.7, "note": "FRED: 120 requests/min; we stay at about 85"},
    "elibrary.ferc.gov": {"interval": 2.0},
    "api.company-information.service.gov.uk": {"interval": 0.0, "own_limiter": True, "note": "Companies House: its own 575/5-min limiter (advisory lock 778102)"},
    "data.fcc.gov": {"curl": True}, "www.fcc.gov": {"curl": True}, "wirelessftp.fcc.gov": {"curl": True},
    "data.cms.gov": {"interval": 2.0}, "download.cms.gov": {"interval": 2.0},
    "www.nhtsa.gov": {"interval": 2.0}, "static.nhtsa.gov": {"interval": 2.0},
    # Hosts named by the 2026-12-18 conversion (documented limits where the site states one; the default is 2 s between requests).
    "www.gov.uk": {"interval": 0.35, "note": "GOV.UK Search/Content API: about 10 req/s documented"},
    "assets.publishing.service.gov.uk": {"interval": 1.0},
    "api.ipums.org": {"interval": 2.0, "note": "metadata endpoints return 429 when polled quickly"},
    "www2.census.gov": {"interval": 3.0, "note": "rejects bursts"},
    "lda.senate.gov": {"interval": 0.5, "note": "120 req/min with a key (15/min without)"},
    "web.archive.org": {"interval": 4.0, "note": "Internet Archive asks for about 15 req/min or less"},
    "fred.stlouisfed.org": {"interval": 0.7},
    "data.gdeltproject.org": {"interval": 0.25, "note": "GDELT: free with attribution; 96 files a day"},
    "data.transportation.gov": {"interval": 4.0, "note": "Socrata (FMCSA): 4 s between 50k-row pages"},
    "data.cityofnewyork.us": {"interval": 3.0},
    "www.commerce.alaska.gov": {"curl": True, "note": "state bot protection 403s python clients"},
    "ccewuksprdoneregsadata1.blob.core.windows.net": {"interval": 3.0, "note": "Charity Commission extracts"},
    "api.pmg.org.za": {"interval": 1.0},
    "nces.ed.gov": {"interval": 1.0},
    "www.fsis.usda.gov": {"interval": 86400, "note": "FSIS agreement: ONE request a night; loader.fsis_recalls does not use this module"},
}
# AWS Open Data: a public object store built for many readers at once (regulations.gov "mirrulations" copy, loader/tariff.py).
HOSTS["mirrulations.s3.amazonaws.com"] = {"concurrent": True, "interval": 0.0, "robots": False, "note": "AWS Open Data bucket"}
HOSTS["www.govinfo.gov"] = {"interval": 1.0, "note": "GPO GovInfo: Federal Register full text"}
DEFAULT_HOST = {"interval": DEFAULT_INTERVAL}


class FetchError(Exception):
    pass


class RobotsDisallowed(FetchError):
    pass


@dataclass
class Result:
    path: Path | None
    status: str                      # downloaded | unchanged | restored | deferred
    url: str = ""
    sha256: str = ""
    etag: str = ""
    last_modified: str = ""
    size: int = 0
    archived: bool = False

    @property
    def changed(self) -> bool:       # a new file to parse (a restore counts: the loader asked for it)
        return self.status in ("downloaded", "restored")

    @property
    def deferred(self) -> bool:
        return self.status == "deferred"


def user_agent() -> str:
    from app.config import REPORT_TO
    return f"FURP.org public-records research (contact: {REPORT_TO})"


def host_cfg(host: str) -> dict:
    return {**DEFAULT_HOST, **HOSTS.get(host, {})}


# ---------------------------------------------------------------- command line: --from-archive
FROM_ARCHIVE: str | None = None


def cli_init(argv: list[str] | None = None) -> str | None:
    """Strip `--from-archive <date|latest>` (and `--from-archive=<..>`) from argv (in place for sys.argv); sets FROM_ARCHIVE."""
    global FROM_ARCHIVE
    a = sys.argv if argv is None else argv
    for i, x in enumerate(list(a)):
        if x == "--from-archive":
            FROM_ARCHIVE = a[i + 1] if i + 1 < len(a) and not a[i + 1].startswith("--") else "latest"
            del a[i:i + (2 if a[i + 1:i + 2] and not a[i + 1].startswith("--") else 1)]
            break
        if x.startswith("--from-archive="):
            FROM_ARCHIVE = x.split("=", 1)[1] or "latest"
            del a[i]
            break
    return FROM_ARCHIVE


if "--from-archive" in " ".join(sys.argv) and FROM_ARCHIVE is None:
    cli_init()


# ---------------------------------------------------------------- per-host lock and pacing
class _HostLock:
    """flock on a per-host file (one request at a time, across processes) plus a small state file: last request time and a
    'do not call before' time left by a 429/503."""

    def __init__(self, host: str, timeout: float | None = None):
        self.timeout = timeout
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r"[^\w.\-]", "_", host)
        self.lock_path = STATE_DIR / f"{safe}.lock"
        self.state_path = STATE_DIR / f"{safe}.json"
        self.fd = None

    def __enter__(self):
        self.fd = open(self.lock_path, "a+")
        if self.timeout is None:
            fcntl.flock(self.fd, fcntl.LOCK_EX)
            return self
        end = time.time() + self.timeout
        while True:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except OSError:
                if time.time() >= end:
                    self.fd.close()
                    raise FetchError(f"{self.lock_path.stem}: busy with another transfer (interactive request not queued)")
                time.sleep(0.1)

    def state(self) -> dict:
        try:
            return json.loads(self.state_path.read_text())
        except Exception:
            return {}

    def save(self, **kw) -> None:
        s = self.state()
        s.update(kw)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(s))
        os.replace(tmp, self.state_path)

    def pace(self, interval: float, sleep=time.sleep) -> None:
        s = self.state()
        wait = max(s.get("last", 0) + interval, s.get("until", 0)) - time.time()
        if wait > 0:
            sleep(min(wait, 3600))

    def __exit__(self, *a):
        try:
            self.save(last=time.time())
        finally:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
            self.fd.close()


class _NoLock:
    """For hosts marked concurrent: no lock, no pause; a 429/503 still backs off in the calling thread."""

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass

    def save(self, **kw) -> None:
        if "until" in kw:
            _sleep(max(0.0, min(kw["until"] - time.time(), 60)))

    def pace(self, interval: float, sleep=time.sleep) -> None:
        pass


_sleep = time.sleep   # tests replace fetch._sleep


def _retry_after(h) -> float | None:
    v = (h.get("Retry-After") or "").strip()
    if not v:
        return None
    if v.isdigit():
        return float(v)
    try:
        return max(0.0, parsedate_to_datetime(v).timestamp() - time.time())
    except Exception:
        return None


RETRY_STATUS = {429, 500, 502, 503, 504}
MAX_TRIES = int(os.environ.get("FURP_FETCH_TRIES", "5"))


def _session():
    import requests
    s = requests.Session()
    s.headers["User-Agent"] = user_agent()
    return s


def _do(method: str, url: str, *, headers=None, stream=False, timeout=120, lk=None, interactive=False, **kw):
    """One polite request: host lock, pause, UA, retries on 429/5xx with Retry-After/exponential backoff. Returns the response.
    With lk= (a lock the caller already holds, as download() does for the whole transfer) the lock is not taken again."""
    host = urlparse(url).netloc.lower()
    cfg = host_cfg(host)
    h = {"User-Agent": user_agent(), **(headers or {})}
    last = None
    held = lk is not None
    lk = lk or (_NoLock() if cfg.get("concurrent") else _HostLock(host, timeout=3.0 if interactive else None))
    tries = 1 if interactive else MAX_TRIES
    for attempt in range(tries):
        with (nullcontext(lk) if held else lk):
            if interactive and not held and lk.state().get("until", 0) - time.time() > 3:
                raise FetchError(f"{host}: asked us to wait; not waiting for an interactive request")
            if not cfg.get("own_limiter"):
                lk.pace(min(cfg.get("interval", DEFAULT_INTERVAL), 2.0) if interactive else cfg.get("interval", DEFAULT_INTERVAL), _sleep)
            try:
                import requests
                resp = requests.request(method, url, headers=h, stream=stream, timeout=timeout, **kw)
            except Exception as e:  # noqa: BLE001 - network error: back off and retry
                last = f"{type(e).__name__}: {e}"
                lk.save(until=time.time() + min(30 * 2 ** attempt, 900))
                resp = None
            if resp is not None:
                if resp.status_code not in RETRY_STATUS:
                    return resp
                ra = _retry_after(resp.headers)
                wait = min(ra if ra is not None else 30 * 2 ** attempt, 900 if ra is None else 3600)
                lk.save(until=time.time() + wait)
                last = f"HTTP {resp.status_code}" + (f" (Retry-After {ra:.0f}s)" if ra is not None else "")
                resp.close()
        if attempt < tries - 1:
            print(f"fetch: {host} said {last}; backing off before retry {attempt + 2}/{tries}", file=sys.stderr)
    raise FetchError(f"{url}: gave up after {tries} tries ({last}); try again later")


# ---------------------------------------------------------------- robots.txt
_robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}


def robots_allowed(url: str) -> bool:
    """robots.txt of the URL's host (cached in memory and 24 h on disk); a missing/unreadable robots.txt allows everything."""
    u = urlparse(url)
    host = u.netloc.lower()
    cfg = host_cfg(host)
    if cfg.get("robots") is False or cfg.get("own_limiter"):
        return True
    if host not in _robots:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        cache = STATE_DIR / (re.sub(r"[^\w.\-]", "_", host) + ".robots.txt")
        text = None
        if cache.exists() and time.time() - cache.stat().st_mtime < 86400:
            text = cache.read_text()
        else:
            try:
                r = _do("GET", f"{u.scheme}://{host}/robots.txt", timeout=30)
                text = r.text if r.status_code == 200 else ""
            except Exception:
                text = ""
            cache.write_text(text)
        rp = urllib.robotparser.RobotFileParser()
        rp.parse(text.splitlines())
        _robots[host] = rp
    rp = _robots[host]
    return rp.can_fetch(user_agent(), url) and rp.can_fetch("*", url)


def _check_robots(url: str) -> None:
    if not robots_allowed(url):
        raise RobotsDisallowed(f"{url}: disallowed by robots.txt, not fetched")


# ---------------------------------------------------------------- small requests
def get(url: str, *, params=None, headers=None, timeout=120, crawl=True, interactive=False, **kw):
    """A polite GET (requests.Response). crawl=True checks robots.txt first. interactive=True: a web request, fail fast (see module doc)."""
    if crawl:
        _check_robots(url)
    return _do("GET", url, params=params, headers=headers, timeout=timeout, interactive=interactive, **kw)


def post(url: str, *, headers=None, timeout=120, crawl=True, **kw):
    if crawl:
        _check_robots(url)
    return _do("POST", url, headers=headers, timeout=timeout, **kw)


def head(url: str, *, headers=None, timeout=60) -> dict:
    """Response headers of a HEAD (falls back to a ranged GET when the server refuses HEAD). Lower-cased keys."""
    r = _do("HEAD", url, headers=headers, timeout=timeout, allow_redirects=True)
    if r.status_code >= 400 and r.status_code != 404:
        r = _do("GET", url, headers={**(headers or {}), "Range": "bytes=0-0"}, timeout=timeout, stream=True)
        r.close()
    return {k.lower(): v for k, v in r.headers.items()}


# ---------------------------------------------------------------- bulk downloads
def _filename(url: str, hdrs, dest: Path) -> str:
    cd = hdrs.get("Content-Disposition") or hdrs.get("content-disposition") or ""
    m = re.search(r"filename\*?=(?:UTF-8'')?\"?([^\";]+)", cd)
    if m:
        return unquote(m.group(1).strip())
    base = unquote(os.path.basename(urlparse(url).path))
    return base if re.search(r"\.\w{2,5}$", base) else dest.name


DEFERRED = Path.home() / "furp-config" / "deferred_downloads.txt"     # nightly steps with a file waiting for the download window


def _queue_step() -> None:
    """The nightly step this runs in is run again as soon as the window opens (scripts/retry_sources.sh, hourly), not at the same late hour tomorrow."""
    step = os.environ.get("NP_STEP")
    if not step:
        return
    try:
        DEFERRED.parent.mkdir(exist_ok=True)
        if step not in (DEFERRED.read_text().splitlines() if DEFERRED.exists() else []):
            with DEFERRED.open("a") as f:
                f.write(step + "\n")
    except OSError:
        pass


def take_deferred() -> list[str]:
    """The steps waiting for the download window, taken off the list; none while it is closed."""
    from loader import offpeak
    if not offpeak.is_download_quiet() or not DEFERRED.exists():
        return []
    steps = list(dict.fromkeys(x for x in DEFERRED.read_text().splitlines() if x.strip()))
    DEFERRED.unlink()
    return steps


def _offpeak(label: str, size: int | None, status) -> str:
    """'go' (quiet hours now, or not big), 'defer' (the quiet hours are too far away: tried again next run) or 'wait'."""
    if size is None or size < BIG_MB * 1e6 or os.environ.get("NP_NOW") == "1":
        return "go"
    from loader import offpeak
    secs = offpeak.seconds_until_download_quiet()
    if secs <= 0:
        return "go"
    if secs / 60 > MAX_WAIT_MIN:
        status(f"fetch: {label} is {size / 1e6:,.0f} MB; the quiet hours are {secs / 3600:.1f} h away, deferring to a later run (NP_NOW=1 downloads now)")
        _queue_step()
        return "defer"
    return "wait"


def download(url: str, dest, *, source: str, headers=None, force: bool = False, archive: bool = True, name: str | None = None,
             heavy: bool = False, timeout: int = 600, varies: bool = False, status=print) -> Result:
    """Fetch one bulk file to dest if the source has a newer copy than the one we hold; archive it before the caller parses it.
    An empty, damaged or suddenly tiny file is refused (SourceDown) and the last good copy stays; varies=True: a change file, any size is normal."""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    # --from-archive: never touch the network
    if FROM_ARCHIVE:
        try:
            p = rawarchive.restore(source, dest, name=dest.name, url=url, date=FROM_ARCHIVE, status=status)
        except rawarchive.NotArchived:
            p = rawarchive.restore(source, dest, url=url, date=FROM_ARCHIVE, status=status)
        return Result(p, "restored", url, size=p.stat().st_size)
    host = urlparse(url).netloc.lower()
    prev = None
    try:
        rows = rawarchive.index().find(source=source, url=url)
        prev = rows[0] if rows else None
    except Exception:
        prev = None
    cond = dict(headers or {})
    if not force:
        if prev and prev.get("etag"):
            cond["If-None-Match"] = prev["etag"]
        if prev and prev.get("last_modified"):
            cond["If-Modified-Since"] = prev["last_modified"]
        elif dest.exists():
            cond["If-Modified-Since"] = formatdate(dest.stat().st_mtime, usegmt=True)
    cfg = host_cfg(host)
    if cfg.get("curl"):
        return _download_curl(url, dest, source, cond, prev, force, archive, name, status, varies)
    part = dest.with_name(dest.name + ".part")
    got = None
    for _round in (0, 1):
        waiting = False
        with _HostLock(host) as lk:            # one request at a time per host, for the whole transfer
            r = _do("GET", url, headers=cond, stream=True, timeout=timeout, lk=lk)
            try:
                if r.status_code == 304:
                    return _unchanged(dest, prev, url, source, status, archive)
                if r.status_code >= 400:
                    raise FetchError(f"{url}: HTTP {r.status_code}")
                etag, lm = r.headers.get("ETag", ""), r.headers.get("Last-Modified", "")
                clen = int(r.headers.get("Content-Length") or 0) or None
                if not force and prev and ((etag and etag == prev.get("etag")) or
                                           (not etag and lm and lm == prev.get("last_modified") and clen in (None, prev.get("size")))):
                    return _unchanged(dest, prev, url, source, status, archive)
                verdict = "go" if _round else _offpeak(dest.name, clen if clen is not None else (int(BIG_MB * 1e6) if heavy else None), status)
                if verdict == "defer":
                    return Result(None, "deferred", url)
                if verdict == "wait":
                    waiting = True            # leave the host alone while we sleep, then ask again
                else:
                    h = hashlib.sha256()
                    n = 0
                    with open(part, "wb") as f:
                        for chunk in r.iter_content(1024 * 1024):
                            f.write(chunk)
                            h.update(chunk)
                            n += len(chunk)
                    if clen and n != clen and not r.headers.get("Content-Encoding"):
                        part.unlink(missing_ok=True)
                        raise FetchError(f"{url}: short download ({n} of {clen} bytes)")
                    got = (h.hexdigest(), n, etag, lm, name or _filename(url, r.headers, dest))
            finally:
                r.close()
        if waiting:
            from loader import offpeak
            offpeak.wait_download(f"fetch {dest.name}", status=status)
            continue
        break
    if not got:
        raise FetchError(f"{url}: could not download")
    refuse_bad(part, got[1], prev, dest, url, varies)
    return _finish(part, dest, got[0], got[1], prev, url, source, got[2], got[3], got[4], status, archive)   # the archive upload happens outside the host lock


MIN_SHARE = 0.5          # of the last good copy; no whole-file source has ever gone under 0.8 (checked 2026-12-28)


def refuse_bad(part: Path, n: int, prev, dest: Path, url: str, varies: bool = False) -> None:
    """Owner, 2026-12-28: never put an empty or cut-off file over a good one. FURP_ACCEPT_SMALL=1 takes one that really did shrink."""
    last = (prev or {}).get("size") or 0
    bad = None
    if n == 0:
        bad = "an empty file"
    elif dest.suffix.lower() in (".zip", ".csv", ".xlsx", ".txt") and part.open("rb").read(200).lstrip().lower().startswith((b"<!doctype html", b"<html")):
        bad = "a web page (an error message?)"
    elif not varies and last >= 100_000 and n < MIN_SHARE * last and os.environ.get("FURP_ACCEPT_SMALL") != "1":
        bad = f"a file of {n:,} bytes, the last good one had {last:,}"
    if bad:
        part.unlink(missing_ok=True)
        raise SourceDown(f"{urlparse(url).netloc} sent {bad} for {os.path.basename(urlparse(url).path) or dest.name}; the last good copy stays")


def _is_current(dest: Path, prev) -> bool:
    """The local copy is the version last downloaded. That may have been on the other server: the history is shared, the disks are not, and an
    old local file taken for the current one put old rows back into live tables (2026-12-27)."""
    if not dest.exists():
        return False
    if not prev or not prev.get("sha256"):
        return True                        # nothing to compare with
    if prev.get("size") and dest.stat().st_size != prev["size"]:
        return False
    return rawarchive.sha256_file(dest) == prev["sha256"]


def _unchanged(dest: Path, prev, url, source, status, archive) -> Result:
    """The source has nothing newer. If the local copy is gone or older but the archive has the current one, restore from the archive."""
    if prev and archive and not _is_current(dest, prev):
        try:
            rawarchive.restore(source, dest, name=prev.get("dest_name"), url=url, status=status)
            return Result(dest, "restored", url, sha256=prev.get("sha256") or "", size=dest.stat().st_size, archived=True)
        except Exception as e:  # noqa: BLE001
            status(f"fetch: {url} unchanged but not restorable from the archive ({e}); fetching it")
            return download(url, dest, source=source, force=True, status=status)
    return Result(dest if dest.exists() else None, "unchanged", url, sha256=(prev or {}).get("sha256") or "",
                  etag=(prev or {}).get("etag") or "", last_modified=(prev or {}).get("last_modified") or "")


def _finish(part: Path, dest: Path, sha: str, n: int, prev, url, source, etag, lm, fname, status, archive) -> Result:
    if prev and prev.get("sha256") == sha and _is_current(dest, prev):
        part.unlink(missing_ok=True)       # same bytes as the copy we already hold and archived
        return Result(dest, "unchanged", url, sha256=sha, etag=etag, last_modified=lm, size=n, archived=True)
    os.replace(part, dest)
    try:
        if lm:
            ts = parsedate_to_datetime(lm).timestamp()
            os.utime(dest, (ts, ts))
    except Exception:
        pass
    rec = None
    if archive:
        rec = rawarchive.archive_file(source, dest, url=url, name=fname, dest_name=dest.name, etag=etag, last_modified=lm,
                                      sha256=sha, status=status)
    return Result(dest, "downloaded", url, sha256=sha, etag=etag, last_modified=lm, size=n, archived=rec is not None)


def _download_curl(url, dest, source, cond, prev, force, archive, name, status, varies=False) -> Result:
    """Same contract through curl (hosts that refuse python clients). Takes the host lock for the whole transfer."""
    host = urlparse(url).netloc.lower()
    part = dest.with_name(dest.name + ".part")
    hdr = dest.with_name(dest.name + ".hdr")
    lk = _HostLock(host)
    with lk:
        lk.pace(host_cfg(host).get("interval", DEFAULT_INTERVAL), _sleep)
        cmd = ["curl", "-sSL", "-A", user_agent(), "-D", str(hdr), "-o", str(part), "-w", "%{http_code}", "--max-time", "7200"]
        for k, v in cond.items():
            cmd += ["-H", f"{k}: {v}"]
        out = subprocess.run(cmd + [url], capture_output=True, text=True)
    code = out.stdout.strip()[-3:]
    heads = {}
    try:
        blocks = [x for x in re.split(r"\r?\n\r?\n", hdr.read_text(errors="replace")) if x.strip()]
        for ln in (blocks[-1] if blocks else "").splitlines():
            if ":" in ln:
                k, v = ln.split(":", 1)
                heads[k.strip().lower()] = v.strip()
    except Exception:
        pass
    hdr.unlink(missing_ok=True)
    if code == "304":
        part.unlink(missing_ok=True)
        return _unchanged(dest, prev, url, source, status, archive)
    if out.returncode != 0 or not code.startswith("2"):
        part.unlink(missing_ok=True)
        raise FetchError(f"{url}: curl exit {out.returncode}, HTTP {code} {out.stderr.strip()[:200]}")
    refuse_bad(part, part.stat().st_size, prev, dest, url, varies)
    sha = rawarchive.sha256_file(part)
    fname = name or _filename(url, heads, dest)
    return _finish(part, dest, sha, part.stat().st_size, prev, url, source, heads.get("etag", ""), heads.get("last-modified", ""), fname,
                   status, archive)


# ---------------------------------------------------------------- crawled folders and API responses
def archive_dir(source: str, folder, *, name: str | None = None, status=print) -> dict | None:
    """Bundle a folder of crawled pages (one tar, original file names inside) into the archive; unchanged bundles are not re-uploaded."""
    import tarfile
    folder = Path(folder)
    if rawarchive.store() is None or not folder.is_dir() or FROM_ARCHIVE:
        return None
    tmp = folder.parent / f".rawtar-{os.getpid()}.tar"
    try:
        with tarfile.open(tmp, "w") as tf:
            for f in sorted(folder.iterdir()):
                if f.is_file() and not f.name.startswith(".") and not f.name.endswith((".part", ".tmp")):
                    ti = tf.gettarinfo(f, arcname=f.name)
                    ti.mtime = 0
                    with open(f, "rb") as fh:
                        tf.addfile(ti, fh)
        return rawarchive.archive_file(source, tmp, name=name or f"{folder.name}.tar", dest_name=name or f"{folder.name}.tar",
                                       kind="crawl-bundle", status=status)
    except Exception as e:  # noqa: BLE001
        status(f"raw archive: FAILED bundling {folder}: {e}")
        return None
    finally:
        tmp.unlink(missing_ok=True)


def archive_bytes(source: str, name: str, data: bytes, *, url: str | None = None, status=print) -> dict | None:
    """Archive a small API response (kept as served) — for one-request sources where the response IS the source file."""
    if rawarchive.store() is None or FROM_ARCHIVE:
        return None
    import tempfile
    with tempfile.NamedTemporaryFile(dir=os.environ.get("FURP_RAW_TMP", "/bulk") if os.path.isdir(os.environ.get("FURP_RAW_TMP", "/bulk")) else None,
                                     suffix=".raw", delete=False) as t:
        t.write(data)
    rec = rawarchive.archive_file(source, t.name, url=url, name=name, dest_name=name, kind="response", status=status)
    if rec is not None:
        os.unlink(t.name)            # on a failure the file stays, so the nightly `rawarchive retry` can upload it
    return rec
