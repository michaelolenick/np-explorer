"""Verified human visitors: one honest daily number (owner, 2026-12-18).

GA4 showed ~1.5M weekly "active users", flat around the clock and mostly from a few countries: bots. This counts a visitor as a
person only if (a) the page loaded and ran static/hv.js, (b) the page stayed open 5+ seconds, and (c) the visitor scrolled, clicked,
touched or pressed a key. Then hv.js sends ONE beacon (POST /_hv) for that page view.

What is stored: per UTC day, a count of unique humans (a keyed hash of IP + user agent, the key being a random salt that exists for
that day only and is deleted at the daily rollup), human page views, and counts by page, country (Cloudflare's CF-IPCountry header)
and referrer domain. No raw IP, no user agent, no cookie id is stored or logged. The beacon never touches the database inside the
request: events go to an in-memory buffer that a background thread writes every few seconds, one batch per process.

Limits, stated plainly: a bot that runs a real browser AND scrolls or clicks for 5 seconds still counts; this removes the bulk of the
scripted traffic, it does not prove personhood. Counting runs on production only (APP_ENV=prod), so dev never mixes in.

Beside it the nightly rollup (scripts/hv_rollup.py) pulls Cloudflare's daily totals through the GraphQL Analytics API. The Free plan
has no bot score, so "Cloudflare likely human" is its `visits` measure: successful HTML page views by real browsers (not verified
bots, not cached assets), a proxy and not a person count. GA4 has no credentials here, so that column stays n/a.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import threading
import time
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response

from app import analytics
from app.config import SITE_URL

log = logging.getLogger("np.humans")
router = APIRouter()

_SITE = (urlsplit(SITE_URL).hostname or "").lower()
ENABLED = analytics.ENABLED and _SITE in ("furp.org", "www.furp.org")
FLUSH_EVERY = 10            # seconds
MIN_MS = 4500               # the page was open at least ~5 s (the script waits 5 s; a little slack for timer jitter)
MAX_MS = 24 * 3600 * 1000
PER_VISITOR_PER_MIN = 40    # beacons per hash per minute (a person sends one per page view)
MAX_KEYS = 30000            # buffered distinct (day, kind, key) counters per process: a hostile spray of paths cannot grow it
ACTS = {"s", "c", "k", "t"}
_HEX = re.compile(r"^[0-9a-f]{8,32}$")
_HOST = re.compile(r"^[a-z0-9]([a-z0-9.-]{0,78}[a-z0-9])?$")
_CC = re.compile(r"^[A-Z0-9]{2}$")

_lock = threading.Lock()
_seen: dict[tuple, int] = {}         # (day, hash) -> page views
_counts: dict[tuple, int] = {}       # (day, kind, key) -> n
_pv_ids: dict[str, float] = {}       # page-view ids already counted (per process, a few minutes): a repeated beacon counts once
_rate: dict[bytes, list] = {}        # hash -> [window start, n]
_salt: tuple[date, bytes] | None = None
_salt_lock = threading.Lock()
_thread: threading.Thread | None = None


def today() -> date:
    return datetime.now(timezone.utc).date()


def _load_salt() -> tuple[date, bytes] | None:
    """Today's salt, created by whichever process asks first (shared through the database so all workers agree)."""
    global _salt
    d = today()
    with _salt_lock:
        if _salt and _salt[0] == d:
            return _salt
        from app.db import pool
        try:
            with pool.connection() as conn:
                conn.execute("INSERT INTO hv.salt (day, salt) VALUES (%s, %s) ON CONFLICT DO NOTHING", (d, secrets.token_bytes(32)))
                row = conn.execute("SELECT salt FROM hv.salt WHERE day = %s", (d,)).fetchone()
            _salt = (d, bytes(row["salt"]))
        except Exception:  # noqa: BLE001 - no salt, no counting; never an error for the visitor
            log.exception("humans: salt")
            return None
        return _salt


def _page(p) -> str | None:
    if not isinstance(p, str) or not p.startswith("/") or len(p) > 300:
        return None
    p = re.split(r"[?#]", p, 1)[0]
    if len(p) > 1:
        p = p.rstrip("/")
    if not p or len(p) > 120 or any(ord(c) < 32 or ord(c) == 127 for c in p):
        return None
    return p


def _referrer(r) -> str:
    if r == "-":
        return "(internal)"
    if not isinstance(r, str) or not r:
        return "(direct)"
    r = r.lower().strip()
    r = r[4:] if r.startswith("www.") else r
    if r in (_SITE.removeprefix("www."), "furp.org") or r.endswith(".furp.org"):
        return "(internal)"
    return r if _HOST.match(r) else "(other)"


