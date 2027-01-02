"""The browser check (owner, 2027-01-02): only a desktop browser that opens an inner page with no Referer and no cookie is asked."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LIM = (ROOT / "deploy/nginx/np-limits.conf").read_text()
MAC = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"


def asked(uri, ua=MAC, ref="", cookie="", method="GET", known=0, signed_in=0):
    def maps(name, value):
        body = re.search(r"map [^\n]* \$" + name + r" \{(.*?)\n\}", LIM, re.S)[1]
        return next((int(v) for p, v in re.findall(r'^\s+"~(.*)" (\d);$', body, re.M) if re.search(p, value)), 0)
    return maps("np_check", f"{maps('np_open_path', uri)}{maps('np_check_free', uri)}{signed_in}{known}|{method}|{ref}|{cookie}|{uri}|{ua}")


def test_the_scraper_is_asked():
    for uri in ("/person/a-1", "/filing/1", "/org/x-1", "/trials/NCT1", "/boards", "/search"):
        assert asked(uri), uri
    assert asked("/person/a-1", MAC.replace("136", "160") + " Edg/148.0.0.0")
    assert asked("/person/a-1", "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36")


def test_people_and_named_crawlers_are_not():
    p = "/person/a-1"
    assert not asked("/") and not asked(p, cookie="1") and not asked(p, ref="https://www.google.com/") and not asked(p, signed_in=1) and not asked(p, known=1)
    assert not asked(p, method="POST")
    for uri in ("/mcp", "/oauth/google", "/api/v1/search", "/static/check.js", "/_ok", "/unsubscribe", "/get-ideas/unsubscribe", "/donate", "/support", "/login",
                "/robots.txt", "/llms.txt", "/boards/x.csv", "/press/feed.json", "/for-ai", "/sitemaps/a.xml.gz"):
        assert not asked(uri), uri
    for ua in ("Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; ClaudeBot/1.0; +claudebot@anthropic.com)",
               "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko; compatible; ChatGPT-User/1.0)",
               "Mozilla/5.0 (Windows NT 10.0) Chrome/136 Claude-User/1.0", "Mozilla/5.0 (Macintosh) Facebot Twitterbot/1.0", "curl/8", "python-httpx/0.27",
               "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605 Mobile Safari/604"):
        assert not asked(p, ua), ua


def test_a_real_browser_passes_by_itself():
    conf = (ROOT / "deploy/nginx/furp.org").read_text()
    assert "if ($np_check) { return 598; }" in conf and "error_page 598 =403 @np_check;" in conf and "location = /_ok" in conf
    js = (ROOT / "static/check.js").read_text()
    assert "furp_js=1" in js and js.index("test(document.cookie)") < js.index("location.reload()")      # no endless loop without cookies
    assert '"check.html"' in (ROOT / "scripts/render_static.py").read_text() and "/_ok" in (ROOT / "templates/check.html").read_text()
