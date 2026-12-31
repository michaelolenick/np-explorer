"""ChatGPT opening a page for a person is let past the data-center limits by OpenAI's published addresses only (owner, 2026-12-27)."""
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def uci():
    spec = importlib.util.spec_from_file_location("uci", ROOT / "scripts" / "update_crawler_ips.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_only_the_published_addresses_count():
    lim = (ROOT / "deploy/nginx/np-limits.conf").read_text()
    geo = lim[lim.index("geo $np_openai {"):].split("}", 1)[0]
    assert "default 0;" in geo and "include /etc/nginx/np-openai.conf;" in geo
    assert 'map "$np_crawler$np_openai$np_goodbot" $np_known_bot {\n    "000"   0;\n    default 1;' in lim
    assert '"$np_known_bot|$np_dc_asn"' in lim and '"$np_open_path|$np_known_bot|$cookie_furp_js|$http_referer"' in lim
    # the ceiling and the search-engine rules still know only the search engines, and no rule trusts the name "ChatGPT"
    assert "map $np_crawler $np_ceiling_key" in lim and '"$np_crawler$np_bot_claim"' in lim
    assert not [ln for ln in lim.splitlines() if "chatgpt" in ln.lower() and not ln.startswith("#")]
    assert "/etc/nginx/np-openai.conf" in (ROOT / "scripts/nginx-apply.sh").read_text()


def test_the_list_and_its_guards(uci, monkeypatch):
    monkeypatch.setattr(uci, "ranges", lambda url, ua="": ["9.129.52.128/28", "9.129.52.128/28", "20.250.6.128/28"])
    text = uci.openai_list()
    assert text.count(" 1;") == 2 and "9.129.52.128/28 1;" in text
    for bad in ([], ["0.0.0.0/0"], ["9.0.0.0/8"]):
        monkeypatch.setattr(uci, "ranges", lambda url, ua="", bad=bad: bad)
        assert uci.openai_list() is None

    def down(url, ua=""):
        raise OSError("down")
    monkeypatch.setattr(uci, "ranges", down)
    assert uci.openai_list() is None


def test_a_list_nginx_refuses_is_put_back(uci, monkeypatch, tmp_path):
    dest = tmp_path / "np-openai.conf"
    dest.write_text("old")
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        return type("R", (), {"returncode": 1})()
    monkeypatch.setattr(uci.subprocess, "run", run)
    assert uci.install(dest, "new") == 1 and dest.read_text() == "old" and calls == [["nginx", "-t"]]
