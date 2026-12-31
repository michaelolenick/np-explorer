#!/usr/bin/env python3
"""Write /etc/nginx/np-crawlers.conf: the verified search-engine crawler addresses.

Sources (owner, 2026-12-11; verify by address, never by user agent):
  Googlebot   developers.google.com/static/search/apis/ipranges/googlebot.json
  AdsBot      developers.google.com/static/crawling/ipranges/special-crawlers.json (AdsBot-Google and Google's other special-case crawlers)
  Bingbot     bing.com/toolbox/bingbot.json
  DuckDuckBot duckduckgo.com/duckduckbot.json, plus addresses seen in np-bots.log whose reverse DNS is *.duckduckgo.com and forwards back
  Applebot    search.developer.apple.com/applebot.json, plus seen addresses whose reverse DNS is *.applebot.apple.com and forwards back

nginx's np-limits.conf includes the file in a geo block ($np_crawler): those addresses skip every rate limit; a request that only CLAIMS
to be a search bot (user agent) from any other address is treated as a scraper (np_fakebot zone). Run as root daily by /etc/cron.d/np-crawlers;
reloads nginx only when the list changed and the config tests clean. Standard library only.

It also writes /etc/nginx/np-openai.conf ($np_openai): the addresses OpenAI publishes for ChatGPT-User, a person's ChatGPT opening a page (owner,
2026-12-27), and /etc/nginx/np-goodbots.conf ($np_goodbot): Anthropic's crawlers and Google's own page fetchers, PageSpeed among them (owner,
2026-12-31). The lists are independent: a source that is down leaves its own addresses as they were.

Usage: sudo python3 scripts/update_crawler_ips.py
"""

import ipaddress
import json
import re
import socket
import subprocess
import sys
import tomllib
import urllib.request
from pathlib import Path

SOURCES = {   # name: (url, required)
    "Googlebot": ("https://developers.google.com/static/search/apis/ipranges/googlebot.json", True),
    "AdsBot": ("https://developers.google.com/static/crawling/ipranges/special-crawlers.json", False),
    "Bingbot": ("https://www.bing.com/toolbox/bingbot.json", True),
    "DuckDuckBot": ("https://duckduckgo.com/duckduckbot.json", False),
    "Applebot": ("https://search.developer.apple.com/applebot.json", False),
}
RDNS = {"DuckDuckBot": (re.compile(r"duckduckbot", re.I), (".duckduckgo.com",)),
        "Applebot": (re.compile(r"applebot", re.I), (".applebot.apple.com",))}
DEST = Path("/etc/nginx/np-crawlers.conf")
OPENAI = "https://openai.com/chatgpt-user.json"
OPENAI_DEST = Path("/etc/nginx/np-openai.conf")
GOOD = {   # name: url. PageSpeed Insights comes from Google's own fetchers (google-proxy-*.google.com); the list of fetchers that run other people's code
           # (user-triggered-fetchers.json, App Engine) is left out on purpose.
    "Anthropic": "https://claude.com/crawling/bots.json",
    "Claude-Agent": "https://claude.com/.well-known/sail",   # Claude's hosted browser, and the crawlers again (TOML)
    # 2026-12-31 (owner: "fix any legit group still being blocked"): over 30 days Perplexity was refused 120,000 times, OpenAI's crawlers 14,000, Amazonbot 1,000
    "OpenAI-GPTBot": "https://openai.com/gptbot.json",
    "OpenAI-SearchBot": "https://openai.com/searchbot.json",
    "OpenAI-agent": "https://openai.com/chatgpt-agents.json",
    "PerplexityBot": "https://www.perplexity.com/perplexitybot.json",
    "Perplexity-User": "https://www.perplexity.com/perplexity-user.json",
    "Amazonbot": "https://developer.amazon.com/amazonbot/ip-addresses/",   # the list is JSON inside a web page
    "Google-fetchers": "https://developers.google.com/static/crawling/ipranges/user-triggered-fetchers-google.json",
}
# Anthropic's fixed outbound addresses (platform.claude.com/docs/en/api/ip-addresses, "don't change without notice"; ARIN: Anthropic, PBC). Claude also opens
# pages from here, often as a plain Chrome, and was refused 42 times December 23 to 30 (owner, 2026-12-31).
FIXED = {"Anthropic-outbound": ["153.61.208.0/20", "160.79.104.0/21"]}
GOOD_DEST = Path("/etc/nginx/np-goodbots.conf")
BOTLOG = Path("/var/log/nginx/np-bots-other.log")
UA = "np-explorer/1.0 (+https://furp.org; crawler IP list refresh)"


def ranges(url: str, ua: str = UA) -> list[str]:
    req = urllib.request.Request(url, headers={"User-Agent": ua})
    with urllib.request.urlopen(req, timeout=60) as r:
        raw = r.read()
    if url.endswith("/sail"):
        return [str(ipaddress.ip_network(p, strict=False)) for s in tomllib.loads(raw.decode())["prefix_sets"]
                for p in s.get("ipv4_prefixes", []) + s.get("ipv6_prefixes", [])]
    if "developer.amazon.com" in url:
        return [str(ipaddress.ip_network(p, strict=False)) for p in re.findall(r'"ipv[46]Prefix":\s*"([0-9a-fA-F.:/]+)"', raw.decode("utf-8", "replace"))]
    data = json.loads(raw)
    out = []
    for p in data.get("prefixes", []):
        cidr = p.get("ipv4Prefix") or p.get("ipv6Prefix")
        if cidr:
            out.append(str(ipaddress.ip_network(cidr, strict=False)))
    return out


