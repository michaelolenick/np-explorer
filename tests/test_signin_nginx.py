"""Sign-in works in a brand-new browser (2026-12-23: nginx answered "Sign in with Google" with a 404 when the furp_js cookie was missing)."""
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[1]


OPEN = ("/oauth/authorize", "/oauth/google", "/oauth/password", "/oauth/signup", "/oauth/reset", "/oauth/verify", "/oauth/consent", "/oauth/join",
        "/auth/google", "/auth/google/callback", "/auth/magic", "/login", "/login/email", "/logout", "/signup", "/account", "/mcp", "/register",
        "/token", "/revoke", "/for-ai", "/developers/claude", "/.well-known/oauth-protected-resource/mcp", "/robots.txt", "/sitemap.xml",
        "/sitemaps/person-1.xml.gz", "/llms.txt", "/stripe/webhook")


def _map(name):
    conf = (ROOT / "deploy/nginx/np-limits.conf").read_text()
    body = conf[conf.index(f" ${name} {{"):].split("\n}", 1)[0]
    return re.findall(r'^\s+"~(.+?)"\s+(\S+);', body, re.M)


def test_the_cookie_rules_never_apply_to_paths_that_work_without_a_browser():
    opened = [p for p, v in _map("np_open_path") if v == "1"]
    for path in OPEN:
        assert any(re.search(p, path) for p in opened), path
    for path in ("/person/x-1", "/org/x-1", "/search", "/oauthx", "/", "/accounting"):
        assert not any(re.search(p, path) for p in opened), path
    refused = [p for p, v in _map("np_selfref_nojs") if v == "1"]
    assert any(re.search(p, "00|https://furp.org/x|") for p in refused)                  # the bot rule still works elsewhere
    assert not any(re.search(p, "10|https://furp.org/x|") for p in refused)
    assert not any(re.search(p, "00|https://furp.org/x|1") for p in refused)
    cold = _map("np_cold_key")
    assert any(re.search(p, "1|0||") for p, _ in cold) and not any(re.search(p, "0|0||") for p, _ in cold)
    assert "selfref" not in (ROOT / "deploy/nginx/mcp.furp.org").read_text() and "np_cold" not in (ROOT / "deploy/nginx/mcp.furp.org").read_text()
    assert "oauth/" in (ROOT / "deploy/nginx/np-waitroom.conf").read_text()


def test_every_page_sets_the_cookie():
    assert "furp_js=1" in (ROOT / "static/nav.js").read_text()
    assert "/static/nav.js" in (ROOT / "templates/base.html").read_text()
