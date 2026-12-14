#!/usr/bin/env python3
"""Cloudflare edge ranges: refresh nginx's real-IP list and (once the lock is on) the host firewall. Run as root weekly by /etc/cron.d/np-cloudflare.

  nginx:    /etc/nginx/np-cloudflare.conf  set_real_ip_from for every Cloudflare range + real_ip_header CF-Connecting-IP (client IP in logs, limits, app).
  firewall: only if /etc/np-cf-locked exists (touch it when the lock is on): ufw allows 80/443 from Cloudflare's ranges and from our own servers
            (prod, dev, the docket VM), each rule tagged "np-cf". SSH (22) is never touched. Without the marker the firewall is left alone.
Cloudflare's published lists: https://www.cloudflare.com/ips-v4 and /ips-v6. Nothing is written if either list fails to download or looks wrong
(fewer than 10 v4 or 4 v6 ranges). nginx is reloaded only when the file changed and `nginx -t` passes. Standard library only.

Usage: sudo python3 scripts/cf_refresh.py [--dry-run]
"""
import ipaddress
import os
import subprocess
import sys
import urllib.request

CONF = "/etc/nginx/np-cloudflare.conf"
MARK = "/etc/np-cf-locked"
OWN = ["20.168.8.141", "20.25.183.168", "20.163.127.168"]      # prod, dev, Windows docket VM: always allowed to reach 80/443
TAG = "np-cf"


def fetch(u: str) -> list[str]:
    raw = urllib.request.urlopen(urllib.request.Request(u, headers={"User-Agent": "curl/8.5.0 (FURP cf_refresh)"}), timeout=30).read().decode().split()
    return [str(ipaddress.ip_network(x)) for x in raw]


def run(*a, check=True):
    return subprocess.run(a, capture_output=True, text=True, check=check)


def main() -> int:
    dry = "--dry-run" in sys.argv
    v4, v6 = fetch("https://www.cloudflare.com/ips-v4"), fetch("https://www.cloudflare.com/ips-v6")
    if len(v4) < 10 or len(v6) < 4:
        print("Cloudflare lists look wrong; nothing changed", file=sys.stderr)
        return 1
    body = ("# Cloudflare edge ranges (https://www.cloudflare.com/ips). Written by scripts/cf_refresh.py weekly; do not edit by hand.\n"
            "# Only requests from these addresses may set the client IP from CF-Connecting-IP.\n"
            + "".join(f"set_real_ip_from {n};\n" for n in v4 + v6) + "real_ip_header CF-Connecting-IP;\nreal_ip_recursive off;\n")
    old = open(CONF).read() if os.path.exists(CONF) else ""
    if body != old:
        print("nginx list changed")
        if not dry:
            open(CONF + ".new", "w").write(body)
            os.replace(CONF + ".new", CONF)
            if run("nginx", "-t", check=False).returncode == 0:
                run("systemctl", "reload", "nginx")
            else:
                open(CONF, "w").write(old)
                print("nginx -t failed; restored the old list", file=sys.stderr)
                return 1
    else:
        print("nginx list unchanged")
    if os.path.exists(MARK):
        want = {(p, n) for n in v4 + v6 + [o + "/32" for o in OWN] for p in ("80", "443")}
        have = {}
        for line in run("ufw", "status", "numbered").stdout.splitlines():
            if TAG in line and "ALLOW" in line:
                num = int(line.split("]")[0].strip(" [")); port = line.split("]")[1].split()[0].split("/")[0]; src = line.split("ALLOW IN")[1].split()[0]
                have[(port, str(ipaddress.ip_network(src, strict=False)))] = num
        add = sorted(want - set(have))
        drop = sorted((have[k] for k in set(have) - want), reverse=True)
        print(f"firewall: add {len(add)}, remove {len(drop)}")
        if not dry:
            for port, n in add:
                run("ufw", "allow", "from", n, "to", "any", "port", port, "proto", "tcp", "comment", TAG)
            for num in drop:
                run("ufw", "--force", "delete", str(num))
    return 0


if __name__ == "__main__":
    sys.exit(main())
