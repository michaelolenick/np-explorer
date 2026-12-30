"""app/humans.py: what counts as a human beacon, the privacy of the stored hash, the bounded buffer, the rollup text."""
import json
from datetime import date

from app import humans


class H(dict):
    def get(self, k, d=None):
        return super().get(k.lower(), d)


UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15"
HDR = H({"cf-ipcountry": "us"})
SALT = b"s" * 32


import pytest


@pytest.fixture(autouse=True)
def _no_real_ga(monkeypatch):
    """A server .env holds the real GA4 secret: no test ever sends a hit."""
    monkeypatch.setattr(humans, "_ga_cfg", lambda: None)
    monkeypatch.setattr(humans, "_ensure_thread", lambda: None)      # nothing here may reach the real hv tables (the deploy runs tests with the prod .env)
    monkeypatch.setattr(humans, "_load_salt", lambda: None)
    monkeypatch.setattr(humans, "_ga_post", lambda *a, **k: (_ for _ in ()).throw(AssertionError("test sent a GA hit")))


def fresh(monkeypatch):
    monkeypatch.setattr(humans, "_salt", (humans.today(), SALT))
    for d in (humans._seen, humans._counts, humans._pv_ids, humans._rate):
        d.clear()


def beacon(**kw):
    d = {"i": "0123456789abcdef", "p": "/org/123?x=1", "r": "news.example.com", "a": "w", "t": 6000}
    d.update(kw)
    return d


def test_counts_a_real_beacon(monkeypatch):
    fresh(monkeypatch)
    assert humans.accept("8.8.8.8", UA, HDR, beacon())
    assert list(humans._seen.values()) == [1]
    keys = {(k, key) for (_, k, key) in humans._counts}
    assert keys == {("page", "/org/123"), ("country", "US"), ("ref", "news.example.com")}


def test_rejects_too_soon_no_interaction_bots_and_repeats(monkeypatch):
    fresh(monkeypatch)
    assert not humans.accept("8.8.8.8", UA, HDR, beacon(t=1200))                       # left before 3 seconds
    assert not humans.accept("8.8.8.8", UA, HDR, beacon(a="m", t=2000))
    assert not humans.accept("8.8.8.8", "curl/8.0", HDR, beacon(a="v"))
    assert not humans.accept("8.8.8.8", UA, HDR, beacon(a="x"))                        # no recognised interaction
    assert not humans.accept("8.8.8.8", UA, HDR, beacon(a=None))
    assert not humans.accept("8.8.8.8", "curl/8.0", HDR, beacon())                     # a script
    assert not humans.accept("8.8.8.8", UA + " HeadlessChrome/120", HDR, beacon())
    assert not humans.accept("127.0.0.1", UA, HDR, beacon())                           # our own
    assert not humans.accept("8.8.8.8", UA, HDR, beacon(p="nope"))
    assert not humans.accept("8.8.8.8", UA, HDR, beacon(i="zz"))
    assert humans.accept("8.8.8.8", UA, HDR, beacon())
    assert humans.accept("8.8.8.8", UA, HDR, beacon())                                 # the same page view twice: same verdict, counted once
    assert sum(humans._seen.values()) == 1


def test_unique_humans_by_hash_and_no_raw_ip(monkeypatch):
    fresh(monkeypatch)
    for i in range(3):
        humans.accept("8.8.8.8", UA, HDR, beacon(i=f"{i:016x}"))
    humans.accept("9.9.9.9", UA, HDR, beacon(i="f" * 16))
    assert len(humans._seen) == 2 and sum(humans._seen.values()) == 4
    blob = repr(humans._seen) + repr(humans._counts)
    assert "8.8.8.8" not in blob and "9.9.9.9" not in blob and "Safari" not in blob
    assert humans._hash(SALT, "8.8.8.8", UA) != humans._hash(b"t" * 32, "8.8.8.8", UA)   # a new day's salt gives a new hash


def test_rate_limit_and_bounded_buffer(monkeypatch):
    fresh(monkeypatch)
    ok = sum(humans.accept("8.8.8.8", UA, HDR, beacon(i=f"{i:016x}", p=f"/p{i}")) for i in range(300))
    assert ok == humans.PER_VISITOR_PER_MIN
    fresh(monkeypatch)
    monkeypatch.setattr(humans, "MAX_KEYS", 5)
    monkeypatch.setattr(humans, "PER_VISITOR_PER_MIN", 10 ** 6)
    for i in range(50):
        humans.accept(f"8.8.{i}.1", UA, HDR, beacon(i=f"{i:016x}", p=f"/p{i}"))
    assert len(humans._counts) <= 5


