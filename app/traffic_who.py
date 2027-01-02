"""Who sent the traffic (owner, 2026-12-26: "so I see who it was, not just that it happened"). For one day of the web server's log: the scrapers we
know by sight, then the networks (company or hosting provider) and single addresses that sent the most, and how much of it was refused.

Network names come from iptoasn.com (public domain), saved weekly by scripts/update_dc_ranges.py. Search engines, AI crawlers that give their name
and our own servers are left out: the report counts those in their own rows.
"""
from __future__ import annotations

import gzip
import ipaddress
import os
import re
from bisect import bisect_right
from collections import Counter
from pathlib import Path

# not app.config: the weekly list job runs on the system Python, which has only the standard library
ASN_FILE = Path(os.environ.get("NP_DATA_DIR", "/data")) / "geo" / "ip2asn.tsv.gz"
TENCENT = ("132203", "45090", "133478")
FLEET = re.compile(r"^Mozilla/5\.0 \(Windows NT 10\.0; Win64; x64\) AppleWebKit/537\.36 \(KHTML, like Gecko\) Chrome/1(?:[0-4]\d|5[0-4])\.0\.0\.0 Safari/537\.36$")
MAC = re.compile(r"Intel Mac OS X 10_15_7\) AppleWebKit/537\.36 \(KHTML, like Gecko\) Chrome/1(?:49|50)\.0\.0\.0 Safari/537\.36$|Mac OS X 10\.15; rv:151\.0\)")

BROWSER = re.compile(r"^Mozilla/5\.0 \((?:Macintosh|Windows|X11)")
CHECKED = "Fake browsers stopped by the browser check"       # np_check in deploy/nginx/np-limits.conf (2027-01-02)


class Networks:
    def __init__(self, text: str):
        self.rows: dict[int, tuple[list, list, list]] = {4: ([], [], []), 6: ([], [], [])}
        for line in text.splitlines():
            a, b, asn, _, name = line.split("\t", 4)
            if asn == "0":
                continue
            x = ipaddress.ip_address(a)
            s, e, n = self.rows[x.version]
            s.append(int(x)), e.append(int(ipaddress.ip_address(b))), n.append((asn, name))
        self.seen: dict[str, tuple[str, str]] = {}

    @classmethod
    def load(cls) -> "Networks":
        return cls(gzip.decompress(ASN_FILE.read_bytes()).decode() if ASN_FILE.exists() else "")

    def of(self, ip: str) -> tuple[str, str]:
        if ip not in self.seen:
            self.seen[ip] = self._find(ip)
        return self.seen[ip]

    def _find(self, ip: str) -> tuple[str, str]:
        try:
            x = ipaddress.ip_address(ip)
        except ValueError:
            return "", "unknown network"
        s, e, n = self.rows[x.version]
        i = bisect_right(s, int(x)) - 1
        return n[i] if i >= 0 and int(x) <= e[i] else ("", "unknown network")


def plain(name: str) -> str:
    """'TENCENT-NET-AP-CN - Tencent Building, Kejizhongyi Avenue' -> 'Tencent Building'"""
    return (name.split(" - ", 1)[1] if " - " in name else name).split(",")[0].strip()[:40]


class Who:
    def __init__(self, nets: Networks):
        self.nets, self.names = nets, {}
        self.groups, self.group_refused = Counter(), Counter()
        self.asn, self.asn_refused = Counter(), Counter()
        self.ips, self.ip_refused = Counter(), Counter()
        self.pages: dict[str, Counter] = {}

    def add(self, ip: str, request: str, status: str, ua: str) -> None:
        asn, name = self.nets.of(ip)
        self.names[asn] = name
        no = status in ("403", "429")
        self.asn[asn] += 1
        self.ips[ip] += 1
        self.asn_refused[asn] += no
        self.ip_refused[ip] += no
        group = ("Tencent Cloud scraper" if asn in TENCENT else "Fake Windows Chrome from home addresses" if FLEET.match(ua)
                 else "Mac scraper" if MAC.search(ua) else CHECKED if no and BROWSER.match(ua) else None)
        if group:
            self.groups[group] += 1
            self.group_refused[group] += no
            path = request.split(" ")[1] if " " in request else ""
            self.pages.setdefault(group, Counter())["/".join(path.split("?")[0].split("/")[:3])] += 1

    def line(self) -> str:
        """For the text: 'Who: Tencent Cloud scraper 1,900,000 (70% refused), ...': the scrapers that got 10,000 pages or more. One that is refused is
        in the emailed report, not in the text: the same line about a blocked scraper came every morning (owner, 2027-01-02)."""
        big = [(g, n) for g, n in self.groups.most_common(5) if n - self.group_refused[g] >= 10_000][:3]
        top = [(f"{plain(self.names[a])}", n) for a, n in self.asn.most_common(1)] if not big else []
        said = [f"{g} {n:,} ({round(100 * self.group_refused[g] / n)}% refused)" for g, n in big] or [f"{g} {n:,}" for g, n in top]
        return "Who: " + ", ".join(said) + "." if said else ""

    def text(self) -> str:
        out = ["WHO SENT IT (search engines, named AI crawlers and our own servers left out)", "Scrapers we know:"]
        for g, n in self.groups.most_common():
            pages = ", ".join(p for p, _ in self.pages[g].most_common(3))
            out.append(f"  {g:<42}{n:>11,}{round(100 * self.group_refused[g] / n):>5}% refused   mostly {pages}")
        if not self.groups:
            out.append("  none")
        out.append("Top networks:")
        out += [f"  {plain(self.names[a]):<42}{n:>11,}{round(100 * self.asn_refused[a] / n):>5}% refused   " + (f"AS{a}" if a else "")
                for a, n in self.asn.most_common(8)]
        out.append("Top addresses:")
        out += [f"  {ip:<42}{n:>11,}{round(100 * self.ip_refused[ip] / n):>5}% refused   {plain(self.nets.of(ip)[1])}"
                for ip, n in self.ips.most_common(8)]
        return "\n".join(x.rstrip() for x in out)


def save(texts: list[str]) -> None:
    """Called by scripts/update_dc_ranges.py with the lists it has just downloaded."""
    ASN_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = ASN_FILE.with_suffix(".tmp")
    tmp.write_bytes(gzip.compress("\n".join(t.strip("\n") for t in texts).encode()))
    os.chmod(tmp, 0o644)
    tmp.replace(ASN_FILE)
