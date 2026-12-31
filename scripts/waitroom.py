#!/usr/bin/env python3
"""FURP waiting room (2026-12-17, owner request): a "servers are busy" queue that opens only when capacity runs short.

How it fits together
  * nginx holds the gate (deploy/nginx/np-waitroom-gate.conf). While the flag file /run/np-waitroom/on exists, a NEW browser page load
    (GET, Accept: text/html, no pass cookie) gets the static page public/waitroom.html with status 503. Never held: verified search
    crawlers, our own servers, anyone already browsing (an internal Referer plus the furp_js cookie), logged-in visitors, every POST,
    every non-HTML request (images, JSON, sitemaps, the Stripe webhook) and /static.
  * This daemon (127.0.0.1:8090, nginx proxies /_wr/ to it) does three things and never touches the app:
      1. watches the box every few seconds (CPU, memory, database connections, page latency) and creates or removes the flag file;
      2. runs the first-in-first-out queue: the page polls /_wr/status every 10 seconds; the first poll takes a numbered ticket (a signed
         cookie), tickets are admitted in number order at a steady rate (faster while there is headroom, never below a reserved minimum even
         while new visitors keep arriving), and an admitted visitor gets a signed 30-minute pass cookie (furp_in) that nginx checks itself with
         secure_link: no daemon call per request;
      3. logs each activation (start, end, peak queue, what triggered it) to activations.jsonl and emails the owner through Postmark, at
         most once a day.
  * Fail-safe: the daemon touches /run/np-waitroom/beat every second; scripts/waitroom_watchdog.sh (cron, every minute) removes the flag if
    the beat is stale, so a dead daemon can never leave the site closed. systemd also clears the flag on start and stop.

Run:  python -m scripts.waitroom serve      (systemd unit np-waitroom.service)
      python -m scripts.waitroom report     (activations so far)
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import socket
import statistics
import sys
import threading
import time
import urllib.parse
from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def _f(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


CFG = {
    # Open when ANY of these holds for `samples_on` samples in a row (one sample every `interval` seconds, so about 9 seconds).
    "cpu_on": _f("NP_WR_CPU_ON", 88),          # percent of all CPUs busy (mean of the last 3 samples)
    "mem_on": _f("NP_WR_MEM_ON", 90),          # percent of memory in use (total minus available)
    "db_on": _f("NP_WR_DB_ON", 88),            # percent of the database's allowed connections in use
    "lat_on": _f("NP_WR_LAT_ON", 3.0),         # seconds: median page time seen by a probe of the app (normal is 0.2 to 0.5)
    # Close when ALL of these hold for `calm_secs` and nobody is waiting.
    "cpu_off": _f("NP_WR_CPU_OFF", 70),
    "mem_off": _f("NP_WR_MEM_OFF", 80),
    "db_off": _f("NP_WR_DB_OFF", 70),
    "lat_off": _f("NP_WR_LAT_OFF", 1.5),
    "samples_on": int(_f("NP_WR_SAMPLES_ON", 3)),
    "calm_secs": _f("NP_WR_CALM_SECS", 60),
    "interval": _f("NP_WR_INTERVAL", 3),
    # Admissions per second while open: the reserved minimum when the box is at or over its limits, more when there is headroom.
    "min_rate": _f("NP_WR_MIN_RATE", 2),
    "mid_rate": _f("NP_WR_MID_RATE", 8),
    "fast_rate": _f("NP_WR_FAST_RATE", 25),
    "pass_secs": int(_f("NP_WR_PASS_SECS", 1800)),     # an admitted visitor browses for 30 minutes
    "ghost_secs": _f("NP_WR_GHOST_SECS", 45),          # a ticket not polled for this long has left: skipped, uses no capacity
    "often_week": int(_f("NP_WR_OFTEN_WEEK", 3)),      # the email says "often" from this many openings in 7 days
}

RUN_DIR = Path(os.environ.get("NP_WR_RUN_DIR", "/run/np-waitroom"))
STATE_DIR = Path(os.environ.get("NP_WR_STATE_DIR", "/var/lib/np-waitroom"))
SECRET_FILE = Path(os.environ.get("NP_WR_SECRET_FILE", "/etc/np-waitroom.secret"))
PORT = int(_f("NP_WR_PORT", 8090))
HOST = socket.gethostname()
SITE_HOST = os.environ.get("NP_WR_HOST") or urllib.parse.urlparse(os.environ.get("SITE_URL", "https://furp.org")).netloc or "furp.org"
APP_PORTS_RAW = os.environ.get("NP_WR_PORTS", "8000")
# 2026-12-17: never "/": the front page is a pre-rendered snapshot (app/homesnap.py), so timing it says nothing about the servers. Dynamic pages only.
PROBE_PATHS = [p for p in os.environ.get("NP_WR_PROBES", "/today,/boards,/person/suzanne-deal-booth-4308716").split(",") if p]
TICKET_COOKIE = "furp_wr"
PASS_COOKIE = "furp_in"


def app_ports(raw: str = APP_PORTS_RAW) -> list[int]:
    out: list[int] = []
    for part in raw.split(","):
        a, _, b = part.strip().partition("-")
        if a.isdigit():
            out.extend(range(int(a), int(b or a) + 1))
    return out or [8000]


# ---------------------------------------------------------------------------------------------------------------------------------
# Signed cookies

def sign(secret: str, text: str) -> str:
    return hmac.new(secret.encode(), text.encode(), hashlib.sha256).hexdigest()[:16]


def make_pass(secret: str, now: float, secs: int) -> str:
    """The furp_in cookie value nginx's secure_link checks: base64url(md5("<expires> <secret>")),<expires>."""
    exp = int(now) + secs
    digest = hashlib.md5(f"{exp} {secret}".encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode() + f",{exp}"


# ---------------------------------------------------------------------------------------------------------------------------------
# The room: pure logic, no I/O, so tests can drive it with a fake clock.

class Room:
    def __init__(self, cfg: dict, secret: str, clock=time.time):
        self.cfg = cfg
        self.secret = secret
        self.clock = clock
        self.lock = threading.RLock()
        self.active = False
        self.episode = 0                    # bumps at every opening: tickets of an earlier opening are void
        self.next_ticket = 0                # last ticket number issued
        self.admit_upto = 0                 # tickets up to this number are in (admitted or skipped)
        self.credit = 0.0
        self.last_admit = clock()
        self.seen: dict[int, float] = {}    # ticket -> last poll
        self.skipped: set[int] = set()      # tickets that left the line (not polled for ghost_secs)
        self.over_n = 0
        self.calm_since: float | None = None
        self.rate_hist: deque = deque(maxlen=120)    # (time, admitted so far) for the wait estimate
        self.admitted = 0
        self.joined = 0
        self.peak_queue = 0
        self.peak: dict = {}
        self.started: float | None = None
        self.trigger: list = []
        self.metrics: dict = {}
        self.dirty = False

    # -- what the load says
    def over(self, m: dict) -> list[str]:
        c = self.cfg
        out = []
        if m.get("cpu", 0) >= c["cpu_on"]:
            out.append(f"CPU {m['cpu']:.0f}% (limit {c['cpu_on']:.0f}%)")
        if m.get("mem", 0) >= c["mem_on"]:
            out.append(f"memory {m['mem']:.0f}% (limit {c['mem_on']:.0f}%)")
        if m.get("db", 0) >= c["db_on"]:
            out.append(f"database connections {m['db']:.0f}% (limit {c['db_on']:.0f}%)")
        if m.get("lat", 0) >= c["lat_on"]:
            out.append(f"page latency {m['lat']:.1f}s (limit {c['lat_on']:.1f}s)")
        return out

    def calm(self, m: dict) -> bool:
        c = self.cfg
        return (m.get("cpu", 0) < c["cpu_off"] and m.get("mem", 0) < c["mem_off"] and m.get("db", 0) < c["db_off"]
                and m.get("lat", 0) < c["lat_off"])

    def pressure(self, m: dict) -> float:
        """1.0 = at a limit that opens the room."""
        c = self.cfg
        return max(m.get("cpu", 0) / c["cpu_on"], m.get("mem", 0) / c["mem_on"], m.get("db", 0) / c["db_on"], m.get("lat", 0) / c["lat_on"])

    def waiting(self) -> int:
        return max(0, self.next_ticket - self.admit_upto)

    def observe(self, m: dict) -> list[str]:
        """One load sample. Returns "start" / "end" when the room opens or closes."""
        with self.lock:
            now = self.clock()
            self.metrics = dict(m)
            ev: list[str] = []
            if not self.active:
                over = self.over(m)
                self.over_n = self.over_n + 1 if over else 0
                if self.over_n >= self.cfg["samples_on"]:
                    self._start(now, over, m)
                    ev.append("start")
            else:
                for k, v in m.items():
                    if isinstance(v, (int, float)) and v > self.peak.get(k, 0):
                        self.peak[k] = v
                if self.calm(m) and self.waiting() == 0:
                    self.calm_since = self.calm_since or now
                    if now - self.calm_since >= self.cfg["calm_secs"]:
                        self._end()
                        ev.append("end")
                else:
                    self.calm_since = None
            return ev

    def _start(self, now: float, over: list[str], m: dict) -> None:
        self.active = True
        self.episode += 1
        self.started = now
        self.trigger = over
        self.peak = {k: v for k, v in m.items() if isinstance(v, (int, float))}
        self.peak_queue = 0
        self.admitted = 0
        self.joined = 0
        self.calm_since = None
        self.credit = 0.0
        self.last_admit = now
        self.rate_hist.clear()
        self.dirty = True

    def _end(self) -> None:
        self.active = False
        self.over_n = 0
        self.calm_since = None
        self.seen.clear()
        self.skipped.clear()
        self.admit_upto = self.next_ticket          # nobody is left waiting
        self.dirty = True

    # -- admissions
    def rate(self) -> float:
        p = self.pressure(self.metrics) if self.metrics else 1.0
        c = self.cfg
        return c["fast_rate"] if p < 0.8 else c["mid_rate"] if p < 1.0 else c["min_rate"]

    def tick(self) -> int:
        """Admit the next tickets in line, in number order, at the current rate. Returns how many were admitted."""
        with self.lock:
            now = self.clock()
            dt = max(0.0, now - self.last_admit)
            self.last_admit = now
            if not self.active:
                return 0
            self.credit += self.rate() * dt
            n_in = 0
            while self.admit_upto < self.next_ticket and self.credit >= 1:
                n = self.admit_upto + 1
                last = self.seen.pop(n, 0)
                self.admit_upto = n
                if now - last > self.cfg["ghost_secs"]:
                    self.skipped.add(n)             # they left: no capacity used
                else:
                    self.credit -= 1
                    self.admitted += 1
                    n_in += 1
            if self.admit_upto >= self.next_ticket:
                self.credit = min(self.credit, self.rate())       # no banking while nobody waits
            self.rate_hist.append((now, self.admitted))
            self.dirty = True
            return n_in

    def eta(self, pos: int) -> float:
        """Seconds until a visitor at `pos` is let in, from the admission rate of the last minute (or the configured rate)."""
        r = self.rate()
        if len(self.rate_hist) >= 2:
            (t0, a0), (t1, a1) = self.rate_hist[0], self.rate_hist[-1]
            if t1 - t0 >= 10 and a1 > a0:
                r = (a1 - a0) / (t1 - t0)
        return pos / max(r, 0.2)

    # -- visitors
    def _parse(self, token: str | None) -> int | None:
        if not token:
            return None
        parts = token.split(".")
        if len(parts) != 3 or not (parts[0].isdigit() and parts[1].isdigit()):
            return None
        ep, n, sig = int(parts[0]), int(parts[1]), parts[2]
        if ep != self.episode or not hmac.compare_digest(sig, sign(self.secret, f"{ep}.{n}")):
            return None
        if n in self.skipped:
            return None                             # left the line and came back: to the back
        return n

    def status(self, token: str | None) -> dict:
        """One poll from the waiting page. {"s": "go"} (the caller sets the pass cookie) or {"s": "wait", ...} with a ticket cookie to set."""
        with self.lock:
            now = self.clock()
            if not self.active:
                return {"s": "go", "clear": True}
            n = self._parse(token)
            fresh = None
            if n is None:
                self.next_ticket += 1
                n = self.next_ticket
                self.joined += 1
                fresh = f"{self.episode}.{n}.{sign(self.secret, f'{self.episode}.{n}')}"
                self.peak_queue = max(self.peak_queue, self.waiting())
                self.dirty = True
            if n <= self.admit_upto:
                return {"s": "go", "clear": True}
            self.seen[n] = now
            pos = n - self.admit_upto
            out = {"s": "wait", "pos": pos, "ahead": pos - 1, "eta": round(self.eta(pos)), "waiting": self.waiting()}
            if fresh:
                out["ticket"] = fresh
            return out

    def pass_cookie(self) -> str:
        return make_pass(self.secret, self.clock(), self.cfg["pass_secs"])

    def snapshot(self) -> dict:
        with self.lock:
            return {"active": self.active, "episode": self.episode, "waiting": self.waiting(), "admitted": self.admitted, "joined": self.joined,
                    "peak_queue": self.peak_queue, "metrics": self.metrics, "rate": self.rate() if self.active else None}

    def persist(self) -> dict:
        with self.lock:
            return {"next_ticket": self.next_ticket, "admit_upto": self.admit_upto, "episode": self.episode, "active": self.active,
                    "started": self.started, "trigger": self.trigger, "peak": self.peak, "peak_queue": self.peak_queue,
                    "admitted": self.admitted, "joined": self.joined}

    def restore(self, d: dict) -> None:
        with self.lock:
            self.next_ticket = int(d.get("next_ticket", 0))
            self.admit_upto = int(d.get("admit_upto", 0))
            self.episode = int(d.get("episode", 0))
            if d.get("active"):                     # restarted while open: stay open, the line is kept
                self.active = True
                self.started = d.get("started") or self.clock()
                self.trigger = d.get("trigger") or []
                self.peak = d.get("peak") or {}
                self.peak_queue = int(d.get("peak_queue", 0))
                self.admitted = int(d.get("admitted", 0))
                self.joined = int(d.get("joined", 0))
                now = self.clock()
                for n in range(self.admit_upto + 1, self.next_ticket + 1):
                    self.seen[n] = now              # everyone gets a fresh ghost clock after a restart


# ---------------------------------------------------------------------------------------------------------------------------------
# Measuring the box

class Sampler:
    def __init__(self):
        self._cpu_prev = self._read_cpu()
        self._cpu = deque(maxlen=3)
        self.lat = deque(maxlen=5)
        self.conn = None
        self.db_pct = 0.0
        self.db_err = ""

    @staticmethod
    def _read_cpu() -> tuple[int, int]:
        with open("/proc/stat") as fh:
            v = [int(x) for x in fh.readline().split()[1:]]
        idle = v[3] + (v[4] if len(v) > 4 else 0)
        return idle, sum(v)

    def cpu(self) -> float:
        idle, total = self._read_cpu()
        pi, pt = self._cpu_prev
        self._cpu_prev = (idle, total)
        if total > pt:
            self._cpu.append(100.0 * (1 - (idle - pi) / (total - pt)))
        return sum(self._cpu) / len(self._cpu) if self._cpu else 0.0

    @staticmethod
    def mem() -> float:
        info = {}
        with open("/proc/meminfo") as fh:
            for line in fh:
                k, _, rest = line.partition(":")
                info[k] = int(rest.split()[0])
        return 100.0 * (1 - info["MemAvailable"] / info["MemTotal"])

    def db(self) -> float:
        """Percent of the database's usable connections in use. A refusal for too many connections counts as 100."""
        try:
            import psycopg
            if self.conn is None or self.conn.closed:
                self.conn = psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=4, autocommit=True)
            row = self.conn.execute(
                "SELECT (SELECT count(*) FROM pg_stat_activity WHERE backend_type = 'client backend')::float,"
                " current_setting('max_connections')::float - current_setting('superuser_reserved_connections')::float").fetchone()
            self.db_pct = 100.0 * row[0] / max(row[1], 1)
            self.db_err = ""
        except Exception as e:  # noqa: BLE001
            self.conn = None
            self.db_err = str(e)[:120]
            if "too many" in self.db_err.lower() or "remaining connection slots" in self.db_err.lower():
                self.db_pct = 100.0
        return self.db_pct

    def latency(self) -> float:
        return statistics.median(self.lat) if self.lat else 0.0

    def sample(self) -> dict:
        return {"cpu": round(self.cpu(), 1), "mem": round(self.mem(), 1), "db": round(self.db(), 1), "lat": round(self.latency(), 2)}


