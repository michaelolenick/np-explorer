#!/usr/bin/env python3
"""Warm the nginx page cache for the dataset pages (owner, 2026-12-16): fetch each index page and every page it links to, through the
local nginx with the X-Np-Warm header (bypass the cache, store the fresh copy). Run on PRODUCTION each morning (deploy/cron/np-warm).
Usage: python3 scripts/warm_pages.py [--rate 12]"""
import re
import socket
import ssl
import sys
import time
import urllib.parse
import urllib.request
from html import unescape

HUBS = ["/care", "/devices", "/orangebook", "/trials", "/nhtsa", "/water", "/spectrum", "/sbir", "/federal-contractors", "/federal-spending/subawards", "/boards/usasub-biggest-recipients", "/boards/usasub-nonprofit-recipients", "/boards/usasub-passthrough-primes", "/boards/usasub-agencies", "/banks", "/banks/failures", "/form5500", "/form5500/providers",
        "/boards/care-nh-largest-fines", "/boards/care-nh-most-citations", "/boards/care-companies-most-homes", "/boards/care-hospitals-readmissions",
        "/boards/devices-most-clearances", "/boards/devices-most-class1-recalls", "/boards/devices-most-recalled-types", "/boards/devices-longest-reviews", "/boards/orangebook-most-patents", "/boards/orangebook-longest-protection", "/boards/orangebook-companies-most-patents", "/boards/orangebook-companies-most-products", "/boards/trials-sponsors-most-studies", "/boards/trials-sponsors-missing-results", "/boards/trials-sponsors-most-terminated", "/boards/trials-largest", "/boards/nhtsa-manufacturers-most-recalls", "/boards/nhtsa-recalls-most-vehicles", "/boards/nhtsa-models-most-complaints", "/boards/nhtsa-models-most-deaths", "/boards/spectrum-most-licenses", "/boards/sbir-biggest-firms", "/boards/sbir-phase2-firms", "/boards/sbir-defense-firms", "/boards/sbir-recent-firms", "/boards/sbir-most-awards", "/boards/sam-biggest-registrants", "/boards/sam-8a-biggest", "/boards/sam-hubzone-biggest", "/boards/sam-woman-owned-biggest", "/boards/sam-veteran-biggest", "/boards/spectrum-most-land-mobile", "/boards/spectrum-most-microwave", "/boards/spectrum-newest-grants", "/boards/water-highest-pfoa", "/boards/water-highest-pfos", "/boards/water-most-pfas-compounds", "/boards/water-highest-total-pfas", "/boards/banks-largest", "/boards/banks-most-offices", "/boards/banks-most-profitable", "/boards/banks-costliest-failures",
        "/boards/f5500-biggest-plans", "/boards/f5500-admin-costs", "/boards/f5500-top-providers", "/boards/f5500-widest-providers"]
LINK = re.compile(r'href="(/(?:care|banks|form5500|devices|orangebook|trials|nhtsa|water|spectrum|sbir|federal-contractors)/[^"#?]+)"')
_gai = socket.getaddrinfo
socket.getaddrinfo = lambda h, *a, **k: _gai("127.0.0.1" if h == "furp.org" else h, *a, **k)   # furp.org -> this server's nginx (right SNI, no Cloudflare)
CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE


def fetch(path: str) -> str | None:
    req = urllib.request.Request("https://furp.org" + urllib.parse.quote(path, safe="/%:=&?"), headers={"X-Np-Warm": "1", "User-Agent": "furp-cache-warmer"})
    try:
        with urllib.request.urlopen(req, timeout=60, context=CTX) as r:
            return r.read().decode("utf-8", "replace")
    except Exception as e:  # noqa: BLE001
        print(f"warm: {path}: {e}", flush=True)
        return None


def main() -> None:
    rate = float(sys.argv[sys.argv.index("--rate") + 1]) if "--rate" in sys.argv else 12.0
    gap = 1.0 / rate
    seen, n = set(), 0
    for hub in HUBS:
        body = fetch(hub)
        seen.add(hub)
        n += 1
        if not body:
            continue
        for href in sorted({unescape(m) for m in LINK.findall(body)}):
            if href in seen:
                continue
            seen.add(href)
            fetch(href)
            n += 1
            time.sleep(gap)
    print(f"warm: {n} pages", flush=True)


if __name__ == "__main__":
    main()
