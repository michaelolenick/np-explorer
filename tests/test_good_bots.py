"""Verified good bots get through the bot filter, by published address only (owner, 2026-12-31, Google Ad Grants)."""
import importlib.util
import re
from pathlib import Path

from fastapi.testclient import TestClient

from app import config, main

ROOT = Path(__file__).resolve().parent.parent
LIM = (ROOT / "deploy/nginx/np-limits.conf").read_text()


def block(start):
    return LIM[LIM.index(start):].split("\n}", 1)[0]


def uci():
    spec = importlib.util.spec_from_file_location("uci2", ROOT / "scripts/update_crawler_ips.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_verified_by_address_and_past_every_rule():
    geo = block("geo $np_goodbot {")
    assert "default 0;" in geo and "include /etc/nginx/np-goodbots.conf;" in geo
    for name in ("np_crawl_key", "np_scraper", "np_mac_old", "np_old_fleet", "np_selfref_nojs", "np_cold_key", "np_dc_asn_key"):
        assert re.search(r'map "[^"]*\$np_known_bot[^"]*" \$' + name + r" \{", LIM), name
    assert "map $np_known_bot $np_wr_c2" in (ROOT / "deploy/nginx/np-waitroom.conf").read_text()
    assert "/etc/nginx/np-goodbots.conf" in (ROOT / "scripts/nginx-apply.sh").read_text()


def test_a_name_alone_is_still_capped():
    rules = re.findall(r'"~\*(.+?)"\s+"', block('$np_crawl_key {'))
    assert len(rules) == 7
    ua = "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; ClaudeBot/1.0; +claudebot@anthropic.com)"
    assert any(re.search(r, "0|" + ua, re.I) for r in rules) and not any(re.search(r, "1|" + ua, re.I) for r in rules)
    selfref = re.search(r'"~(.+?)" 1;', block('$np_selfref_nojs {'))[1]
    assert re.search(selfref, "00|https://furp.org/|") and not re.search(selfref, "01|https://furp.org/|") and not re.search(selfref, "10|https://furp.org/|")


def test_the_lists(monkeypatch):
    m = uci()
    assert m.SOURCES["AdsBot"][0].endswith("/special-crawlers.json") and set(m.GOOD) == {"Anthropic", "Claude-Agent", "Google-fetchers", "OpenAI-GPTBot", "OpenAI-SearchBot", "OpenAI-agent",
                                                                                                      "PerplexityBot", "Perplexity-User", "Amazonbot"}
    assert not [u for u in m.GOOD.values() if u.endswith("user-triggered-fetchers.json")]
    monkeypatch.setattr(m, "ranges", lambda url, ua="": ["216.73.216.0/22"] if "claude" in url else ["74.125.209.160/27"])
    text, rc = m.good_list(None)
    assert "160.79.104.0/21 1;" in text and "153.61.208.0/20 1;" in text      # Anthropic's outbound network, where Claude opens pages as a plain Chrome
    assert rc == 0 and "216.73.216.0/22 1;" in text and "74.125.209.160/27 1;" in text

    def half(url, ua=""):
        if "claude" in url:
            raise OSError("down")
        return ["0.0.0.0/0"]
    monkeypatch.setattr(m, "ranges", half)
    kept, rc = m.good_list(text)
    assert rc == 1 and kept == text


def test_the_hosted_browser_list_is_toml(monkeypatch):
    m = uci()
    body = b'[[prefix_sets]]\nname = "a"\nipv4_prefixes = ["34.27.226.157", "153.61.208.64/26"]\nipv6_prefixes = []\n'
    monkeypatch.setattr(m.urllib.request, "urlopen", lambda *a, **k: __import__("io").BytesIO(body))
    assert m.ranges("https://claude.com/.well-known/sail") == ["34.27.226.157/32", "153.61.208.64/26"]


def test_the_amazon_list_is_inside_a_page(monkeypatch):
    m = uci()
    page = b'<html><p>{ "creationTime": "x", "prefixes": [ { "ipv4Prefix": "3.81.245.78" }, { "ipv4Prefix": "3.85.116.0/24" } ] }</p></html>'
    monkeypatch.setattr(m.urllib.request, "urlopen", lambda *a, **k: __import__("io").BytesIO(page))
    assert m.ranges(m.GOOD["Amazonbot"]) == ["3.81.245.78/32", "3.85.116.0/24"]


def test_the_address_is_in_every_footer():
    c = TestClient(main.app)
    assert config.ORG_ADDRESS == "FURP Inc., 4105 East Bill Mallory Blvd., Bloomington, IN 47401, EIN 43-3249194"
    for path in ("/", "/about", "/privacy", "/support", "/boards", "/donate", "/how-to-use", "/no-such-page"):
        assert config.ORG_ADDRESS in c.get(path).text.split("<footer", 1)[1], path
    assert "org_address" in (ROOT / "templates/get_ideas_sample.html").read_text() and "ORG_ADDRESS" in (ROOT / "scripts/render_static.py").read_text()


def test_no_ad_network():
    bad = re.compile(r"adsbygoogle|googlesyndication|doubleclick|adsense|taboola|outbrain|criteo", re.I)
    for f in [*(ROOT / "templates").rglob("*.html"), *(ROOT / "static").rglob("*.js")]:
        assert not bad.search(f.read_text(errors="replace")), f