def _hash(salt: bytes, ip: str, ua: str) -> bytes:
    return hashlib.blake2b(ip.encode() + b"|" + ua.encode()[:300], key=salt, digest_size=12).digest()


def accept(ip: str | None, ua: str, headers, data: dict, now: float | None = None) -> bool:
    """Count one beacon in the buffer (no database). True when it counted."""
    now = now or time.time()
    if not ip or analytics.is_internal(ip):
        return False
    if analytics.classify_ua(ua) != "human" or analytics.script_claiming_browser(ua, headers):
        return False
    pid, page, act, ms = data.get("i"), _page(data.get("p")), data.get("a"), data.get("t")
    if not (isinstance(pid, str) and _HEX.match(pid)) or page is None or act not in ACTS:
        return False
    if not isinstance(ms, (int, float)) or isinstance(ms, bool) or not MIN_MS <= ms <= MAX_MS:
        return False
    s = _salt if _salt and _salt[0] == today() else None
    if s is None:
        return False
    day, salt = s
    h = _hash(salt, ip, ua)
    cc = (headers.get("cf-ipcountry") or "").strip().upper()
    cc = cc if _CC.match(cc) else "??"
    ref = _referrer(data.get("r"))
    with _lock:
        r = _rate.get(h)
        if r is None or now - r[0] > 60:
            if len(_rate) > 50000:
                _rate.clear()
            r = _rate[h] = [now, 0]
        r[1] += 1
        if r[1] > PER_VISITOR_PER_MIN:
            return False
        if pid in _pv_ids:
            return False
        if len(_pv_ids) > 100000:
            for k in [k for k, t in _pv_ids.items() if now - t > 600]:
                del _pv_ids[k]
            if len(_pv_ids) > 100000:
                _pv_ids.clear()
        _pv_ids[pid] = now
        _seen[(day, h)] = _seen.get((day, h), 0) + 1
        for kind, key in (("page", page), ("country", cc), ("ref", ref)):
            k = (day, kind, key)
            if k in _counts or len(_counts) < MAX_KEYS:
                _counts[k] = _counts.get(k, 0) + 1
    _ensure_thread()
    return True


def _ensure_thread() -> None:
    global _thread
    if _thread is None or not _thread.is_alive():
        with _lock:
            if _thread is None or not _thread.is_alive():
                _thread = threading.Thread(target=_flusher, name="humans-flush", daemon=True)
                _thread.start()


def _flusher() -> None:
    while True:
        time.sleep(FLUSH_EVERY)
        try:
            flush()
        except Exception:  # noqa: BLE001 - a lost batch only lowers counts
            log.exception("humans: flush")


def flush() -> int:
    global _seen, _counts
    with _lock:
        seen, counts, _seen, _counts = _seen, _counts, {}, {}
    if not seen and not counts:
        return 0
    from app.db import pool
    with pool.connection() as conn, conn.transaction():
        cur = conn.cursor()
        # In key order: workers flushing overlapping keys in different orders could deadlock.
        cur.executemany("INSERT INTO hv.seen (day, h, pv) VALUES (%s, %s, %s) ON CONFLICT (day, h) DO UPDATE SET pv = hv.seen.pv + EXCLUDED.pv",
                        [(d, h, n) for (d, h), n in sorted(seen.items())])
        cur.executemany("INSERT INTO hv.counts (day, kind, key, n) VALUES (%s, %s, %s, %s) "
                        "ON CONFLICT (day, kind, key) DO UPDATE SET n = hv.counts.n + EXCLUDED.n",
                        [(d, k, key, n) for (d, k, key), n in sorted(counts.items())])
    return len(seen)


@router.post("/_hv", include_in_schema=False)
async def beacon(request: Request):
    """The human-visitor beacon. Always 204, whatever happens: a visitor never sees an error from it."""
    try:
        if ENABLED:
            body = (await request.body())[:600]
            if _salt is None or _salt[0] != today():
                await run_in_threadpool(_load_salt)
            data = json.loads(body.decode("utf-8", "ignore"))
            if isinstance(data, dict):
                accept(request.client.host if request.client else None, request.headers.get("user-agent", ""), request.headers, data)
    except Exception:  # noqa: BLE001
        pass
    return Response(status_code=204)


# --- the daily rollup -----------------------------------------------------------------------------------------------------

