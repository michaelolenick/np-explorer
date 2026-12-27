"""Backups that FURP's own servers can add to but never change or delete (owner, 2026-12-27: ransomware-proof).

Store: Azure account furpvault (resource group furp-backups, West US 2), 35-day immutability policy on every container, no account keys. The
servers sign in with their own Azure identity, whose role can add a new blob and read it back, nothing else; `secrets` can't even be read back
by them. Azure deletes a blob 40 days after it was written.

  database/<run>/...        one zstd file per table (COPY text), schema.sql.zst, sequences.sql.zst and manifest.json, which is written last:
                            a run without it is not a backup. full on Saturdays; the other days only the tables that changed since the last
                            run, and the manifest points at the earlier file of every table that did not. So each manifest restores everything.
  files/<host>/<run>/...    the code (with its git history), scripts, crontabs, and the users' uploads that are new
  secrets/<host>/<run>/...  .env, /etc and keys

A run reads one snapshot of the database, so its tables belong together. "Changed" is Postgres's own count of rows written to the table, or a new
file under it (a swap or a truncate). The leaderboards (materialized views) are not copied: they are rebuilt from the tables.

  python scripts/backup.py database [--full]     on dev, daily (deploy/cron/np-backup)
  python scripts/backup.py files                 on both servers, daily
  python scripts/backup.py status                the last runs
Restoring: scripts/restore_test.py, docs/backups.md.
"""
from __future__ import annotations

import concurrent.futures as cf
import datetime as dt
import io
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import unquote, urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
VAULT = os.environ.get("BACKUP_VAULT", "https://furpvault.blob.core.windows.net")
JOBS = 3
NOT_SYSTEM = "n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'"
TABLES = f"""SELECT format('%I.%I', n.nspname, c.relname), c.oid::bigint, pg_relation_filenode(c.oid)::bigint, coalesce(s.n_tup_ins, 0), coalesce(s.n_tup_upd, 0),
    coalesce(s.n_tup_del, 0), pg_table_size(c.oid) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace LEFT JOIN pg_stat_user_tables s ON s.relid = c.oid
    WHERE c.relkind = 'r' AND c.relpersistence <> 't' AND {NOT_SYSTEM} ORDER BY pg_table_size(c.oid) DESC"""


def say(msg: str) -> None:
    print(f"{dt.datetime.now():%m-%d %H:%M:%S} backup: {msg}", flush=True)


def vault(container: str):
    from azure.identity import ManagedIdentityCredential
    from azure.storage.blob import ContainerClient
    return ContainerClient(VAULT, container, ManagedIdentityCredential(), max_block_size=32 << 20, max_single_put_size=8 << 20)


def pg_env(url: str) -> dict:
    """The connection for psql and pg_dump, through the environment: never on a command line, where every user of the server can read it."""
    u = urlparse(url.replace("+psycopg", ""))
    return {**os.environ, "PGHOST": u.hostname, "PGPORT": str(u.port or 5432), "PGUSER": unquote(u.username or ""), "PGPASSWORD": unquote(u.password or ""),
            "PGDATABASE": u.path.lstrip("/"), "PGSSLMODE": "require", "PGOPTIONS": "-c statement_timeout=0 -c lock_timeout=60s -c idle_in_transaction_session_timeout=0"}


class Counted(io.RawIOBase):
    """What the uploader reads: a pipe, with the bytes counted."""

    def __init__(self, f):
        self.f, self.n = f, 0

    def readable(self):
        return True

    def read(self, n=-1):
        parts, left = [], n
        while left:                              # whole blocks: a short read ends the upload early
            b = self.f.read(left if n > 0 else 1 << 20)
            if not b:
                break
            parts.append(b)
            left -= len(b) if n > 0 else 0
        out = b"".join(parts)
        self.n += len(out)
        return out


