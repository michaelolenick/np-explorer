"""The Mac Chrome 149 scraper block (owner, 2026-12-24): that exact browser, no Referer, no cookie, from its blocks only."""
import pathlib
import re

CONF = pathlib.Path(__file__).resolve().parents[1] / "deploy/nginx"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/149.0.0.0 Safari/537.36"


def test_the_block_is_one_exact_combination():
    limits = (CONF / "np-limits.conf").read_text()
    body = limits[limits.index('$cookie_furp_js|$http_user_agent" $np_mac149 {'):].split("\n}", 1)[0]
    (rule,) = re.findall(r'"~(.+?)" 1;', body)                       # network, open path, referer, cookie, browser
    assert re.search(rule, f"1|0|||{UA}")
    for other in (f"0|0|||{UA}", f"1|1|||{UA}", f"1|0|https://furp.org/||{UA}", f"1|0||1|{UA}", f"1|0|||{UA.replace('149', '150')}", f"1|0|||{UA} Edg/149"):
        assert not re.search(rule, other), other
    assert "if ($np_mac149) { return 403; }" in (CONF / "furp.org").read_text()
    assert "np_mac149" not in (CONF / "mcp.furp.org").read_text()
