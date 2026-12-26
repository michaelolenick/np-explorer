#!/usr/bin/env python3
"""Write /etc/nginx/np-dc-ranges.conf: every IP range of the hosting / cloud / VPS networks (owner, 2026-12-09, bots).

Source: iptoasn.com (public domain IP-to-ASN data). A network counts as a data center when its AS name matches app/asn.py
(Amazon, Google, Microsoft, Hetzner, OVH, DigitalOcean, Alibaba, Tencent, Leaseweb, M247, ...); eyeball ISPs never do.
nginx (np-limits.conf) maps each range to "asn<N>": data-center requests that are not a verified search engine get the strict
HTML-page limits, no Google Analytics tag, and the ban for ignoring 429s. Our own servers are listed as "own" and never limited.
Weekly cron (deploy/cron/np-crawlers); reloads nginx only when the list changed and the config tests clean.
Usage: sudo python3 scripts/update_dc_ranges.py
"""
import gzip
import io
import ipaddress
import subprocess
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import traffic_who  # noqa: E402
from app.asn import is_dc_name  # noqa: E402

DEST = Path("/etc/nginx/np-dc-ranges.conf")
URLS = ("https://iptoasn.com/data/ip2asn-v4.tsv.gz", "https://iptoasn.com/data/ip2asn-v6.tsv.gz")
OWN = ("127.0.0.1/32", "::1/128", "20.168.8.141/32", "20.25.183.168/32")     # prod, dev: never limited
UA = "np-explorer/1.0 (+https://furp.org)"


def fetch(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=120) as r:
        return gzip.decompress(r.read()).decode()


def build(tsv_texts) -> tuple[str, int, int]:
    runs, asns = [], set()
    for text in tsv_texts:
        for line in text.splitlines():
            a, b, asn, cc, name = line.split("\t", 4)
            if asn != "0" and is_dc_name(name):
                runs.append((ipaddress.ip_address(a), ipaddress.ip_address(b), asn))
                asns.add(asn)
    runs.sort(key=lambda r: (r[0].version, int(r[0])))
    merged = []
    for a, b, asn in runs:                                  # join touching ranges of one network
        if merged and merged[-1][2] == asn and merged[-1][1].version == a.version and int(merged[-1][1]) + 1 == int(a):
            merged[-1] = (merged[-1][0], b, asn)
        else:
            merged.append((a, b, asn))
    out = ["# Written by scripts/update_dc_ranges.py; do not edit by hand. Data-center networks by AS (iptoasn.com), value asn<N>.",
           "# Our own servers are 'own': never limited."]
    out += [f"{o} own;" for o in OWN]
    n = 0
    for a, b, asn in merged:
        for net in ipaddress.summarize_address_range(a, b):
            out.append(f"{net} asn{asn};")
            n += 1
    return "\n".join(out) + "\n", n, len(asns)


def main() -> int:
    try:
        texts = [fetch(u) for u in URLS]
        new, n, asns = build(texts)
    except Exception as e:  # noqa: BLE001
        print(f"could not fetch/build: {e}; keeping {DEST}", file=sys.stderr)
        return 1
    if n < 1000:
        print(f"only {n} ranges: refusing to write", file=sys.stderr)
        return 1
    traffic_who.save(texts)                       # every network's name, for the morning report's "who sent it"
    old = DEST.read_text() if DEST.exists() else None
    if old == new:
        print(f"unchanged: {DEST}")
        return 0
    DEST.write_text(new)
    if subprocess.run(["nginx", "-t"], capture_output=True).returncode != 0:
        DEST.write_text(old or "")
        print("nginx -t failed with the new list; restored the old one", file=sys.stderr)
        return 1
    subprocess.run(["systemctl", "reload", "nginx"], check=True)
    print(f"wrote {DEST}: {n} ranges from {asns} networks; nginx reloaded")
    return 0


if __name__ == "__main__":
    sys.exit(main())
