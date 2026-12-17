#!/usr/bin/env python3
"""Load simulation for the waiting room (run ON the server being tested, e.g. dev):

    .venv/bin/python scripts/waitroom_simulate.py --host dev.furp.org --visitors 60 --burn 120

1. burns every CPU for --burn seconds (this is the "load": it pushes the box over the CPU limit, as a traffic flood would);
2. waits for the room to open (/_wr/health), then sends --visitors simulated browsers that arrive one after another (new ones keep arriving while the
   line drains), each: GET a page (expects the waiting page, status 503), poll /_wr/status every --poll seconds until "go", then GET the page with the pass
   cookie (expects 200);
3. also checks the exemptions (a click with Referer + furp_js, a POST, a JSON request) and that the admission order is first come, first served;
4. stops the burn and waits for the room to close.
Prints PASS/FAIL lines and exits non-zero on any failure. Talks to nginx on this server's private address, port 443, with the real host name (loopback is never held).
"""
import argparse
import http.client
import json
import multiprocessing as mp
import ssl
import sys
import threading
import time

import socket


def _own_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.connect(("8.8.8.8", 80))
    return s.getsockname()[0]


TARGET = _own_ip()        # not 127.0.0.1: nginx never holds loopback or our own public address (health checks, the page warm-up)
CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE


def burn(stop_at):
    while time.time() < stop_at:
        x = 0
        for i in range(200000):
            x += i * i


class Conn(http.client.HTTPSConnection):
    """HTTPS to the private address with the real host name as SNI."""
    sni = ""

    def connect(self):
        sock = socket.create_connection((self.host, self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.sni)


def req(host, path, method="GET", headers=None, body=None):
    c = Conn(TARGET, 443, timeout=30, context=CTX)
    c.sni = host
    h = {"Host": host, "Accept": "text/html"}
    h.update(headers or {})
    c.request(method, path, body=body, headers=h)
    r = c.getresponse()
    data = r.read()
    out = (r.status, dict((k.lower(), v) for k, v in r.getheaders()), data, r.msg.get_all("Set-Cookie") or [])
    c.close()
    return out


def cookie_val(sets, name):
    for s in sets:
        if s.startswith(name + "="):
            return s.split(";")[0][len(name) + 1:]
    return None


def health():
    c = http.client.HTTPConnection("127.0.0.1", 8090, timeout=5)
    c.request("GET", "/_wr/health")
    return json.loads(c.getresponse().read())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="dev.furp.org")
    ap.add_argument("--visitors", type=int, default=60)
    ap.add_argument("--burn", type=int, default=150)
    ap.add_argument("--poll", type=float, default=2.0)
    ap.add_argument("--path", default="/about")
    a = ap.parse_args()
    fails = []

    def check(ok, what):
        print(("PASS " if ok else "FAIL ") + what, flush=True)
        if not ok:
            fails.append(what)

    check(not health()["active"], "room is closed before the load")
    st, hd, body, _ = req(a.host, a.path)
    check(st == 200, f"a normal visit is served while closed (status {st})")

    stop_at = time.time() + a.burn
    procs = [mp.Process(target=burn, args=(stop_at,)) for _ in range(mp.cpu_count())]
    [p.start() for p in procs]
    print(f"burning {len(procs)} CPUs for {a.burn}s", flush=True)
    t0 = time.time()
    while not health()["active"] and time.time() - t0 < 90:
        time.sleep(1)
    check(health()["active"], f"room opened under load after {time.time() - t0:.0f}s ({health()['metrics']})")

    st, hd, body, _ = req(a.host, a.path)
    check(st == 503 and b"All tables are taken" in body, f"a new visitor gets the waiting page (status {st})")
    check(hd.get("cache-control") == "no-store" and hd.get("retry-after") == "10", "waiting page is no-store with Retry-After")
    check(b"/_wr/q?u=/about" in body, "no-JavaScript link carries the visitor's own URL")
    st, hd, body, _ = req(a.host, a.path, headers={"Referer": f"https://{a.host}/", "Cookie": "furp_js=1"})
    check(st == 200, f"someone already browsing (click from our own page) is not held (status {st})")
    st, hd, body, _ = req(a.host, "/api/v1/xlinks", headers={"Accept": "application/json"})
    check(st != 503, f"a JSON/API request is not held (status {st})")
    st, hd, body, _ = req(a.host, "/contact", method="POST", body="x=1", headers={"Content-Type": "application/x-www-form-urlencoded"})
    check(st != 503, f"a POST is not held (status {st})")
    st, hd, body, _ = req(a.host, "/static/style.css", headers={"Accept": "text/css,*/*"})
    check(st == 200, f"static files are served (status {st})")

    order = []
    lock = threading.Lock()
    results = {}

    def visitor(i):
        st, hd, body, sets = req(a.host, a.path)
        if st != 503:
            results[i] = ("not held", st)
            return
        ticket = None
        cookie = ""
        t_start = time.time()
        while time.time() - t_start < 300:
            s, h, b, sc = req(a.host, "/_wr/status", headers={"Cookie": cookie, "Accept": "application/json"})
            d = json.loads(b)
            if cookie_val(sc, "furp_wr"):
                ticket = cookie_val(sc, "furp_wr")
                cookie = f"furp_wr={ticket}"
            if d["s"] == "go":
                pass_c = cookie_val(sc, "furp_in")
                with lock:
                    order.append((i, time.time()))
                s2, _, _, _ = req(a.host, a.path, headers={"Cookie": f"furp_in={pass_c}"})
                results[i] = ("in", s2, ticket)
                return
            time.sleep(a.poll)
        results[i] = ("timeout", 0, ticket)

    threads = []
    for i in range(a.visitors):
        t = threading.Thread(target=visitor, args=(i,))
        t.start()
        threads.append(t)
        time.sleep(0.15)
    [t.join() for t in threads]
    done = [i for i, v in results.items() if v[0] == "in"]
    check(len(done) == a.visitors, f"all {a.visitors} visitors were seated ({len(done)} in, {[v for v in results.values() if v[0] != 'in'][:3]})")
    check(all(results[i][1] == 200 for i in done), "every seated visitor then got the real page with their pass cookie")
    tickets = {i: int(results[i][2].split(".")[1]) for i in done if results[i][2]}
    # A visitor learns it is in at its next poll, so two neighbours can be seen in either order within one poll interval; anything further apart is a real jump.
    when = {i: t for i, t in order}
    jumps = [(i, j) for i in tickets for j in tickets if tickets[i] < tickets[j] and when[i] > when[j] + a.poll * 1.5 + 0.5]
    check(not jumps, f"visitors were seated in ticket order, first come first served ({len(jumps)} later arrivals got in more than one poll ahead of an earlier one)")
    h = health()
    print("room:", h, flush=True)

    [p.join() for p in procs]
    print("load stopped; waiting for the room to close", flush=True)
    t0 = time.time()
    while health()["active"] and time.time() - t0 < 240:
        time.sleep(3)
    check(not health()["active"], f"room closed by itself after the load ended ({time.time() - t0:.0f}s)")
    st, hd, body, _ = req(a.host, a.path)
    check(st == 200, f"a new visitor is served normally again (status {st})")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