def rdns_verified(name: str, covered: list) -> list[str]:
    """Addresses that claimed this bot in the bot log and pass reverse DNS (PTR ends with the bot's domain, and the name resolves back)."""
    pat, suffixes = RDNS[name]
    seen = set()
    try:
        with BOTLOG.open(errors="replace") as f:
            for ln in f:
                if pat.search(ln):
                    seen.add(ln.split(" ", 1)[0])
    except OSError:
        return []
    out = []
    for ip in sorted(seen):
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            continue
        if any(a in n for n in covered):
            continue
        try:
            host = socket.gethostbyaddr(ip)[0].lower().rstrip(".")
            if not host.endswith(suffixes):
                continue
            back = {x[4][0] for x in socket.getaddrinfo(host, None)}
        except OSError:
            continue
        if ip in back:
            out.append(str(ipaddress.ip_network(ip)))
    return out


def old_section(old: str | None, name: str) -> list[str]:
    if not old:
        return []
    out, on = [], False
    for ln in old.splitlines(keepends=True):
        if ln.startswith("# "):
            on = ln.startswith(f"# {name}:")
            if on:
                continue
        elif on and ln.strip():
            out.append(ln)
    return out


def openai_list() -> str | None:
    """The file for OpenAI's published ChatGPT-User ranges, or None (keep the current one) when the source is down, empty or absurdly wide."""
    try:
        nets = sorted(set(ranges(OPENAI, "ip-list-refresh/1.0")))
        if not nets:
            raise ValueError("no prefixes")
        wide = [n for n in nets if ipaddress.ip_network(n).prefixlen < (16 if ":" not in n else 32)]
        if wide:
            raise ValueError(f"ranges too wide: {wide[:3]}")
    except Exception as e:  # noqa: BLE001 - keep the current list
        print(f"ChatGPT-User: could not use {OPENAI}: {e}; keeping {OPENAI_DEST}", file=sys.stderr)
        return None
    return (f"# Written by scripts/update_crawler_ips.py; do not edit by hand.\n# ChatGPT-User: {OPENAI} ({len(nets)} ranges)\n"
            + "".join(f"{n} 1;\n" for n in nets))


def good_list(old: str | None) -> tuple[str, int]:
    """The file for GOOD, and 1 if a source could not be used (it is down, empty or absurdly wide): that one keeps its previous ranges."""
    lines, rc = ["# Written by scripts/update_crawler_ips.py; do not edit by hand.\n"], 0
    for name, url in GOOD.items():
        try:
            nets = sorted(set(ranges(url, "ip-list-refresh/1.0")))
            if not nets:
                raise ValueError("no prefixes")
            wide = [n for n in nets if ipaddress.ip_network(n).prefixlen < (16 if ":" not in n else 32)]
            if wide:
                raise ValueError(f"ranges too wide: {wide[:3]}")
            body = [f"{n} 1;\n" for n in nets]
        except Exception as e:  # noqa: BLE001 - keep the current list
            print(f"{name}: could not use {url}: {e}; keeping its previous ranges", file=sys.stderr)
            body, rc = old_section(old, name), 1
        lines += [f"# {name}: {url}\n", *body]
    for name, nets in FIXED.items():
        lines += [f"# {name}: fixed list\n", *(f"{n} 1;\n" for n in nets)]
    return "".join(lines), rc


def main() -> int:
    rc = search_engines()
    new = openai_list()
    rc = max(rc, 1 if new is None else install(OPENAI_DEST, new))
    good, bad = good_list(GOOD_DEST.read_text() if GOOD_DEST.exists() else None)
    return max(rc, bad, install(GOOD_DEST, good))


def search_engines() -> int:
    old = DEST.read_text() if DEST.exists() else None
    lines = ["# Written by scripts/update_crawler_ips.py; do not edit by hand.\n"]
    for name, (url, required) in SOURCES.items():
        try:
            nets = ranges(url)
            if not nets:
                raise ValueError("no prefixes")
        except Exception as e:  # noqa: BLE001 - keep the current list if a source is down
            if required:
                print(f"{name}: could not fetch {url}: {e}; keeping {DEST}", file=sys.stderr)
                return 1
            print(f"{name}: could not fetch {url}: {e}; keeping its previous ranges", file=sys.stderr)
            lines.append(f"# {name}: {url} (previous list kept)\n")
            lines += old_section(old, name)
            continue
        nets = sorted(set(nets))
        extra = []
        if name in RDNS:
            extra = rdns_verified(name, [ipaddress.ip_network(n) for n in nets])
        lines.append(f"# {name}: {url} ({len(nets)} ranges{', +%d by reverse DNS' % len(extra) if extra else ''})\n")
        lines += [f"{n} 1;\n" for n in sorted(set(nets) | set(extra))]
    return install(DEST, "".join(lines))


def install(dest: Path, new: str) -> int:
    """Write the list if it changed and reload nginx; the old list goes back if nginx refuses the new one."""
    old = dest.read_text() if dest.exists() else None
    if new == old:
        print(f"unchanged: {dest}")
        return 0
    backup = dest.with_suffix(".conf.bak")
    if old is not None:
        backup.write_text(old)
    dest.write_text(new)
    if subprocess.run(["nginx", "-t"], capture_output=True).returncode != 0:
        if old is not None:
            dest.write_text(old)
        print("nginx -t failed with the new list; restored the old one", file=sys.stderr)
        return 1
    subprocess.run(["systemctl", "reload", "nginx"], check=True)
    print(f"wrote {dest}: {new.count(' 1;')} ranges; nginx reloaded")
    return 0


if __name__ == "__main__":
    sys.exit(main())
