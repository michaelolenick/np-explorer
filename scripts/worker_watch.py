"""Worker and page-speed alert for production (2026-12-08). Run from cron every 2 minutes on the production box:

    */2 * * * * cd ~/np-explorer && set -a && . ./.env && set +a && .venv/bin/python -m scripts.worker_watch

Emails the owner at once (Postmark, not the once-a-day digest) when, in the last 10 minutes, 3 or more workers died or were killed, or when the home
page and a person page both take over 6 seconds or fail. At most one email every 30 minutes; a short recovery note follows.
"""
from __future__ import annotations

import json
import re
import subprocess
import time
import urllib.request
from pathlib import Path

STATE = Path.home() / ".np_worker_watch.json"
URLS = ["https://furp.org/", "https://furp.org/person/suzanne-deal-booth-4308716"]


def deaths(minutes: int = 10) -> int:
    out = subprocess.run(["sudo", "-n", "journalctl", "-u", "np-explorer", "--since", f"{minutes} min ago", "--no-pager"],
                         capture_output=True, text=True, timeout=60).stdout
    return len(re.findall(r"Child process \[\d+\] died|np-worker-kill|np-worker-exit", out))


def probe(url: str) -> tuple[int, float]:
    t0 = time.time()
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "FURP health check (+https://furp.org)"})
        with urllib.request.urlopen(req, timeout=30) as r:
            r.read(2000)
            return r.status, time.time() - t0
    except Exception:  # noqa: BLE001
        return 0, time.time() - t0


def email(subject: str, body: str) -> bool:
    from app import mailer
    from app.config import REPORT_FROM, REPORT_TO
    return mailer.send({"From": REPORT_FROM, "To": REPORT_TO, "Subject": mailer.report_subject(subject), "TextBody": body, "MessageStream": "outbound"})


def main() -> int:
    st = json.loads(STATE.read_text()) if STATE.exists() else {}
    n = deaths()
    probes = [probe(u) for u in URLS]
    slow = all(code != 200 or sec > 6 for code, sec in probes)
    bad = n >= 3 or slow
    now = time.time()
    detail = f"worker deaths/kills in the last 10 minutes: {n}\n" + "\n".join(f"{u}: HTTP {c}, {s:.1f}s" for u, (c, s) in zip(URLS, probes))
    if bad and now - st.get("alerted", 0) > 1800:
        from app import emergency
        emergency.text("slow", ("site is down or very slow." if slow else f"{n} app workers died in 10 minutes.") + " They restart on their own; tell Claude if you get this twice.", hours=1)
        email("workers dying or pages slow", detail + "\n\nWorkers are replaced automatically; this is a heads-up. See np-worker-kill and np-worker-exit in: journalctl -u np-explorer")
        st["alerted"] = now
        st["open"] = True
    elif not bad and st.get("open"):
        st["open"] = False                  # no "recovered" email (owner, 2026-12-08)
    STATE.write_text(json.dumps(st))
    print(detail.replace("\n", " | "), "ALERT" if bad else "ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
