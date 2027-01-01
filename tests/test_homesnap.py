"""The front page snapshot (app/homesnap.py): served without a render, rebuilt atomically, a failed rebuild keeps the last good page."""
import json
import os

import pytest
from starlette.testclient import TestClient

from app import homesnap, main

PAGE = '<!doctype html><html><body><input name="q"><div class="cl-grid"><a href="/about">About</a></div></body></html>'


@pytest.fixture
def snap(tmp_path, monkeypatch):
    monkeypatch.setattr(homesnap, "DIR", tmp_path)
    monkeypatch.setattr(homesnap, "_mem", {"key": None, "body": None})
    monkeypatch.delenv("CLOUDFLARE_API_TOKEN", raising=False)
    monkeypatch.delenv("CLOUDFLARE_GLOBAL_API_KEY", raising=False)
    monkeypatch.setattr(homesnap, "purge_cloudflare", lambda: "stub")
    return tmp_path


def _build(monkeypatch, html):
    monkeypatch.setattr(homesnap, "render_html", lambda: html)
    return homesnap.rebuild(reason="test")


def test_build_writes_page_and_gzip_atomically(snap, monkeypatch):
    assert _build(monkeypatch, PAGE) == "built"
    assert (snap / "home.html").read_text() == PAGE
    import gzip
    assert gzip.decompress((snap / "home.html.gz").read_bytes()).decode() == PAGE
    assert not list(snap.glob("*.tmp"))
    assert _build(monkeypatch, PAGE) == "unchanged"


def test_failed_rebuild_keeps_last_good(snap, monkeypatch):
    _build(monkeypatch, PAGE)

    def boom():
        raise RuntimeError("database down")
    monkeypatch.setattr(homesnap, "render_html", boom)
    assert homesnap.rebuild() == "failed"
    assert (snap / "home.html").read_text() == PAGE
    assert "database down" in json.loads((snap / "home.json").read_text())["last_error"]


def test_incomplete_or_personal_pages_are_refused(snap, monkeypatch):
    _build(monkeypatch, PAGE)
    assert _build(monkeypatch, "<html>no grid</html>") == "failed"
    assert _build(monkeypatch, PAGE.replace("</body>", "Logged in as x@y.z</body>")) == "failed"
    assert (snap / "home.html").read_text() == PAGE


def test_due_reasons(snap, monkeypatch):
    assert homesnap.is_due() == "no snapshot"
    _build(monkeypatch, PAGE)
    assert homesnap.is_due() is None
    homesnap.mark_dirty()
    assert homesnap.is_due() == "marked dirty"
    _build(monkeypatch, PAGE + "<!--x-->")
    assert homesnap.is_due() is None
    m = json.loads((snap / "home.json").read_text())
    m["built_at"] -= 301
    (snap / "home.json").write_text(json.dumps(m))
    assert homesnap.is_due() == "5 minutes old"
    _build(monkeypatch, PAGE)
    m = json.loads((snap / "home.json").read_text())
    m["inputs"] = "changed"
    (snap / "home.json").write_text(json.dumps(m))
    assert homesnap.is_due() == "template, assets or day changed"


def test_route_serves_snapshot_only_to_plain_anonymous_visits(snap, monkeypatch):
    _build(monkeypatch, PAGE)
    c = TestClient(main.app)
    r = c.get("/")
    assert r.text == PAGE
    assert r.headers["cache-control"] == "public, max-age=60, s-maxage=300, stale-while-revalidate=600, stale-if-error=86400"
    assert "x-np-home-snapshot" not in r.headers and "set-cookie" not in r.headers
    # a session cookie or a query string never gets the shared file
    for kw in ({"cookies": {"furp_session": "x"}}, {"params": {"seen": "1"}}):
        r = c.get("/", **kw)
        assert r.text != PAGE
        assert r.headers["cache-control"] == "private, no-store"


def test_no_snapshot_falls_back_to_the_live_page(snap):
    r = TestClient(main.app).get("/")
    assert r.status_code == 200 and 'name="q"' in r.text and "cl-grid" in r.text


def test_real_render_has_the_whole_grid_and_nothing_personal(snap):
    html = homesnap.render_html()
    homesnap.validate(html, None)
    for link in ("/uk", "/boards", "/banks", "/politics", "/today", "/about", "https://donate.stripe.com/bJe8wR4I12NYcLHdL16sw00"):
        assert f'href="{link}"' in html
    assert "Log in" in html and "Logged in as" not in html


def test_purge_without_credentials_does_nothing(snap, monkeypatch):
    monkeypatch.undo()
    monkeypatch.setattr(homesnap, "DIR", snap)
    monkeypatch.setattr("app.config.SITE_URL", "https://furp.org")
    monkeypatch.delenv("CLOUDFLARE_API_TOKEN", raising=False)
    monkeypatch.delenv("CLOUDFLARE_GLOBAL_API_KEY", raising=False)
    monkeypatch.setattr(homesnap.urllib.request, "urlopen", lambda *a, **k: pytest.fail("no network without credentials"))
    assert homesnap.purge_cloudflare() == "no credentials"


def test_purge_sends_only_the_front_page(snap, monkeypatch):
    monkeypatch.undo()
    monkeypatch.setattr(homesnap, "DIR", snap)
    monkeypatch.setattr("app.config.SITE_URL", "https://furp.org")
    monkeypatch.setenv("CLOUDFLARE_GLOBAL_API_KEY", "k")
    monkeypatch.setenv("CLOUDFLARE_EMAIL", "a@b.c")
    monkeypatch.setenv("CLOUDFLARE_ZONE_ID", "zone1")
    calls = []

    class R:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return b'{"success": true}'

    def fake(req, timeout=0):
        calls.append((req.get_method(), req.full_url, req.data, dict(req.header_items())))
        return R()
    monkeypatch.setattr(homesnap.urllib.request, "urlopen", fake)
    assert homesnap.purge_cloudflare() == "purged"
    method, url, data, hdrs = calls[0]
    assert method == "POST" and url.endswith("/zones/zone1/purge_cache")
    assert json.loads(data) == {"files": ["https://furp.org/", "https://www.furp.org/"]}
    assert hdrs["X-auth-email"] == "a@b.c"


def test_purge_skips_the_dev_host(tmp_path, monkeypatch):
    monkeypatch.setattr(homesnap, "DIR", tmp_path)
    monkeypatch.setattr("app.config.SITE_URL", "https://dev.furp.org")
    assert homesnap.purge_cloudflare() == "not production"
