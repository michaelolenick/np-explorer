"""IP -> ASN lookup (iptoasn.com, public domain) and the data-center test (owner, 2026-12-09, bot traffic)."""
from __future__ import annotations

import bisect
import gzip
import ipaddress
import re
from pathlib import Path

# AS-name keywords of hosting / cloud / VPS providers (not eyeball ISPs). Matched case-insensitively against the AS description.
DC_WORDS = (
    r"amazon|aws|google|microsoft|azure|hetzner|ovh|digitalocean|alibaba|aliyun|tencent|linode|vultr|choopa|oracle|contabo|"
    r"leaseweb|scaleway|online\.net|m247|datacamp|cdn77|psychz|colocrossing|quadranet|frantech|buyvm|hostinger|ionos|upcloud|rackspace|"
    r"softlayer|ibm cloud|huawei|baidu|ucloud|kamatera|hostwinds|serverius|worldstream|netcup|strato|interserver|liquid web|"
    r"cloudsigma|equinix|zenlayer|dedibox|hosting|datacenter|data center|\bvps\b|cloud|dedicated|gigenet|selectel|aeza|"
    r"stark industries|alexhost|ddos-guard|tzulo|reliablesite|clouvider|sharktech|virmach|ramnode|webnx|nocix|datapacket|"
    r"flokinet|bluevps|g-core|gcore|cherry servers|time4vps|hostkey|bytedance|web2objects|webhost|colocation"
)
DC_RX = re.compile(DC_WORDS, re.I)
# Not hosting even though the name matches a word above (eyeball networks / platforms people browse from)
NOT_DC_RX = re.compile(r"cloudflare|fastly|akamai|google fiber|comcast|verizon|at&t|spectrum|charter|cox |centurylink|frontier|t-mobile|vodafone|telekom|orange|"
                       r"british telecom|virgin media|sky |bt-|swisscom|telefonica|proximus|kpn|ziggo|telia|telenor|rogers|bell canada|shaw|"
                       r"optimum|altice|windstream|mediacom|suddenlink|cableone|wideopenwest|rcn|starry|ucla|university|college|school|"
                       r"state of|department|government|hospital", re.I)


def is_dc_name(name: str) -> bool:
    return bool(DC_RX.search(name)) and not NOT_DC_RX.search(name)


class AsnDb:
    def __init__(self, v4: Path, v6: Path):
        self.rows4, self.rows6 = [], []
        for path, rows, fam in ((v4, self.rows4, 4), (v6, self.rows6, 6)):
            with gzip.open(path, "rt") as f:
                for line in f:
                    a, b, asn, cc, name = line.rstrip("\n").split("\t", 4)
                    if asn == "0":
                        continue
                    rows.append((int(ipaddress.ip_address(a)), int(ipaddress.ip_address(b)), int(asn), cc, name))
            rows.sort()
        self.s4 = [r[0] for r in self.rows4]
        self.s6 = [r[0] for r in self.rows6]

    def lookup(self, ip: str):
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            return None
        rows, starts = (self.rows4, self.s4) if a.version == 4 else (self.rows6, self.s6)
        n = int(a)
        i = bisect.bisect_right(starts, n) - 1
        if i >= 0 and rows[i][0] <= n <= rows[i][1]:
            return rows[i][2:]          # (asn, cc, name)
        return None
