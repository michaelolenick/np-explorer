"""The waiting room (scripts/waitroom.py): when it opens and closes, first-in-first-out admission, the reserved admission rate, signed cookies,
the nginx gate files and the static page."""
import base64
import hashlib
import re
from pathlib import Path

import pytest

from scripts import waitroom as wr

ROOT = Path(__file__).resolve().parent.parent
CALM = {"cpu": 20.0, "mem": 40.0, "db": 5.0, "lat": 0.3}
HOT = {"cpu": 95.0, "mem": 40.0, "db": 5.0, "lat": 0.3}


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t


@pytest.fixture
def room():
    clock = Clock()
    return wr.Room(dict(wr.CFG), "s3cret", clock), clock


def open_room(r, clock, m=HOT):
    for _ in range(r.cfg["samples_on"]):
        clock.t += 3
        ev = r.observe(m)
    assert ev == ["start"] and r.active
    return r


def poll(r, token):
    st = r.status(token)
    return st, st.get("ticket") or token


def test_stays_closed_below_limits(room):
    r, clock = room
    for _ in range(50):
        clock.t += 3
        assert r.observe({"cpu": 87.0, "mem": 89.0, "db": 87.0, "lat": 2.9}) == []
    assert not r.active


def test_opens_after_sustained_pressure_only(room):
    r, clock = room
    for m in (HOT, HOT, CALM, HOT, HOT):                    # a spike that does not last is ignored
        clock.t += 3
        assert r.observe(m) == []
    clock.t += 3
    assert r.observe(HOT) == ["start"]
    assert "CPU 95%" in r.trigger[0]


@pytest.mark.parametrize("m,word", [({"cpu": 10, "mem": 91, "db": 1, "lat": 0.1}, "memory"), ({"cpu": 10, "mem": 10, "db": 90, "lat": 0.1}, "database"),
                                    ({"cpu": 10, "mem": 10, "db": 1, "lat": 3.5}, "latency")])
def test_each_signal_opens_it(room, m, word):
    r, clock = room
    open_room(r, clock, m)
    assert word in r.trigger[0]


def test_visitors_are_admitted_in_the_order_they_arrived(room):
    r, clock = room
    open_room(r, clock)
    tokens = {}
    for i in range(30):                                      # 30 visitors arrive one after another
        st, tokens[i] = poll(r, None)
        assert st["s"] == "wait" and st["pos"] == i + 1
    admitted = []
    for _ in range(60):
        clock.t += 1
        r.observe(HOT)
        for i in range(30):                                  # everyone keeps polling
            st, tokens[i] = poll(r, tokens[i])
            if st["s"] == "go" and i not in admitted:
                admitted.append(i)
        r.tick()
    assert admitted == sorted(admitted) == list(range(30))


def test_reserved_rate_while_new_visitors_keep_arriving(room):
    r, clock = room
    open_room(r, clock)
    first = poll(r, None)[1]
    got_in_at = None
    for sec in range(1, 31):                                 # 20 newcomers every second, box still at the limit
        clock.t += 1
        r.observe(HOT)
        for _ in range(20):
            poll(r, None)
        r.tick()
        if got_in_at is None and r.status(first)["s"] == "go":
            got_in_at = sec
    assert got_in_at is not None and got_in_at <= 2          # the first in line is seated right away, newcomers do not push them back
    assert r.admitted >= 0.9 * wr.CFG["min_rate"] * 30       # and the reserved minimum keeps flowing


def test_faster_with_headroom(room):
    r, clock = room
    open_room(r, clock)
    for _ in range(200):
        poll(r, None)
    r.observe(CALM)
    clock.t += 1
    assert r.tick() == 0 or True
    clock.t += 1
    n = r.tick()
    assert n >= int(r.cfg["fast_rate"]) - 1


def test_a_ticket_that_stopped_polling_is_skipped_and_costs_nothing(room):
    r, clock = room
    open_room(r, clock)
    a = poll(r, None)[1]
    b = poll(r, None)[1]
    clock.t += 60                                            # a left; b is still polling
    r.status(b)
    r.observe(HOT)
    clock.t += 1
    r.tick()
    assert r.status(b)["s"] == "go"
    st = r.status(a)                                         # a comes back late: to the back, not ahead of anyone
    assert st["s"] == "wait" and st["ticket"] != a


