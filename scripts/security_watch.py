"""Daily look for signs of a break-in, on both servers (owner, 2026-12-27). What it finds goes in the 8:11 report; it changes nothing.

  new SSH keys, users with a shell, members of sudo         compared with the last look
  mass file changes or deletions                            the site's code, scripts, settings, /etc and the source files in /bulk
  mass deletions in the database                            the newest backup's tables against the one before
  unusual outbound traffic                                  against the usual day, without the backups' own upload

  python scripts/security_watch.py            daily (deploy/cron/np-backup)
"""
from __future__ import annotations

import gzip
import json
import os
import socket
import statistics
import subprocess
import sys
import time
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parent.parent), str(Path(__file__).resolve().parent)]
HOME = Path.home()
KEEP = HOME / ".security_watch"
ROOTS = [HOME / "np-explorer", HOME / "claude_scripts", HOME / "furp-config", HOME / "police", Path("/etc"), Path("/bulk")]
SKIP = {".venv", "__pycache__", ".git", "node_modules", ".pytest_cache", "dropbox-home"}
DDL = """CREATE TABLE IF NOT EXISTS security_watch (id bigserial PRIMARY KEY, host text NOT NULL, at timestamptz NOT NULL DEFAULT now(),
         access jsonb NOT NULL, sent_gb numeric, hours numeric, findings jsonb NOT NULL)"""


def access() -> dict:
    """Who can get in: every authorized key, every user with a shell, everyone in sudo."""
    sh = lambda c: subprocess.run(["sudo", "-n", "sh", "-c", c], capture_output=True, text=True, check=True).stdout  # noqa: E731
    keys = []
    for line in sh("for f in /root/.ssh/authorized_keys* /home/*/.ssh/authorized_keys*; do [ -s $f ] && ssh-keygen -lf $f | sed \"s|^|$f |\"; done; true").splitlines():
        f, _, fp = line.split()[:3]
        keys.append(f"{f} {fp}")
    users = [x.split(":")[0] for x in Path("/etc/passwd").read_text().splitlines() if not x.endswith(("nologin", "false", "sync"))]
    sudo = [u for g in ("sudo", "admin") for u in sh(f"getent group {g} || true").strip().split(":")[-1].split(",") if u]
    return {"SSH key": sorted(set(keys)), "user with a login": sorted(users), "sudo user": sorted(set(sudo))}


def new_access(was: dict | None, now: dict) -> list[str]:
    return [f"new {k}: {x}" for k, v in now.items() for x in v if was and x not in was.get(k, [])]


def listing(root: Path) -> dict[str, list]:
    out = {}
    for d, dirs, names in os.walk(root):
        dirs[:] = [x for x in dirs if x not in SKIP]
        for n in names:
            try:
                s = os.lstat(os.path.join(d, n))
                out[os.path.join(d, n)] = [s.st_size, int(s.st_mtime)]
            except OSError:
                pass
    return out


def file_changes(root: str, was: dict, now: dict) -> list[str]:
    """Deleted: over a tenth of the files. Changed in place: over a fifth. (New files are normal: that is what loads do.)"""
    if len(was) < 20:
        return []
    gone, changed = sum(1 for f in was if f not in now), sum(1 for f, s in was.items() if f in now and now[f] != s)
    return [f"{root}: {n:,} of {len(was):,} files {what} since the last look" for n, share, what in ((gone, .10, "deleted"), (changed, .20, "changed")) if n > share * len(was)]


def table_losses(was: dict, now: dict) -> list[str]:
    """Tables with a hundred thousand rows or more that are gone, or lost over a third of their rows, between two backups."""
    out = []
    for t, x in was.items():
        if x["rows"] >= 100_000:
            n = now[t]["rows"] if t in now else None
            if n is None or n < x["rows"] * 2 / 3:
                out.append(f"database table {t}: {x['rows']:,} rows, now {'gone' if n is None else format(n, ',')}")
    return out


def traffic(sent_gb: float, hours: float, before: list[float]) -> list[str]:
    """before: GB a day on earlier days. Three times the usual day, and at least 100 GB."""
    if hours < 1 or len(before) < 3:
        return []
    day, usual = sent_gb / hours * 24, statistics.median(before)
    return [f"outbound traffic {day:,.0f} GB a day, the usual is {usual:,.0f}"] if day > max(3 * usual, 100) else []


def main() -> int:
    import backup as B
    from loader import datasets, db
    host, found = socket.gethostname(), []
    KEEP.mkdir(mode=0o700, exist_ok=True)
    now = access()
    with db.connect() as conn:
        db.setup(conn, DDL)
        rows = conn.execute("SELECT access, sent_gb, hours FROM security_watch WHERE host = %s ORDER BY at DESC LIMIT 15", (host,)).fetchall()
        found += new_access(rows[0][0] if rows else None, now)
        for root in ROOTS:
            if root.is_dir():
                f, files = KEEP / (str(root).strip("/").replace("/", "_") + ".json.gz"), listing(root)
                if f.exists():
                    found += file_changes(str(root), json.loads(gzip.decompress(f.read_bytes())), files)
                f.write_bytes(gzip.compress(json.dumps(files).encode(), 3))
        box = B.vault("database")
        ms = [json.loads(box.download_blob(n).readall()) for n in B.runs(box)[-2:]]
        if host == "np-explorer-dev" and len(ms) == 2:
            found += table_losses(ms[0]["tables"], ms[1]["tables"])
        sent, mark, last = int(Path("/sys/class/net/eth0/statistics/tx_bytes").read_text()), KEEP / "traffic.json", None
        if mark.exists():
            last = json.loads(mark.read_text())
        mark.write_text(json.dumps({"at": time.time(), "sent": sent}))
        gb = hours = None
        if last:
            hours = (time.time() - last["at"]) / 3600
            own = sum(m["bytes"] for m in ms if host == "np-explorer-dev" and B.dt.datetime.fromisoformat(m["started"]).timestamp() > last["at"])
            gb = max(0, (sent - last["sent"] if sent >= last["sent"] else sent) - own) / 1e9        # a restart sets the counter to zero
            found += traffic(gb, hours, [float(g) / float(h) * 24 for _, g, h in rows if g is not None and h])
        conn.execute("INSERT INTO security_watch (host, access, sent_gb, hours, findings) VALUES (%s, %s, %s, %s, %s)", (host, json.dumps(now), gb, hours, json.dumps(found)))
        conn.commit()
        datasets.record(conn, f"security watch {host}", 0)
    print(f"{time.strftime('%m-%d %H:%M')} security watch: " + ("; ".join(found) or "nothing new"), flush=True)
    return 0


def report(conn) -> list[str]:
    """The last day's findings of both servers, and a server that was not looked at. conn: rows as dicts."""
    out = []
    for host in ("np-explorer-vm", "np-explorer-dev"):
        rows = conn.execute("SELECT findings FROM security_watch WHERE host = %s AND at > now() - interval '26 hours'", (host,)).fetchall()
        out += [f"{host}: {x}" for r in rows for x in r["findings"]] if rows else [f"{host}: the security check has not run in the last day"]
    return out


if __name__ == "__main__":
    sys.exit(main())