def test_referrer_and_country_cleaning():
    assert humans._referrer("") == "(direct)" and humans._referrer("-") == "(internal)"
    assert humans._referrer("www.furp.org") == "(internal)" and humans._referrer("WWW.Google.com") == "google.com"
    assert humans._referrer("bad host/x") == "(other)"
    assert humans._page("/a/b/?q=1#z") == "/a/b" and humans._page("a") is None and humans._page("/" + "x" * 200) is None


def test_beacon_endpoint_is_always_204_and_off_outside_prod(monkeypatch):
    monkeypatch.setattr(humans, "ENABLED", False)
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    app = FastAPI()
    app.include_router(humans.router)
    c = TestClient(app)
    assert not humans.ENABLED                                           # tests run as dev: nothing is collected
    assert c.post("/_m", content="not json").status_code == 204
    assert c.post("/_m", content='{"i":"abcdef0123456789","p":"/","a":"c","t":9000}').status_code == 204


def test_email_text_shape():
    class Conn:
        def execute(self, *a, **k):
            class R:
                def fetchall(s):
                    return [{"day": date(2026, 12, 17), "humans": 120, "pageviews": 300, "cf_likely_human": 5000, "cf_uniques": 900000,
                             "cf_requests": 8000000, "top_pages": [["/", 80], ["/org/1", 10]], "top_countries": [["US", 90]],
                             "top_referrers": [["(direct)", 70]]}]
            return R()
    s, body = humans.email_text(Conn())
    assert "120 verified human visitors" in s
    assert body.splitlines()[0].startswith("120 verified")               # summary on top
    assert "GA4 users: n/a" in body and "/admin#visitors" in body and "1. /  (80)" in body