def stream(box, name: str, cmd: list[str], env: dict, count_lines: bool = False) -> dict:
    """cmd's output, compressed, into a new blob. Nothing touches the disk. An existing blob is never overwritten."""
    src = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    z = subprocess.Popen(["zstd", "-q", "-3", "-c"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    lines, errors = [0], []

    def pump():
        try:
            while b := src.stdout.read(1 << 20):
                if count_lines:
                    lines[0] += b.count(b"\n")
                z.stdin.write(b)
            errors.append(src.stderr.read().decode(errors="replace").strip())
            if src.wait():                       # cut off: break the pipe so a half table is never saved as whole
                z.kill()
        finally:
            z.stdin.close()
    t = threading.Thread(target=pump)
    t.start()
    body = Counted(z.stdout)

    class Checked(io.RawIOBase):
        def readable(self):
            return True

        def read(self, n=-1):
            b = body.read(n)
            if n > 0 and len(b) < n:             # the end: only now is it known whether the source finished
                t.join()
                if src.returncode or z.wait():
                    raise RuntimeError(f"{name}: {errors[-1] if errors else 'cut off'}"[:400])
            return b
    try:
        box.upload_blob(name, Checked(), overwrite=False, max_concurrency=2)
    finally:
        for p in (src, z):
            if p.poll() is None:
                p.kill()
    t.join()
    if src.returncode or z.wait():
        raise RuntimeError(f"{name}: {errors[-1] if errors else 'cut off'}"[:400])
    return {"blob": name, "bytes": body.n, **({"rows": lines[0]} if count_lines else {})}


def runs(box) -> list[str]:
    """The finished runs, oldest first."""
    return sorted(b.name for b in box.list_blobs() if b.name.endswith("/manifest.json"))


def last(box, kind: str | None = None) -> dict | None:
    names = [n for n in runs(box) if not kind or f"-{kind}/" in n]
    return json.loads(box.download_blob(names[-1]).readall()) if names else None


def database(full: bool) -> int:
    from loader import db
    box, env, t0 = vault("database"), pg_env(os.environ["DATABASE_URL"]), time.time()
    prev = last(box)
    f = last(box, "full")
    if not f or (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(f["started"])).days >= 7:
        full = True                              # a missed Saturday is made up the next day
    started = dt.datetime.now(dt.timezone.utc)
    run = f"{started:%Y-%m-%dT%H%M}-{'full' if full else 'changes'}"
    with db.connect() as conn:
        conn.execute("SET idle_in_transaction_session_timeout = 0")
        conn.commit()
        tables = conn.execute(TABLES).fetchall()          # read before the snapshot: a write in between is in it, and copied again next time
        conn.commit()
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        snap = conn.execute("SELECT pg_export_snapshot()").fetchone()[0]
        old, out, todo, failed = (prev or {}).get("tables", {}), {}, [], []
        for name, *mark, size in tables:
            if not full and name in old and old[name]["mark"] == mark:
                out[name] = old[name]
            else:
                todo.append((name, mark, size))
        say(f"{run}: {len(todo)} of {len(tables)} tables to copy, {sum(t[2] for t in todo) / 1e9:.0f} GB in the database")

        def copy(t):
            name, mark, size = t
            sql = f"BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY; SET TRANSACTION SNAPSHOT '{snap}'; COPY {name} TO STDOUT"
            for attempt in (1, 2):
                try:
                    blob = f"{run}/tables/{name.replace(chr(34), '')}{'' if attempt == 1 else '.2'}.zst"
                    return name, {**stream(box, blob, ["psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-c", sql], env, True), "mark": mark}
                except Exception as e:  # noqa: BLE001
                    err = f"{type(e).__name__}: {str(e)[:300]}"
            return name, err
        with cf.ThreadPoolExecutor(JOBS) as pool:
            for i, (name, r) in enumerate(pool.map(copy, todo), 1):
                if isinstance(r, str):
                    failed.append(f"{name}: {r}")
                    say(f"FAILED {name}: {r}")
                    if name in old:
                        out[name] = {**old[name], "mark": None}     # the earlier copy stands, and it is tried again next time
                else:
                    out[name] = r
                if i % 100 == 0 or (not isinstance(r, str) and r["bytes"] > 1e9):
                    say(f"{i} of {len(todo)}: {name} {out.get(name, {}).get('bytes', 0) / 1e9:.1f} GB")
        dump = ["pg_dump", "--schema-only", "--no-owner", "--no-privileges", f"--snapshot={snap}"]
        parts = {p: stream(box, f"{run}/{p}.sql.zst", [*dump, f"--section={p}"], env) for p in ("pre-data", "post-data")}
        seq = "".join(f"SELECT setval('{n}', {v}, {str(c).lower()});\n" for n, v, c in conn.execute(
            "SELECT format('%I.%I', schemaname, sequencename), coalesce(last_value, start_value), last_value IS NOT NULL FROM pg_sequences WHERE schemaname !~ '^pg_'").fetchall())
        conn.rollback()
    # A table dropped since the list was read isn't a failure
    with db.connect() as conn:
        failed = [x for x in failed if conn.execute("SELECT to_regclass(%s) IS NOT NULL", (x.split(": ")[0],)).fetchone()[0]]
    m = {"run": run, "kind": "full" if full else "changes", "started": started.isoformat(), "seconds": round(time.time() - t0), "copied": len(todo) - len(failed),
         "bytes": sum(out[t[0]]["bytes"] for t in todo if t[0] in out and out[t[0]]["blob"].startswith(run)), "failed": failed, "sequences": seq, **{"schema": parts}, "tables": out}
    box.upload_blob(f"{run}/manifest.json", json.dumps(m), overwrite=False)
    say(f"{run}: done, {m['copied']} tables, {m['bytes'] / 1e9:.1f} GB stored, {len(failed)} failed, {m['seconds'] / 60:.0f} min")
    note("backup database", 1 if failed else 0, "; ".join(failed))
    return 1 if failed else 0


def note(step: str, rc: int, why: str = "") -> None:
    from loader import datasets, db
    with db.connect() as conn:
        datasets.record(conn, step, rc, why)


HOME = Path.home()
CODE = ["np-explorer", "claude_scripts", "furp-config", "police", "np"]
SECRET = [".env"]


def files() -> int:
    host, box, sec = socket.gethostname(), vault("files"), vault("secrets")
    run = f"{host}/{dt.datetime.now(dt.timezone.utc):%Y-%m-%dT%H%M}"
    env = {**os.environ}
    skip = ["--exclude=.venv", "--exclude=node_modules", "--exclude=__pycache__", "--exclude=.env*", "--exclude=*.key", "--exclude=*.pem", "--exclude=*.zip", "--exclude=*.parquet",
            "--warning=no-file-changed", "--ignore-failed-read"]
    here = [d for d in CODE if (HOME / d).is_dir() and not (HOME / d).is_symlink()]
    # tar's exit 1 is "a file changed while it was read": fine for a log. 2 and up is an error.
    tar = lambda args: ["sh", "-c", 'tar "$@"; r=$?; [ $r -le 1 ]', "tar", *args]  # noqa: E731
    a = stream(box, f"{run}/code.tar.zst", tar([*skip, "-C", str(HOME), "-cf", "-", *here]), env)
    cron = stream(box, f"{run}/crontab.zst", ["sh", "-c", "crontab -l || true"], env)
    keys = [str(p.relative_to(HOME)) for d in here for p in (HOME / d).glob("**/.env*") if ".venv" not in p.parts] + [d for d in (".ssh", "furp-config") if (HOME / d).exists()]
    s = stream(sec, f"{run}/home.tar.zst", tar(["--ignore-failed-read", "-C", str(HOME), "-cf", "-", *keys]), env)
    e = stream(sec, f"{run}/etc.tar.zst", ["sudo", "-n", "sh", "-c", "tar --ignore-failed-read -C / -cf - etc; r=$?; [ $r -le 1 ]"], env)
    n = uploads(box) if (HOME / ".backup-uploads").exists() else 0
    box.upload_blob(f"{run}/manifest.json", json.dumps({"run": run, "started": dt.datetime.now(dt.timezone.utc).isoformat(), "code": a, "cron": cron, "secrets": [s, e], "uploads": n}), overwrite=False)
    say(f"files of {host}: code {a['bytes'] / 1e6:.0f} MB, settings and keys {(s['bytes'] + e['bytes']) / 1e6:.1f} MB, {n} new uploads")
    note(f"backup files {host}", 0)
    return 0


def uploads(box) -> int:
    """The files people keep in their FURP space (furpstore/space), each version once; everything again on the 1st and 16th, since copies expire."""
    from azure.core.exceptions import ResourceExistsError
    from azure.identity import ManagedIdentityCredential
    from azure.storage.blob import ContainerClient
    src, n = ContainerClient("https://furpstore.blob.core.windows.net", "space", ManagedIdentityCredential()), 0
    today = dt.date.today()
    half = f"{today:%Y-%m}-{'01' if today.day < 16 else '16'}"
    have = {b.name for b in box.list_blobs(name_starts_with=f"uploads/{half}/")}
    for b in src.list_blobs():
        name = f"uploads/{half}/{b.name}@{b.etag.strip(chr(34))}"
        if name not in have:
            try:
                box.upload_blob(name, src.download_blob(b.name).chunks(), length=b.size, overwrite=False)
                n += 1
            except ResourceExistsError:
                pass
    return n


def problems(now: dt.datetime | None = None) -> list[str]:
    """For the 8:11 report: read from the store itself, so a job that never ran is seen too."""
    now = now or dt.datetime.now(dt.timezone.utc)
    out = []
    hours = lambda s: (now - dt.datetime.fromisoformat(s)).total_seconds() / 3600  # noqa: E731
    box = vault("database")
    m, f = last(box), last(box, "full")
    if not m or hours(m["started"]) > 30:
        out.append("no database backup in the last day" + (f": the last one is from {m['started'][:16]} UTC" if m else ""))
    if not f or hours(f["started"]) > 8.5 * 24:
        out.append("no full database backup in the last week" + (f": the last one is from {f['started'][:10]}" if f else ""))
    if m and m["failed"]:
        out.append(f"{len(m['failed'])} tables were not backed up: " + "; ".join(m["failed"])[:300])
    names = runs(vault("files"))
    for host in ("np-explorer-vm", "np-explorer-dev"):
        mine = [n.split("/")[1] for n in names if n.startswith(host + "/")]
        if not mine or hours(dt.datetime.strptime(mine[-1], "%Y-%m-%dT%H%M").replace(tzinfo=dt.timezone.utc).isoformat()) > 30:
            out.append(f"no backup of the code and settings of {host} in the last day")
    return out


def main() -> int:
    cmd = (sys.argv[1:] or ["status"])[0]
    if cmd == "status":
        for n in runs(vault("database"))[-10:]:
            m = json.loads(vault("database").download_blob(n).readall())
            print(m["run"], f"{m['copied']} tables, {m['bytes'] / 1e9:.1f} GB, {m['seconds'] // 60} min, {len(m['failed'])} failed")
        print("\n".join(runs(vault("files"))[-6:]))
        print("problems:", problems() or "none")
        return 0
    step = f"backup {cmd}" + ("" if cmd == "database" else f" {socket.gethostname()}")
    try:
        return database("--full" in sys.argv) if cmd == "database" else files()
    except Exception as e:
        note(step, 1, f"{type(e).__name__}: {str(e)[:250]}")
        raise


if __name__ == "__main__":
    sys.exit(main())