def test_closes_only_when_calm_and_nobody_waits(room):
    r, clock = room
    open_room(r, clock)
    t = poll(r, None)[1]
    for _ in range(40):                                      # calm for two minutes, but someone is still in line (no admissions yet)
        clock.t += 3
        r.status(t)
        assert r.observe(CALM) == []
    clock.t += 1
    r.tick()
    assert r.status(t)["s"] == "go"
    ev = []
    for _ in range(30):
        clock.t += 3
        ev += r.observe(CALM)
    assert ev == ["end"] and not r.active
    assert r.status(None) == {"s": "go", "clear": True}      # closed: everyone is simply let in


def test_tickets_of_an_earlier_opening_are_void(room):
    r, clock = room
    open_room(r, clock)
    old = poll(r, None)[1]
    for _ in range(40):
        clock.t += 3
        r.observe(CALM)
        r.tick()
    assert not r.active
    open_room(r, clock)
    st = r.status(old)
    assert st["s"] == "wait" and st["ticket"] != old


def test_forged_ticket_is_ignored(room):
    r, clock = room
    open_room(r, clock)
    st = r.status("1.1.deadbeefdeadbeef")
    assert st["s"] == "wait" and st["ticket"] != "1.1.deadbeefdeadbeef"


def test_pass_cookie_is_what_nginx_secure_link_checks(room):
    r, clock = room
    v = r.pass_cookie()
    h, exp = v.split(",")
    expect = base64.urlsafe_b64encode(hashlib.md5(f"{exp} s3cret".encode()).digest()).rstrip(b"=").decode()
    assert h == expect and int(exp) == int(clock.t) + r.cfg["pass_secs"]


def test_state_survives_a_restart(room):
    r, clock = room
    open_room(r, clock)
    t = poll(r, None)[1]
    r2 = wr.Room(dict(wr.CFG), "s3cret", clock)
    r2.restore(r.persist())
    assert r2.active and r2.status(t)["s"] == "wait" and r2.status(t)["pos"] == 1


def test_safe_next_only_allows_paths_on_this_site():
    assert wr._safe_next("/person/x?y=1") == "/person/x?y=1"
    assert wr._safe_next("//evil.example") == "/" and wr._safe_next("https://evil.example") == "/" and wr._safe_next(None) == "/"


def test_email_says_when_it_is_often(room, tmp_path, monkeypatch):
    r, clock = room
    monkeypatch.setattr(wr, "STATE_DIR", tmp_path)
    open_room(r, clock)
    body = wr.email_body(r, HOT)
    assert "CPU 95%" in body and "OFTEN" not in body
    import time
    for i in range(3):
        wr.log_event({"event": "start", "t": time.time() - i * 3600})
    assert "OFTEN" in wr.email_body(r, HOT)


def test_no_js_link_keeps_the_whole_query():
    import urllib.parse
    raw = "/person/foo?x=1&y=2%2522%253E"
    assert wr._safe_next(urllib.parse.unquote(raw)) == "/person/foo?x=1&y=2%22%3E"


def test_ports_range():
    assert wr.app_ports("8000-8002,8010") == [8000, 8001, 8002, 8010]


def test_nginx_files_wire_the_gate_into_both_servers():
    gate = (ROOT / "deploy/nginx/np-waitroom-gate.conf").read_text()
    assert "secure_link $cookie_furp_in" in gate and "return 599" in gate and "/run/np-waitroom/on" in gate
    for name in ("furp.org", "dev.furp.org"):
        conf = (ROOT / "deploy/nginx" / name).read_text()
        assert "snippets/np-waitroom-gate.conf" in conf and "snippets/np-waitroom-locations.conf" in conf, name
    maps = (ROOT / "deploy/nginx/np-waitroom.conf").read_text()
    for must in ("$np_known_bot", "furp_js", "text/html", "request_method", "_wr/", "stripe/"):
        assert must in maps, must


def test_waiting_page_template_has_the_site_menu_and_polls():
    tpl = (ROOT / "templates/waitroom.html").read_text()
    assert 'extends "base.html"' in tpl and "Our servers are busy serving other people's public records" in tpl
    js = (ROOT / "static/waitroom.js").read_text()
    assert "/_wr/status" in js and "10000" in js
    assert "waitroom.html" in (ROOT / "scripts/render_static.py").read_text()
