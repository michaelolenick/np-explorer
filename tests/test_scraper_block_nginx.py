"""The Mac Chrome 149 scraper block (owner, 2026-12-24): that exact browser, no Referer, no cookie, from its blocks only."""
import pathlib

CONF = pathlib.Path(__file__).resolve().parents[1] / "deploy/nginx"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/149.0.0.0 Safari/537.36"


def test_the_block_is_one_exact_combination():
    limits = (CONF / "np-limits.conf").read_text()
    body = limits[limits.index('$cookie_furp_js|$http_user_agent" $np_mac149 {'):].split("\n}", 1)[0]
    assert [line.strip() for line in body.splitlines()[1:]] == ["default 0;", f'"1|0|||{UA}" 1;']      # network, open path, referer, cookie, browser
    assert "if ($np_mac149) { return 403; }" in (CONF / "furp.org").read_text()
    assert "np_mac149" not in (CONF / "mcp.furp.org").read_text()
