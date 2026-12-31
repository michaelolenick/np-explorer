"""Signup forms: Cloudflare Turnstile, per-IP limits, and the nightly test's bypass (app/turnstile.py)."""
from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from app import db, reporters, turnstile
from app.main import app

client = TestClient(app, base_url="https://testserver")


def _form():
    from app import contact
    return {"email": "someone@example.org", "src": "home", "t": contact.issue_token(), "website": ""}


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    reporters.SIGNUP_LIMIT.hits.clear()
    reporters.SIGNUP_DAY_LIMIT.hits.clear()
    monkeypatch.setattr(reporters, "signup_result", lambda email, src: "ok")
    monkeypatch.setattr(reporters.is_bot_signup.__globals__["contact"], "token_age", lambda t, now=None: 60)


def test_widget_only_when_keys_exist(monkeypatch):
    monkeypatch.delenv("TURNSTILE_SITE_KEY", raising=False)
    assert "cf-turnstile" not in client.get("/get-ideas").text
    monkeypatch.setenv("TURNSTILE_SITE_KEY", "1x00000000000000000000BB")
    html = client.get("/get-ideas").text
    assert 'class="cf-turnstile"' in html and "/static/nav.js" in html
    assert "challenges.cloudflare.com/turnstile/v0/api.js" in open("static/nav.js").read()        # loaded when a signup form is touched (2026-12-31)


def test_every_signup_box_carries_the_widget(monkeypatch):
    monkeypatch.setenv("TURNSTILE_SITE_KEY", "1x00000000000000000000BB")
    for path in ("/about", "/boards", "/get-ideas"):
        assert 'class="cf-turnstile"' in client.get(path).text, path


def test_missing_or_bad_token_is_refused_when_enabled(monkeypatch):
    monkeypatch.setenv("TURNSTILE_SITE_KEY", "k")
    monkeypatch.setenv("TURNSTILE_SECRET", "s")
    class R:  # noqa: D401
        def json(self): return {"success": False}
    monkeypatch.setattr(httpx, "post", lambda *a, **k: R())
    r = client.post("/get-ideas", data=_form(), headers={"X-FURP-Signup": "1"})
    assert r.status_code == 400 and not r.json()["ok"]
    r = client.post("/get-ideas", data={**_form(), "cf-turnstile-response": "bad"}, headers={"X-FURP-Signup": "1"})
    assert r.status_code == 400


def test_good_token_passes(monkeypatch):
    monkeypatch.setenv("TURNSTILE_SITE_KEY", "k")
    monkeypatch.setenv("TURNSTILE_SECRET", "s")
    class R:
        def json(self): return {"success": True}
    monkeypatch.setattr(httpx, "post", lambda *a, **k: R())
    r = client.post("/get-ideas", data={**_form(), "cf-turnstile-response": "ok"}, headers={"X-FURP-Signup": "1"})
    assert r.status_code == 200 and r.json()["ok"]


def test_cloudflare_outage_does_not_turn_readers_away(monkeypatch):
    monkeypatch.setenv("TURNSTILE_SITE_KEY", "k")
    monkeypatch.setenv("TURNSTILE_SECRET", "s")
    def boom(*a, **k): raise httpx.ConnectError("down")
    monkeypatch.setattr(httpx, "post", boom)
    assert turnstile.verify("tok") is True


def test_ip_limit_is_two_an_hour(monkeypatch):
    monkeypatch.delenv("TURNSTILE_SECRET", raising=False)
    codes = [client.post("/get-ideas", data=_form(), headers={"X-FURP-Signup": "1"}).status_code for _ in range(3)]
    assert codes == [200, 200, 429]


def test_e2e_bypass_skips_turnstile_and_limit(monkeypatch):
    monkeypatch.setenv("POSTMARK_SERVER_TOKEN", "pm-test")
    monkeypatch.setenv("TURNSTILE_SITE_KEY", "k")
    monkeypatch.setenv("TURNSTILE_SECRET", "s")
    h = {"X-FURP-Signup": "1", "X-FURP-E2E": turnstile.e2e_key()}
    assert all(client.post("/get-ideas", data=_form(), headers=h).status_code == 200 for _ in range(5))
    assert client.post("/get-ideas", data=_form(), headers={"X-FURP-Signup": "1", "X-FURP-E2E": "guess"}).status_code == 400


def test_csp_allows_cloudflare():
    for f in ("deploy/nginx/furp.org", "deploy/nginx/dev.furp.org"):
        s = open(f).read()
        assert "script-src 'self' https://*.googletagmanager.com https://challenges.cloudflare.com" in s
        assert "frame-src https://challenges.cloudflare.com" in s
