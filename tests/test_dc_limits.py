"""Owner, 2026-12-09: data-center traffic is limited on HTML pages; verified search engines, our servers and eyeball ISPs are not."""
import io
import gzip
from pathlib import Path

from app.asn import is_dc_name

ROOT = Path(__file__).resolve().parent.parent


def test_hosting_networks_are_data_centers_and_isps_are_not():
    for n in ("AMAZON-02 - Amazon.com, Inc.", "GOOGLE-CLOUD-PLATFORM - Google LLC", "HETZNER-AS", "OVH SAS", "DIGITALOCEAN-ASN",
              "ALIBABA-CN-NET Alibaba (US)", "Tencent Building", "LEASEWEB-USA-CHI", "M247 Europe SRL"):
        assert is_dc_name(n), n
    for n in ("COMCAST-7922 - Comcast Cable", "Google Fiber Inc.", "TTNet Turk Telekomunikasyon", "CLOUDFLARENET - Cloudflare, Inc.",
              "AKAMAI-ASN1", "ATT-INTERNET4 - AT&T Enterprises", "SPACEX-STARLINK", "Claro NXT Telecomunicacoes"):
        assert not is_dc_name(n), n


def test_range_file_generator():
    import importlib.util
    spec = importlib.util.spec_from_file_location("udr", ROOT / "scripts" / "update_dc_ranges.py")
    udr = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(udr)
    rows = [("10.0.0.0", "10.0.0.255", "16509", "US", "AMAZON-02 - Amazon.com, Inc."),
            ("10.0.1.0", "10.0.1.255", "16509", "US", "AMAZON-02 - Amazon.com, Inc."),
            ("20.0.0.0", "20.0.0.255", "7922", "US", "COMCAST-7922 - Comcast Cable")]
    text = "\n".join("\t".join(r) for r in rows)
    out, n, asns = udr.build([text])
    assert "10.0.0.0/23 asn16509;" in out and "asn7922" not in out and n == 1 and asns == 1
    assert "20.168.8.141/32 own;" in out and "20.25.183.168/32 own;" in out


def test_nginx_wiring():
    site = (ROOT / "deploy/nginx/furp.org").read_text()
    lim = (ROOT / "deploy/nginx/np-limits.conf").read_text()
    assert site.count("zone=np_dc_ip") == 5 and site.count("zone=np_dc_asn") == 5     # person/org, dataset pages, search, the front page snapshot, everything else
    assert "limit_req_zone $np_crawl_key zone=np_crawl:1m rate=60r/m;" in lim
    assert "rate=10r/m" in lim and "(?!own$)" in lim and "$np_known_bot|$np_dc_asn" in lim      # verified crawlers and our servers skip it
    assert "location = /static/ga.js" in site and "np-dc-limited.log" in site
    assert "np-dc-ignore-429" in (ROOT / "deploy/fail2ban/jail.d/np-explorer.conf").read_text()
