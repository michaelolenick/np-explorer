"""The scraper block (owner, 2026-12-24 and 25): browsers from the scrapers' own rented address blocks, never anyone signed in or a named crawler."""
import ipaddress
import pathlib
import re

CONF = pathlib.Path(__file__).resolve().parents[1] / "deploy/nginx"
MAC = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36"
FIREFOX = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:151.0) Gecko/20100101 Firefox/151.0"


def refused(net, ua, open_path=0, signed_in=0, crawler=0, js=""):
    limits = (CONF / "np-limits.conf").read_text()
    body = limits[limits.index("$http_user_agent\" $np_scraper {"):].split("\n}", 1)[0]
    rules = re.findall(r'"~(.+?)" 1;', body)
    assert len(rules) == 2
    return any(re.search(r, f"{net}|{open_path}|{signed_in}|{crawler}|{js}|{ua}") for r in rules)


def test_only_the_scrapers_blocks():
    for ua in (MAC, FIREFOX, MAC.replace("150", "149")):
        assert refused("mac", ua) and refused("tc", ua) and not refused("", ua)
    assert not refused("mac", MAC, js="1") and refused("tc", MAC, js="1")
    for net in ("mac", "tc"):
        assert not refused(net, MAC, open_path=1) and not refused(net, MAC, signed_in=1) and not refused(net, MAC, crawler=1)
        assert not refused(net, "Mozilla/5.0 (compatible; bingbot/2.0; +http://www.bing.com/bingbot.htm)")
    assert "if ($np_scraper) { return 403; }" in (CONF / "furp.org").read_text()
    assert "np_scraper" not in (CONF / "mcp.furp.org").read_text()


def test_the_list_is_small_blocks_and_installed():
    nets = re.findall(r"^(\S+/\d+) (mac|tc);$", (CONF / "np-scraper-nets.conf").read_text(), re.M)
    assert len(nets) > 100 and all(ipaddress.ip_network(n).prefixlen >= 18 for n, _ in nets)
    assert "np-scraper-nets.conf:/etc/nginx/np-scraper-nets.conf" in pathlib.Path("scripts/nginx-apply.sh").read_text()
