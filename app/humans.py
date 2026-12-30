"""Verified human visitors: the server decides who counts (admin page, "Real visitors", describes the rules).

The page script (static/m.js) only reports signals to POST /_m; this module holds every threshold and answers 200 when a page view
counts as a person. That verdict is also what lets the page script load Google's tags. Stored per UTC day: counts, a keyed hash of
IP + user agent (key = a random salt deleted at the daily rollup, no raw IP anywhere), pages, countries, referrer domains. Nothing in
the request touches the database: events are buffered and written by a background thread. The Cloudflare cross-check and the
rollup live below. Production only (APP_ENV=prod).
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
import urllib.error
import urllib.request
from collections import deque
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlencode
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
MIN_MS = 2900               # the page was visible at least 3 s (owner, 2026-12-27), a little slack for timer jitter
MAX_MS = 24 * 3600 * 1000
PER_VISITOR_PER_MIN = 120   # signals per hash per minute
MAX_KEYS = 30000            # buffered distinct (day, kind, key) counters per process: a hostile spray of paths cannot grow it
ACTS = {"m", "w", "t", "c", "k"}     # mouse moved, wheel, touch, click, key: one is required (owner, 2026-12-30). "v" (only visible) let 18,169 bots in on Dec 29.
#                                      A bare scroll event is not enough: a script can scroll a page. A person's scroll comes with one of these.
SPIKE, SPIKE_MIN = 10, 100           # a country with more than 10 times its 7-day average (and at least 100 page views) is suspect, not counted
CID_COOKIE, SID_COOKIE, SESSION_SECONDS = "_fc", "_fs", 1800
_CID = re.compile(r"^[0-9a-f]{24}$")
_HEX = re.compile(r"^[0-9a-f]{8,32}$")
_HOST = re.compile(r"^[a-z0-9]([a-z0-9.-]{0,78}[a-z0-9])?$")
_CC = re.compile(r"^[A-Z0-9]{2}$")

_lock = threading.Lock()
_seen: dict[tuple, int] = {}         # (day, hash) -> page views
_counts: dict[tuple, int] = {}       # (day, kind, key) -> n
_where: dict[tuple, str] = {}        # (day, hash) -> country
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


def accept(ip: str | None, ua: str, headers, data: dict, now: float | None = None, ids: tuple[str, int] | None = None) -> bool:
    """Count one beacon in the buffer (no database). True when it counted. ids = (client id, session id) for the GA4 hit."""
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
    title = data.get("T") if isinstance(data.get("T"), str) else ""
    full_ref = data.get("R") if isinstance(data.get("R"), str) and re.match(r"^https?://", data.get("R")) else ""
    fresh = True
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
            return True                                  # already counted: same verdict, no second count, no second GA hit
        if len(_pv_ids) > 100000:
            for k in [k for k, t in _pv_ids.items() if now - t > 600]:
                del _pv_ids[k]
            if len(_pv_ids) > 100000:
                _pv_ids.clear()
        _pv_ids[pid] = now
        _seen[(day, h)] = _seen.get((day, h), 0) + 1
        _where[(day, h)] = cc
        for kind, key in (("page", page), ("country", cc), ("ref", ref)):
            k = (day, kind, key)
            if k in _counts or len(_counts) < MAX_KEYS:
                _counts[k] = _counts.get(k, 0) + 1
    _ensure_thread()
    if fresh:
        _ga_enqueue(ids or (h.hex(), int.from_bytes(h[:4], "big")), page, cc, int(ms), title, full_ref[:300])
    return True


# --- server-side GA4 (Measurement Protocol), verified humans only ------------------------------------------------------------
# One page_view per counted page view, sent from this server to GA4 (GA4_MEASUREMENT_ID / GA4_API_SECRET in the environment; never in a
# page, log or repo). client_id is a random id from a first-party cookie, the session id changes after 30 minutes of inactivity (a
# sliding cookie); no IP and no user agent leave the server. The
# country goes as user_location (without it GA would place every visitor at this server's address). A bounded queue and one sender thread per process keep it off the request path.

GA_URL = "https://www.google-analytics.com/mp/collect"
GA_QUEUE_MAX = 2000
GA_PER_SECOND = 20
_ga_q: deque = deque(maxlen=GA_QUEUE_MAX)
_ga_thread: threading.Thread | None = None
_ga_fail = 0


def _ga_cfg() -> tuple[str, str] | None:
    mid, sec = os.environ.get("GA4_MEASUREMENT_ID", "").strip(), os.environ.get("GA4_API_SECRET", "").strip()
    return (mid, sec) if ENABLED and mid and sec else None


def _ga_event(ids: tuple[str, int], page: str, cc: str, ms: int, title: str, ref: str = "") -> dict:
    params = {"page_location": SITE_URL.rstrip("/") + page, "engagement_time_msec": max(1, min(ms, 600_000)), "session_id": ids[1]}
    if title:
        params["page_title"] = title[:120]
    if ref:
        params["page_referrer"] = ref
    body = {"client_id": ids[0], "events": [{"name": "page_view", "params": params}]}
    if cc and cc[0].isalpha() and cc not in ("XX", "T1"):
        body["user_location"] = {"country_id": cc}
    return body


def _ga_enqueue(ids: tuple[str, int], page: str, cc: str, ms: int, title: str, ref: str = "") -> None:
    global _ga_thread
    if _ga_cfg() is None:
        return
    _ga_q.append(_ga_event(ids, page, cc, ms, title, ref))
    if _ga_thread is None or not _ga_thread.is_alive():
        with _lock:
            if _ga_thread is None or not _ga_thread.is_alive():
                _ga_thread = threading.Thread(target=_ga_sender, name="humans-ga", daemon=True)
                _ga_thread.start()


def _ga_post(body: dict, cfg: tuple[str, str]) -> bool:
    """One hit. Failures log the error class or HTTP status only: the URL carries the secret and is never logged."""
    url = GA_URL + "?" + urlencode({"measurement_id": cfg[0], "api_secret": cfg[1]})
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=3) as r:
            return 200 <= r.status < 300
    except urllib.error.HTTPError as e:
        log.warning("ga4 mp: http %s", e.code)
    except Exception as e:  # noqa: BLE001
        log.warning("ga4 mp: %s", type(e).__name__)
    return False


def _ga_sender() -> None:
    global _ga_fail
    while True:
        try:
            body = _ga_q.popleft()
        except IndexError:
            time.sleep(1)
            continue
        cfg = _ga_cfg()
        if cfg:
            _ga_fail = 0 if _ga_post(body, cfg) else _ga_fail + 1
        time.sleep(1.0 / GA_PER_SECOND if _ga_fail < 5 else 30)       # after repeated failures, back off instead of hammering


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
    global _seen, _counts, _where
    with _lock:
        seen, counts, where, _seen, _counts, _where = _seen, _counts, _where, {}, {}, {}
    if not seen and not counts:
        return 0
    from app.db import pool
    with pool.connection() as conn, conn.transaction():
        cur = conn.cursor()
        # In key order: workers flushing overlapping keys in different orders could deadlock.
        cur.executemany("INSERT INTO hv.seen (day, h, pv, cc) VALUES (%s, %s, %s, %s) "
                        "ON CONFLICT (day, h) DO UPDATE SET pv = hv.seen.pv + EXCLUDED.pv, cc = coalesce(hv.seen.cc, EXCLUDED.cc)",
                        [(d, h, n, where.get((d, h))) for (d, h), n in sorted(seen.items())])
        cur.executemany("INSERT INTO hv.counts (day, kind, key, n) VALUES (%s, %s, %s, %s) "
                        "ON CONFLICT (day, kind, key) DO UPDATE SET n = hv.counts.n + EXCLUDED.n",
                        [(d, k, key, n) for (d, k, key), n in sorted(counts.items())])
    return len(seen)


@router.post("/_m", include_in_schema=False)
async def beacon(request: Request):
    """Client signals in, one verdict out: 200 when the server counts this page view as a person, else 204. Never an error."""
    try:
        if ENABLED:
            body = (await request.body())[:600]
            if _salt is None or _salt[0] != today():
                await run_in_threadpool(_load_salt)
            data = json.loads(body.decode("utf-8", "ignore"))
            if isinstance(data, dict):
                cid = request.cookies.get(CID_COOKIE, "")
                cid = cid if _CID.match(cid) else secrets.token_hex(12)
                sid = request.cookies.get(SID_COOKIE, "")
                sid = int(sid) if sid.isdigit() and len(sid) <= 10 else int(time.time())
                if accept(request.client.host if request.client else None, request.headers.get("user-agent", ""), request.headers, data,
                          ids=(cid, sid)):
                    r = Response("1", media_type="text/plain")
                    r.set_cookie(CID_COOKIE, cid, max_age=400 * 86400, secure=True, httponly=True, samesite="lax", path="/")
                    r.set_cookie(SID_COOKIE, str(sid), max_age=SESSION_SECONDS, secure=True, httponly=True, samesite="lax", path="/")
                    return r
    except Exception:  # noqa: BLE001
        pass
    return Response(status_code=204)


# --- the daily rollup -----------------------------------------------------------------------------------------------------

def spikes(views: dict[str, int], before: list[dict]) -> dict[str, float]:
    """{country: its usual page views a day} for each country with more than SPIKE times its average over its last 7 days that were not suspect
    themselves (a flood must not become the new normal). before: earlier hv.daily rows, newest first."""
    out = {}
    for cc, n in views.items():
        past = [dict(r["countries"] or r["top_countries"] or []).get(cc, 0) for r in before if cc not in (r["suspect"] or {})][:7]
        if past and n >= SPIKE_MIN and n > SPIKE * sum(past) / len(past):
            out[cc] = round(sum(past) / len(past), 1)
    return out


def tally(conn, d: date) -> dict:
    """One day from the raw rows: people and page views, with suspect countries taken out and listed."""
    views = {r["key"]: r["n"] for r in conn.execute("SELECT key, n FROM hv.counts WHERE day = %s AND kind = 'country' ORDER BY n DESC, key", (d,)).fetchall()}
    people = {r["cc"]: r["n"] for r in conn.execute("SELECT cc, count(*) AS n FROM hv.seen WHERE day = %s GROUP BY 1", (d,)).fetchall()}
    before = conn.execute("SELECT countries, top_countries, suspect FROM hv.daily WHERE day < %s AND humans IS NOT NULL ORDER BY day DESC LIMIT 60", (d,)).fetchall()
    suspect = {cc: {"humans": people.get(cc, 0), "views": views[cc], "usual": usual} for cc, usual in spikes(views, before).items()}
    return {"humans": sum(n for cc, n in people.items() if cc not in suspect), "views": sum(n for cc, n in views.items() if cc not in suspect),
            "countries": [[cc, n] for cc, n in views.items()], "suspect": suspect}


def suspect_lines(suspect: dict | None) -> list[str]:
    return [f"{cc}: {s['humans']:,} visitors, {s['views']:,} page views, usually {s['usual']:,} a day" for cc, s in (suspect or {}).items()]


def rollup(conn, upto: date | None = None) -> list[date]:
    """Turn every finished day's raw rows into one hv.daily row, then delete the raw rows and that day's salt (so the hashes can
    never be matched to an IP again). Returns the days rolled up."""
    upto = upto or today()
    days = [r["day"] for r in conn.execute(
        "SELECT day FROM (SELECT day FROM hv.salt UNION SELECT day FROM hv.seen UNION SELECT day FROM hv.counts) x WHERE day < %s ORDER BY day", (upto,)).fetchall()]
    for d in days:
        with conn.transaction():
            t = tally(conn, d)

            def top(kind, k):
                return [[r["key"], r["n"]] for r in conn.execute(
                    "SELECT key, n FROM hv.counts WHERE day = %s AND kind = %s ORDER BY n DESC, key LIMIT %s", (d, kind, k)).fetchall()]
            conn.execute("""INSERT INTO hv.daily (day, humans, pageviews, top_pages, top_countries, top_referrers, countries, suspect, rolled_at)
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, now())
                            ON CONFLICT (day) DO UPDATE SET humans = EXCLUDED.humans, pageviews = EXCLUDED.pageviews, top_pages = EXCLUDED.top_pages,
                              top_countries = EXCLUDED.top_countries, top_referrers = EXCLUDED.top_referrers,
                              countries = EXCLUDED.countries, suspect = EXCLUDED.suspect, rolled_at = now()""",
                         (d, t["humans"], t["views"], json.dumps(top("page", 20)), json.dumps([c for c in t["countries"] if c[0] not in t["suspect"]][:10]),
                          json.dumps(top("ref", 20)), json.dumps(t["countries"]), json.dumps(t["suspect"])))
            for table in ("seen", "counts", "salt"):
                conn.execute(f"DELETE FROM hv.{table} WHERE day = %s", (d,))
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
    t = tally(conn, today())
    return {"day": today(), "humans": t["humans"], "pageviews": t["views"], "suspect": suspect_lines(t["suspect"])}


def admin_data(conn, days: int = 30) -> dict:
    rows = conn.execute("SELECT * FROM hv.daily WHERE day >= %s ORDER BY day DESC", (today() - timedelta(days=days),)).fetchall()
    latest = next((r for r in rows if r["humans"] is not None), None)
    for r in rows:
        r["suspect_lines"] = suspect_lines(r["suspect"])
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
    held = suspect_lines(r.get("suspect"))
    if held:
        summary += f" ({', '.join(r['suspect'])} spike left out)"
    odd = "".join(f"\n  SUSPECT, not counted (over {SPIKE} times its 7-day average): {x}" for x in held)
    body = f"""{summary}.

SUMMARY for {day:%A %Y-%m-%d} (UTC day)
  Verified humans (page visible 3+ s, and a mouse move, scroll, touch, click or key): {_fmt(r['humans'])}{ratio}{odd}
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