def rollup(conn, upto: date | None = None) -> list[date]:
    """Turn every finished day's raw rows into one hv.daily row, then delete the raw rows and that day's salt (so the hashes can
    never be matched to an IP again). Returns the days rolled up."""
    upto = upto or today()
    days = [r["day"] for r in conn.execute(
        "SELECT day FROM (SELECT day FROM hv.salt UNION SELECT day FROM hv.seen UNION SELECT day FROM hv.counts) x WHERE day < %s ORDER BY day", (upto,)).fetchall()]
    for d in days:
        with conn.transaction():
            humans = conn.execute("SELECT count(*) AS n FROM hv.seen WHERE day = %s", (d,)).fetchone()["n"]
            pv = conn.execute("SELECT coalesce(sum(n), 0)::bigint AS n FROM hv.counts WHERE day = %s AND kind = 'page'", (d,)).fetchone()["n"]

            def top(kind, k):
                return [[r["key"], r["n"]] for r in conn.execute(
                    "SELECT key, n FROM hv.counts WHERE day = %s AND kind = %s ORDER BY n DESC, key LIMIT %s", (d, kind, k)).fetchall()]
            conn.execute("""INSERT INTO hv.daily (day, humans, pageviews, top_pages, top_countries, top_referrers, rolled_at)
                            VALUES (%s, %s, %s, %s, %s, %s, now())
                            ON CONFLICT (day) DO UPDATE SET humans = EXCLUDED.humans, pageviews = EXCLUDED.pageviews, top_pages = EXCLUDED.top_pages,
                              top_countries = EXCLUDED.top_countries, top_referrers = EXCLUDED.top_referrers, rolled_at = now()""",
                         (d, humans, pv, json.dumps(top("page", 20)), json.dumps(top("country", 10)), json.dumps(top("ref", 20))))
            for t in ("seen", "counts", "salt"):
                conn.execute(f"DELETE FROM hv.{t} WHERE day = %s", (d,))
    return days


# --- Cloudflare ---------------------------------------------------------------------------------------------------------

CF_API = "https://api.cloudflare.com/client/v4"
LIKELY_HUMAN_FILTER = 'requestSource: "eyeball", edgeResponseContentTypeName: "html", edgeResponseStatus: 200, verifiedBotCategory: ""'


def _cf_headers() -> dict | None:
    email, key = os.environ.get("CLOUDFLARE_EMAIL"), os.environ.get("CLOUDFLARE_GLOBAL_API_KEY")
    if not (email and key):
        return None
    return {"X-Auth-Email": email, "X-Auth-Key": key, "Content-Type": "application/json"}


def _gql(client, headers, query: str) -> dict:
    r = client.post(f"{CF_API}/graphql", json={"query": query}, headers=headers, timeout=120)
    r.raise_for_status()
    j = r.json()
    if j.get("errors"):
        raise RuntimeError("cloudflare graphql: " + "; ".join(str(e.get("message"))[:120] for e in j["errors"]))
    return j["data"]["viewer"]["zones"][0]


def cloudflare_pull(conn, days_total: int = 7, adaptive_days: int = 7, sleep=time.sleep) -> dict:
    """Fill hv.daily's cf_* columns. days_total: how far back the daily totals go (the Free plan keeps ~365 days). adaptive_days: how far
    back the 'likely human' measure goes (adaptive data is kept ~31 days). Nothing here prints or stores the credentials."""
    import httpx
    h = _cf_headers()
    if not h:
        return {"error": "no Cloudflare credentials in the environment"}
    out = {"days": 0, "likely_human_days": 0}
    with httpx.Client() as c:
        zr = c.get(f"{CF_API}/zones", params={"name": "furp.org"}, headers=h, timeout=60).json()
        zone = zr["result"][0]["id"]
        end = today()                                                  # today is partial: include it, it is overwritten tomorrow
        start = end - timedelta(days=days_total)
        z = _gql(c, h, '{viewer{zones(filter:{zoneTag:"%s"}){d:httpRequests1dGroups(limit:1000,orderBy:[date_ASC],filter:{date_geq:"%s",date_leq:"%s"})'
                       '{dimensions{date} sum{requests pageViews threats} uniq{uniques}}}}}' % (zone, start, end))
        for g in z["d"]:
            conn.execute("""INSERT INTO hv.daily (day, cf_requests, cf_uniques, cf_page_views, cf_at, cf_detail) VALUES (%s, %s, %s, %s, now(), %s)
                            ON CONFLICT (day) DO UPDATE SET cf_requests = EXCLUDED.cf_requests, cf_uniques = EXCLUDED.cf_uniques,
                              cf_page_views = EXCLUDED.cf_page_views, cf_at = now(),
                              cf_detail = coalesce(hv.daily.cf_detail, '{}'::jsonb) || jsonb_build_object('threats', %s::bigint)""",
                         (g["dimensions"]["date"], g["sum"]["requests"], g["uniq"]["uniques"], g["sum"]["pageViews"],
                          json.dumps({"threats": g["sum"]["threats"]}), g["sum"]["threats"]))
            out["days"] += 1
        for i in range(0, min(adaptive_days, 30) + 1):
            d = end - timedelta(days=i)
            try:
                z = _gql(c, h, '{viewer{zones(filter:{zoneTag:"%s"}){a:httpRequestsAdaptiveGroups(limit:1,filter:{date:"%s",%s}){count sum{visits}}}}}'
                               % (zone, d, LIKELY_HUMAN_FILTER))
            except Exception as e:  # noqa: BLE001 - older than the plan's adaptive retention, or a hiccup: keep what we have
                log.warning("cloudflare adaptive %s: %s", d, str(e)[:100])
                continue
            if not z["a"]:
                continue                                                  # no traffic through Cloudflare that day (the zone is new): no row
            a = z["a"][0]
            conn.execute("""INSERT INTO hv.daily (day, cf_likely_human, cf_at, cf_detail) VALUES (%s, %s, now(), %s)
                            ON CONFLICT (day) DO UPDATE SET cf_likely_human = EXCLUDED.cf_likely_human, cf_at = now(),
                              cf_detail = coalesce(hv.daily.cf_detail, '{}'::jsonb) || EXCLUDED.cf_detail""",
                         (d, a["sum"]["visits"], json.dumps({"html_ok_requests": a["count"]})))
            out["likely_human_days"] += 1
            sleep(0.3)
    return out