def test_verdict_is_200_only_for_a_counted_visit(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    fresh(monkeypatch)
    monkeypatch.setattr(humans, "ENABLED", True)
    app = FastAPI()
    app.include_router(humans.router)
    c = TestClient(app, headers={"user-agent": UA}, client=("8.8.8.8", 5000))
    good = '{"i":"abcdef0123456789","p":"/","a":"c","t":9000}'
    assert c.post("/_m", content='{"i":"abcdef0123456789","p":"/","a":"c","t":900}').status_code == 204      # too early: no verdict yet
    assert c.post("/_m", content=good).status_code == 200
    assert c.post("/_m", content=good).status_code == 200                                                      # repeat: same verdict, one count
    assert sum(humans._seen.values()) == 1
    assert TestClient(app, headers={"user-agent": "curl/8"}, client=("8.8.4.4", 5000)).post("/_m", content=good).status_code == 204


def test_server_side_ga_hit_is_private_and_only_for_counted_visits(monkeypatch):
    fresh(monkeypatch)
    monkeypatch.setattr(humans, "_ga_cfg", lambda: ("G-TESTSTREAM", "sekret"))
    humans._ga_q.clear()
    monkeypatch.setattr(humans, "_ga_enqueue", lambda *a: humans._ga_q.append(humans._ga_event(*a)))
    assert not humans.accept("8.8.8.8", "curl/8", HDR, beacon())
    assert len(humans._ga_q) == 0                                                  # bots never reach GA4
    assert humans.accept("8.8.8.8", UA, HDR, beacon(T="Page title"))
    assert humans.accept("8.8.8.8", UA, HDR, beacon())                              # repeat of the same page view: no second hit
    assert len(humans._ga_q) == 1
    body = humans._ga_q[0]
    ev = body["events"][0]
    assert ev["name"] == "page_view" and ev["params"]["page_location"].endswith("/org/123")
    assert ev["params"]["engagement_time_msec"] == 6000 and body["user_location"] == {"country_id": "US"}
    blob = json.dumps(body)
    assert "8.8.8.8" not in blob and "Safari" not in blob and "sekret" not in blob
    assert body["client_id"] == humans._hash(SALT, "8.8.8.8", UA).hex()


def test_ga_failure_logs_no_secret(monkeypatch, caplog):
    import urllib.request
    def boom(*a, **k):
        raise OSError("https://x?api_secret=sekret")
    monkeypatch.setattr(urllib.request, "urlopen", boom)
    monkeypatch.undo()                                  # keep the real _ga_post for this test
    monkeypatch.setattr(urllib.request, "urlopen", boom)
    with caplog.at_level("WARNING"):
        assert humans._ga_post({"x": 1}, ("G-T", "sekret")) is False
    assert "sekret" not in caplog.text and "OSError" in caplog.text


def test_cookies_give_a_stable_client_id_and_a_sliding_session(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    fresh(monkeypatch)
    monkeypatch.setattr(humans, "ENABLED", True)
    sent = []
    monkeypatch.setattr(humans, "_ga_enqueue", lambda *a: sent.append(humans._ga_event(*a)))
    app = FastAPI()
    app.include_router(humans.router)
    c = TestClient(app, headers={"user-agent": UA}, client=("8.8.8.8", 5000), base_url="https://testserver")
    r = c.post("/_m", content='{"i":"abcdef0123456789","p":"/a","a":"c","t":9000,"T":"A page","R":"https://news.example.com/x"}')
    assert r.status_code == 200 and "_fc=" in r.headers["set-cookie"] and "_fs=" in r.headers["set-cookie"]
    assert "Max-Age=1800" in r.headers["set-cookie"] and "HttpOnly" in r.headers["set-cookie"]
    r = c.post("/_m", content='{"i":"abcdef0123456780","p":"/b","a":"c","t":9000}')
    assert len(sent) == 2 and sent[0]["client_id"] == sent[1]["client_id"] and len(sent[0]["client_id"]) == 24
    assert sent[0]["events"][0]["params"]["session_id"] == sent[1]["events"][0]["params"]["session_id"]
    p0 = sent[0]["events"][0]["params"]
    assert p0["page_title"] == "A page" and p0["page_referrer"] == "https://news.example.com/x" and p0["page_location"].endswith("/a")
    assert set(p0) == {"page_location", "page_title", "page_referrer", "engagement_time_msec", "session_id"} and len(sent[0]["events"]) == 1


def test_a_person_has_to_do_something(monkeypatch):
    """Owner, 2026-12-30: 18,169 one-page visits from China passed "JavaScript ran, visible 3 seconds" on December 29."""
    from pathlib import Path
    fresh(monkeypatch)
    assert not humans.accept("8.8.8.8", UA, HDR, beacon(a="v", t=9000))                    # only visible
    assert not humans.accept("8.8.8.8", UA, HDR, beacon(a="s", t=9000))                    # a script can scroll
    assert all(humans.accept("8.8.8.8", UA, HDR, beacon(a=a, i=f"{n:016x}", t=3001)) for n, a in enumerate("mwtck"))
    js = (Path(__file__).resolve().parent.parent / "static" / "m.js").read_text()
    assert "wait = 3000" in js and "visibilityState" in js and "isTrusted" in js and 'a: "v"' not in js


def day(views, suspect=None):
    return {"countries": views, "top_countries": None, "suspect": suspect}


def test_a_country_at_ten_times_its_average_is_suspect():
    week = [day([["US", 400], ["CN", 40]]) for _ in range(7)]
    assert humans.spikes({"US": 900, "CN": 401}, week) == {"CN": 40.0}
    assert humans.spikes({"US": 900, "CN": 400, "FO": 99}, week) == {}                      # exactly ten times, and a handful from a small country
    assert humans.spikes({"FO": 100}, week) == {"FO": 0.0}
    assert humans.spikes({"CN": 9000}, []) == {}                                           # nothing to compare with


def test_a_flood_does_not_become_the_new_normal():
    flood = [day([["CN", 20000]], {"CN": {"humans": 1, "views": 20000, "usual": 40}}) for _ in range(9)]
    assert humans.spikes({"CN": 15000}, flood + [day([["CN", 40]])] * 7) == {"CN": 40.0}


def test_a_suspect_country_is_taken_out_and_said():
    class Conn:
        def execute(self, q, a=None):
            self.rows = ([{"key": "CN", "n": 20000}, {"key": "US", "n": 500}] if "kind = 'country'" in q else
                         [{"cc": "CN", "n": 18000}, {"cc": "US", "n": 450}, {"cc": None, "n": 2}] if "hv.seen" in q else [day([["US", 400], ["CN", 40]])] * 7)
            return self

        def fetchall(self):
            return self.rows
    t = humans.tally(Conn(), date(2026, 12, 29))
    assert (t["humans"], t["views"]) == (452, 500) and t["suspect"] == {"CN": {"humans": 18000, "views": 20000, "usual": 40.0}}
    assert humans.suspect_lines(t["suspect"]) == ["CN: 18,000 visitors, 20,000 page views, usually 40.0 a day"]
