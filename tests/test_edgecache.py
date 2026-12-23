"""app/edgecache.py: Cache-Control for public and dynamic paths, passive cookies dropped from public pages."""
from starlette.applications import Starlette
from starlette.responses import HTMLResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from app.edgecache import EdgeCache


def _page(request):
    r = HTMLResponse("<p>hi</p>")
    if request.query_params.get("chat"):
        r.set_cookie("furp_chat", "x")
        r.set_cookie("ssv", "y")
    if request.query_params.get("nostore"):
        r.headers["Cache-Control"] = "no-store"
    if request.query_params.get("own"):
        r.set_cookie("furp_forder", "old")
    return r


def _client():
    paths = ["/org/x", "/admin", "/search", "/", "/login", "/space/a", "/api/v1/x", "/categories", "/oauth/authorize", "/token", "/sitemap.xml", "/static/a.css"]
    app = Starlette(routes=[Route(p, _page, methods=["GET", "POST"]) for p in paths])
    app.add_middleware(EdgeCache)
    return TestClient(app, follow_redirects=False)


def test_public_page_is_cacheable_and_cookieless():
    r = _client().get("/org/x?chat=1")
    assert r.headers["cache-control"] == "public, max-age=300, s-maxage=86400"
    assert "set-cookie" not in r.headers


def test_dynamic_paths_are_private():
    c = _client()
    for p in ("/admin", "/search", "/", "/login", "/space/a", "/api/v1/x", "/categories", "/oauth/authorize", "/token"):
        assert c.get(p).headers["cache-control"] == "private, no-store", p


def test_session_cookie_and_posts_are_private():
    c = _client()
    assert c.get("/org/x", headers={"cookie": "furp_session=abc"}).headers["cache-control"] == "private, no-store"
    assert c.post("/org/x").headers["cache-control"] == "private, no-store"


def test_own_cookie_makes_a_page_private_and_keeps_it():
    r = _client().get("/org/x?own=1&chat=1")
    assert r.headers["cache-control"] == "private, no-store"
    assert "furp_forder" in r.headers.get("set-cookie", "") and "furp_chat" in r.headers.get("set-cookie", "")


def test_other_cookies_do_not_make_a_page_private():
    r = _client().get("/org/x", headers={"cookie": "furp_js=1; ssv=abc"})
    assert r.headers["cache-control"].startswith("public")


def test_skipped_paths_are_untouched():
    c = _client()
    assert "cache-control" not in c.get("/sitemap.xml").headers and "cache-control" not in c.get("/static/a.css").headers


def test_a_page_that_says_no_store_is_never_stored():
    assert _client().get("/org/x?nostore=1").headers["cache-control"] == "no-store"