# --- what the admin page and the daily email show -------------------------------------------------------------------------

def live_today(conn) -> dict:
    """Today's count so far (UTC), from the raw rows. Buffered beacons not yet written are missing: up to ~10 s per worker."""
    d = today()
    humans = conn.execute("SELECT count(*) AS n FROM hv.seen WHERE day = %s", (d,)).fetchone()["n"]
    pv = conn.execute("SELECT coalesce(sum(n), 0)::bigint AS n FROM hv.counts WHERE day = %s AND kind = 'page'", (d,)).fetchone()["n"]
    return {"day": d, "humans": humans, "pageviews": pv}


def admin_data(conn, days: int = 30) -> dict:
    rows = conn.execute("SELECT * FROM hv.daily WHERE day >= %s ORDER BY day DESC", (today() - timedelta(days=days),)).fetchall()
    latest = next((r for r in rows if r["humans"] is not None), None)
    return {"rows": rows, "latest": latest, "today": live_today(conn)}


def _fmt(n) -> str:
    return "n/a" if n is None else f"{int(n):,}"


def email_text(conn, link: str = "https://furp.org/admin#visitors") -> tuple[str, str] | None:
    """(subject summary, body) for the daily email about the latest finished day, or None when there is no verified count yet."""
    rows = conn.execute("SELECT * FROM hv.daily WHERE day < %s AND humans IS NOT NULL ORDER BY day DESC LIMIT 7", (today(),)).fetchall()
    if not rows:
        return None
    r = rows[0]
    day = r["day"]

    def tops(col, k=5):
        return "\n".join(f"  {i}. {key}  ({n:,})" for i, (key, n) in enumerate((r[col] or [])[:k], 1)) or "  none"
    ratio = ""
    if r["cf_requests"]:
        ratio = f" ({100 * r['humans'] / r['cf_uniques']:.1f}% of Cloudflare's {r['cf_uniques']:,} unique IPs)" if r["cf_uniques"] else ""
    trend = ", ".join(f"{x['day']:%m-%d} {x['humans']:,}" for x in reversed(rows))
    summary = f"{r['humans']:,} verified human visitors on {day:%b %d}"
    body = f"""{summary}.

SUMMARY for {day:%A %Y-%m-%d} (UTC day)
  Verified humans (page open 5+ s and a scroll/click/key): {_fmt(r['humans'])}{ratio}
  Human page views: {_fmt(r['pageviews'])}
  Cloudflare likely-human visits (proxy, Free plan has no bot score): {_fmt(r['cf_likely_human'])}
  Cloudflare unique IPs, all traffic: {_fmt(r['cf_uniques'])}   requests: {_fmt(r['cf_requests'])}
  GA4 users: n/a (no GA4 Data API credentials on the server)

LAST 7 DAYS, verified humans (oldest first): {trend}

TOP PAGES
{tops('top_pages')}

TOP COUNTRIES
{tops('top_countries')}

TOP REFERRERS
{tops('top_referrers')}

Full 30-day table, next to Cloudflare: {link}
How it is counted: app/humans.py. No raw IPs are stored; the hash salt is deleted each day.
"""
    return summary, body