def probe_loop(sampler: Sampler, stop: threading.Event) -> None:
    """Time real page renders straight from the app workers (not through nginx's cache), one request every few seconds, rotating ports and paths."""
    import http.client
    ports = app_ports()
    i = 0
    while not stop.is_set():
        port, path = ports[i % len(ports)], PROBE_PATHS[i % len(PROBE_PATHS)]
        i += 1
        t0 = time.time()
        try:
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=8)
            c.request("GET", path, headers={"Host": SITE_HOST, "User-Agent": "FURP waiting-room probe", "X-Forwarded-Proto": "https", "Accept": "text/html"})
            c.getresponse().read(4096)
            c.close()
            sampler.lat.append(time.time() - t0)
        except ConnectionRefusedError:
            pass                                        # that worker is restarting: not a load signal
        except Exception:  # noqa: BLE001 - a timeout is the signal
            sampler.lat.append(time.time() - t0)
        stop.wait(max(1.0, CFG["interval"] * 1.3))


# ---------------------------------------------------------------------------------------------------------------------------------
# Log and email

def log_event(rec: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(STATE_DIR / "activations.jsonl", "a") as fh:
        fh.write(json.dumps(rec) + "\n")


def read_log() -> list[dict]:
    p = STATE_DIR / "activations.jsonl"
    out = []
    if p.exists():
        for line in p.read_text().splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
    return out


def count_since(days: float, now: float | None = None) -> int:
    now = now or time.time()
    return sum(1 for r in read_log() if r.get("event") == "start" and r.get("t", 0) >= now - days * 86400)


def email_body(room: Room, m: dict) -> str:
    n7, n30, n1 = count_since(7), count_since(30), count_since(1)
    when = datetime.fromtimestamp(room.started or time.time()).astimezone().strftime("%Y-%m-%d %H:%M %Z")
    often = n7 >= CFG["often_week"]
    lines = [f"The FURP waiting room opened on {HOST} ({SITE_HOST}) at {when}.", "",
             "Trigger: " + "; ".join(room.trigger),
             f"Load now: CPU {m.get('cpu', 0):.0f}%, memory {m.get('mem', 0):.0f}%, database connections {m.get('db', 0):.0f}%, page time {m.get('lat', 0):.1f}s.", "",
             "New visitors see the waiting page and are let in first come, first served. Verified search crawlers and people already browsing are not held.",
             "", f"Openings: {n1} in the last 24 hours, {n7} in the last 7 days, {n30} in the last 30 days."]
    if often:
        lines += ["", f"THIS IS HAPPENING OFTEN ({n7} times in 7 days; it should be rare or never). The site needs more capacity or a heavy page needs fixing."]
    lines += ["", "End time and peak queue are in the log: python -m scripts.waitroom report (on the server), /var/lib/np-waitroom/activations.jsonl.",
              "This email is sent at most once a day."]
    return "\n".join(lines)


def maybe_email(room: Room, m: dict, st: dict) -> None:
    """Email the owner when the room opens, at most once a day. The box is overloaded at that moment, so the send gets a long timeout and
    is retried; the day is counted only once Postmark has accepted it."""
    if SITE_HOST not in ("furp.org", "www.furp.org") and not os.environ.get("NP_WR_EMAIL_TO"):
        return                                              # owner, 2026-12-17: the waiting-room email comes from production only
    today = datetime.now().astimezone().strftime("%Y-%m-%d")
    if st.get("last_email_day") == today or st.get("emailing") == today:
        return
    st["emailing"] = today
    n7 = count_since(7)
    body = email_body(room, m)
    try:
        from app import emergency
        emergency.text("waitroom", "site overloaded, visitors are in the waiting room. It reopens by itself when load drops.", hours=2)
    except Exception:  # noqa: BLE001 - the room matters more than the text
        pass

    def _send() -> None:
        try:
            from app import mailer
            from app.openrouter_gate import OWNER            # the owner's address, as the other owner mails use it
            tag = " (happening often)" if n7 >= CFG["often_week"] else ""
            payload = {"From": mailer.address("reports", "FURP"), "To": os.environ.get("NP_WR_EMAIL_TO") or OWNER,
                       "Subject": mailer.report_subject(f"waiting room opened on {SITE_HOST}{tag}"), "TextBody": body, "MessageStream": "outbound"}
            for attempt in range(1, 7):
                if mailer.send(payload, timeout=45):
                    st["last_email_day"] = today
                    print("waitroom: email sent", flush=True)
                    break
                print(f"waitroom: email attempt {attempt} failed", file=sys.stderr, flush=True)
                time.sleep(20)
        except Exception as e:  # noqa: BLE001
            print("waitroom: email failed:", e, file=sys.stderr, flush=True)
        finally:
            st.pop("emailing", None)
    threading.Thread(target=_send, daemon=True).start()


# ---------------------------------------------------------------------------------------------------------------------------------
# HTTP

def _cookie(header: str | None, name: str) -> str | None:
    for part in (header or "").split(";"):
        k, _, v = part.strip().partition("=")
        if k == name:
            return v
    return None


def _safe_next(u: str | None) -> str:
    return u if u and re.fullmatch(r"/(?!/)[^\s\\\x00-\x1f]*", u) else "/"


def make_handler(room: Room):
    class H(BaseHTTPRequestHandler):
        server_version = "np-waitroom"
        protocol_version = "HTTP/1.0"

        def log_message(self, *a):          # no per-request log: this is the busiest thing on the box when the room is open
            pass

        def _send(self, code: int, body: bytes, ctype: str, cookies: list[str] = (), extra: dict | None = None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for c in cookies:
                self.send_header("Set-Cookie", c)
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _cookies_for(self, st: dict) -> list[str]:
            out = []
            if st.get("ticket"):
                out.append(f"{TICKET_COOKIE}={st['ticket']}; Path=/; Max-Age=7200; Secure; HttpOnly; SameSite=Lax")
            if st["s"] == "go":
                out.append(f"{PASS_COOKIE}={room.pass_cookie()}; Path=/; Max-Age={room.cfg['pass_secs']}; Secure; HttpOnly; SameSite=Lax")
                if st.get("clear"):
                    out.append(f"{TICKET_COOKIE}=; Path=/; Max-Age=0; Secure; HttpOnly; SameSite=Lax")
            return out

        def do_GET(self):
            u = urllib.parse.urlparse(self.path)
            q = urllib.parse.parse_qs(u.query)
            token = _cookie(self.headers.get("Cookie"), TICKET_COOKIE)
            if u.path == "/_wr/status":
                st = room.status(token)
                self._send(200, json.dumps({k: v for k, v in st.items() if k not in ("ticket", "clear")}).encode(), "application/json", self._cookies_for(st))
            elif u.path == "/_wr/q":                                   # the no-JavaScript line: a page that reloads itself
                raw = u.query[2:] if u.query.startswith("u=") else ""        # everything after u= (the page's own ? and & are not encoded by nginx's ssi)
                nxt = _safe_next(urllib.parse.unquote(raw))
                st = room.status(token)
                if st["s"] == "go":
                    self._send(302, b"", "text/plain", self._cookies_for(st), {"Location": nxt})
                    return
                mins = max(1, round(st["eta"] / 60))
                page = ("<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\"><title>Please wait | furp.org</title>"
                        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\"><meta name=\"robots\" content=\"noindex\">"
                        "<link rel=\"stylesheet\" href=\"/static/style.css\"></head><body class=\"wide contained\">"
                        "<h1>All tables are taken</h1><p>Our servers are busy serving other people's public records right now. "
                        f"Grab a seat: you are number {st['pos']} in line, about {mins} minute{'s' if mins != 1 else ''} to go.</p>"
                        "<p>This page reloads itself every 10 seconds and seats you in the order you arrived.</p>"
                        "<footer><p class=\"fine-print\">FURP Inc., 4105 East Bill Mallory Blvd., Bloomington, IN 47401, EIN 43-3249194</p></footer></body></html>").encode()
                # a Refresh header reloads the page: no inline script or meta tag is needed under the site's content security policy
                self._send(200, page, "text/html; charset=utf-8", self._cookies_for(st), {"Refresh": "10"})
            elif u.path == "/_wr/health":
                self._send(200, json.dumps(room.snapshot()).encode(), "application/json")
            else:
                self._send(404, b"not found", "text/plain")

        do_HEAD = do_GET

    return H


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 2048
    allow_reuse_address = True


# ---------------------------------------------------------------------------------------------------------------------------------
# Main loop

def set_flag(on: bool) -> None:
    f = RUN_DIR / "on"
    if on:
        RUN_DIR.mkdir(parents=True, exist_ok=True)
        f.touch()
    else:
        try:
            f.unlink()
        except FileNotFoundError:
            pass


def load_state() -> dict:
    try:
        return json.loads((STATE_DIR / "state.json").read_text())
    except (OSError, ValueError):
        return {}


def save_state(room: Room, st: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    d = {**st, **room.persist()}
    tmp = STATE_DIR / "state.json.tmp"
    tmp.write_text(json.dumps(d))
    tmp.replace(STATE_DIR / "state.json")


def iso(t: float | None) -> str | None:
    return datetime.fromtimestamp(t).astimezone().isoformat(timespec="seconds") if t else None


def serve() -> None:
    secret = SECRET_FILE.read_text().strip()
    room = Room(CFG, secret)
    st = load_state()
    room.restore(st)
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    set_flag(room.active)
    sampler = Sampler()
    stop = threading.Event()
    threading.Thread(target=probe_loop, args=(sampler, stop), daemon=True).start()
    srv = Server(("127.0.0.1", PORT), make_handler(room))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print(f"waitroom: listening on 127.0.0.1:{PORT}, probing ports {app_ports()}, thresholds {CFG}", flush=True)
    last_sample = 0.0
    last_save = 0.0
    while not stop.is_set():
        now = time.time()
        (RUN_DIR / "beat").touch()
        room.tick()
        if now - last_sample >= CFG["interval"]:
            last_sample = now
            m = sampler.sample()
            for ev in room.observe(m):
                if ev == "start":
                    set_flag(True)
                    log_event({"event": "start", "t": room.started, "at": iso(room.started), "host": HOST, "trigger": room.trigger, "metrics": m})
                    print("waitroom: OPEN", room.trigger, m, flush=True)
                    maybe_email(room, m, st)
                else:
                    set_flag(False)
                    log_event({"event": "end", "t": now, "at": iso(now), "host": HOST, "started": iso(room.started),
                               "seconds": round(now - (room.started or now)), "trigger": room.trigger, "peak_queue": room.peak_queue,
                               "joined": room.joined, "admitted": room.admitted, "peak": room.peak})
                    print("waitroom: CLOSED after", round(now - (room.started or now)), "s, peak queue", room.peak_queue, flush=True)
                room.dirty = True
        if room.dirty and now - last_save >= 2:
            last_save = now
            room.dirty = False
            try:
                save_state(room, st)
            except OSError as e:
                print("waitroom: state not saved:", e, file=sys.stderr, flush=True)
        time.sleep(1.0 if not room.active else 0.5)


def report() -> None:
    recs = read_log()
    if not recs:
        print("The waiting room has never opened.")
        return
    for r in recs:
        if r["event"] == "start":
            print(f"OPENED {r['at']} on {r['host']}: {'; '.join(r['trigger'])}")
        else:
            print(f"CLOSED {r['at']} after {r['seconds']}s, peak queue {r['peak_queue']}, {r['joined']} joined, {r['admitted']} admitted")
    now = time.time()
    print(f"openings: {count_since(1, now)} in 24h, {count_since(7, now)} in 7 days, {count_since(30, now)} in 30 days")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "serve"
    if cmd == "serve":
        serve()
    elif cmd == "report":
        report()
    else:
        print(__doc__)
