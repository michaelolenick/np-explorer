"""Monthly proof that the backups restore (owner, 2026-12-27): the newest backup goes into a temporary Azure Postgres server, every table's
row count is compared with the backup's own, the indexes and leaderboards are rebuilt, and the server is deleted. Runs on dev, whose Azure
identity may create servers in the resource group furp-restore-test and nowhere else. The live database is never written to.

  python scripts/restore_test.py [--keep]     --keep leaves the server (furp-restore-*, billed by the hour) for a look
The result goes to the backup store (files/restore-tests/) and the 8:11 report. A real recovery: docs/backups.md.
"""
from __future__ import annotations

import concurrent.futures as cf
import datetime as dt
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parent.parent), str(Path(__file__).resolve().parent)]
import backup as B  # noqa: E402

SUB = "e013c0a8-28c9-4add-bad0-c6cb5a38f295"
GROUP = f"/subscriptions/{SUB}/resourceGroups/furp-restore-test/providers/Microsoft.DBforPostgreSQL/flexibleServers"
SKU, STORAGE = "Standard_E16ds_v4", 2048
ALIKE = 0.9               # app/boards.py LOOKALIKE_SIMILARITY, as loader/boards.py sets it: without it one board ran for seven hours
FAST = "-c statement_timeout=0 -c lock_timeout=0 -c synchronous_commit=off -c maintenance_work_mem=2GB -c max_parallel_maintenance_workers=4 -c check_function_bodies=off"


def azure(method: str, path: str, body: dict | None = None, wait: bool = True) -> dict:
    import httpx
    from azure.identity import ManagedIdentityCredential
    head = {"Authorization": "Bearer " + ManagedIdentityCredential().get_token("https://management.azure.com/.default").token}
    r = httpx.request(method, f"https://management.azure.com{path}?api-version=2024-08-01", json=body, headers=head, timeout=60)
    if r.status_code == 404 and method in ("GET", "DELETE"):
        return {}
    if r.status_code >= 400:
        raise RuntimeError(f"{method} {path.split('/')[-1]}: {r.status_code} {r.text[:300]}")
    url = r.headers.get("azure-asyncoperation")
    while wait and url:
        time.sleep(10)
        s = httpx.get(url, headers=head, timeout=60).json()
        if s.get("status") in ("Succeeded", "Failed", "Canceled"):
            if s["status"] != "Succeeded":
                raise RuntimeError(f"{method} {path.split('/')[-1]}: {json.dumps(s)[:300]}")
            break
    return r.json() if r.content else {}


def create(name: str, password: str) -> dict:
    ip = urllib.request.urlopen("https://api.ipify.org", timeout=20).read().decode()
    azure("PUT", f"{GROUP}/{name}", {"location": "westus3", "sku": {"name": SKU, "tier": "MemoryOptimized"}, "tags": {"purpose": "restore test, delete me"}, "properties": {
        "version": "16", "administratorLogin": "npadmin", "administratorLoginPassword": password, "storage": {"storageSizeGB": STORAGE, "autoGrow": "Enabled"},
        "backup": {"backupRetentionDays": 7, "geoRedundantBackup": "Disabled"}, "highAvailability": {"mode": "Disabled"}, "network": {"publicNetworkAccess": "Enabled"}}})
    azure("PUT", f"{GROUP}/{name}/firewallRules/dev", {"properties": {"startIpAddress": ip, "endIpAddress": ip}})
    for k, v in (("azure.extensions", "PG_TRGM,PG_STAT_STATEMENTS,PG_PREWARM"), ("max_wal_size", "65536")):
        azure("PUT", f"{GROUP}/{name}/configurations/{k}", {"properties": {"value": v, "source": "user-override"}})
    return {**os.environ, "PGHOST": f"{name}.postgres.database.azure.com", "PGPORT": "5432", "PGUSER": "npadmin", "PGPASSWORD": password, "PGDATABASE": "postgres", "PGSSLMODE": "require",
            "PGOPTIONS": FAST}


def psql(env: dict, sql: str, stop: bool = True) -> tuple[str, list[str]]:
    p = subprocess.run(["psql", "-X", "-q", "-A", "-t", "-v", f"ON_ERROR_STOP={int(stop)}", "-f", "-"], input=sql, env=env, capture_output=True, text=True)
    errors = [x for x in p.stderr.splitlines() if "ERROR" in x or "FATAL" in x]
    if stop and p.returncode:
        raise RuntimeError("; ".join(errors)[:400] or p.stderr[:400])
    return p.stdout, errors


def feed(box, blob: str, cmd: list[str], env: dict) -> str:
    """A blob, decompressed, into cmd."""
    z = subprocess.Popen(["zstd", "-dc"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    p = subprocess.Popen(cmd, env=env, stdin=z.stdout, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    z.stdout.close()

    def push():
        try:
            for b in box.download_blob(blob, max_concurrency=2).chunks():
                z.stdin.write(b)
        except BrokenPipeError:
            pass
        finally:
            z.stdin.close()
    t = threading.Thread(target=push)
    t.start()
    out, err = p.communicate()
    t.join()
    if p.returncode or z.wait():
        raise RuntimeError(f"{blob}: {err.strip()[:300] or 'cut off'}")
    return out


def statements(sql: str) -> list[tuple[str, str]]:
    """pg_dump's own comments split its output: (type, statement)."""
    parts = re.split(r"^--\n-- Name: .*?; Type: ([A-Z ]+);.*\n--\n", re.sub(r"^\\(un)?restrict.*\n", "", sql, flags=re.M), flags=re.M)
    return list(zip(parts[1::2], parts[2::2]))


def readable(sql: str) -> str:
    """pg_dump empties the search path, and then np_soundex_tokens() cannot find np_soundex(): on the first test organizations and contractors,
    which have a column computed with it, were never created. Every name in the file is written in full, so public changes nothing else."""
    sql = re.sub(r"^\\(un)?restrict.*\n", "", sql, flags=re.M)
    return sql.replace("SELECT pg_catalog.set_config('search_path', '', false);", "SELECT pg_catalog.set_config('search_path', 'public', false);")


def load(env: dict, m: dict, box) -> dict:
    out, t0 = {"errors": []}, time.time()

    def lap(k: str) -> None:
        nonlocal t0
        out[k], t0 = round((time.time() - t0) / 60, 1), time.time()
        B.say(f"restore: {k} took {out[k]} min")
    psql(env, "CREATE DATABASE restored TEMPLATE template0;")
    env = {**env, "PGDATABASE": "restored"}
    sql = {p: subprocess.run(["zstd", "-dc"], input=box.download_blob(m["schema"][p]["blob"]).readall(), capture_output=True, check=True).stdout.decode() for p in m["schema"]}
    out["errors"] += psql(env, readable(sql["pre-data"]), stop=False)[1]
    lap("tables_created_min")

    def one(t):
        name, x = t
        try:
            got = feed(box, x["blob"], ["psql", "-X", "-v", "ON_ERROR_STOP=1", "-c", f"COPY {name} FROM STDIN"], env)
            n = int(got.split()[-1])
            return None if n == x["rows"] else f"{name}: {n:,} rows came back, the backup has {x['rows']:,}"
        except Exception as e:  # noqa: BLE001
            return f"{name}: {str(e)[:300]}"
    with cf.ThreadPoolExecutor(4) as pool:
        bad = [r for r in pool.map(one, sorted(m["tables"].items(), key=lambda t: -t[1]["bytes"])) if r]
    out |= {"tables": len(m["tables"]), "tables_right": len(m["tables"]) - len(bad), "rows": sum(x["rows"] for x in m["tables"].values())}
    out["errors"] += bad
    lap("data_min")
    psql(env, m["sequences"], stop=False)
    post = statements(sql["post-data"])
    first = "SET search_path = public; SET maintenance_work_mem = '2GB';\n"

    def build(kinds: tuple, workers: int) -> None:
        with cf.ThreadPoolExecutor(workers) as pool:
            for _, e in pool.map(lambda s: psql(env, first + s, stop=False), [s for k, s in post if k in kinds]):
                out["errors"].extend(e)
    build(("CONSTRAINT",), 6)
    views = [v for v in psql(env, "SELECT format('%I.%I', schemaname, matviewname) FROM pg_matviews;")[0].split("\n") if v]
    on_views = {s for k, s in post if k == "INDEX" and any(f" ON {v} " in s for v in views)}
    later = [(k, s) for k, s in post if s in on_views or k not in ("CONSTRAINT", "INDEX")]
    post[:] = [(k, s) for k, s in post if (k, s) not in later]
    build(("INDEX",), 6)
    psql(env, "ANALYZE;")
    lap("indexes_min")
    left = views
    while left:                                  # a leaderboard built on another waits for the next round
        with cf.ThreadPoolExecutor(4) as pool:
            res = list(pool.map(lambda v: (v, psql(env, f"SET pg_trgm.similarity_threshold = {ALIKE}; REFRESH MATERIALIZED VIEW {v};", stop=False)[1]), left))
        now = [v for v, e in res if e]
        if len(now) == len(left):
            out["errors"] += [f"{v}: {e[0][:200]}" for v, e in res if e]
            break
        left = now
    out["leaderboards"], out["leaderboards_right"] = len(re.findall(r"^CREATE MATERIALIZED VIEW ", sql["pre-data"], flags=re.M)), len(views) - len(left)
    post[:] = later
    build(("INDEX",), 4)
    out["errors"] += [x for k, s in later if k != "INDEX" for x in psql(env, first + s, stop=False)[1]]
    lap("leaderboards_min")
    return out


def problems(now: dt.datetime | None = None) -> list[str]:
    """For the 8:11 report: the last test failed, or is over 35 days old."""
    now, box = now or dt.datetime.now(dt.timezone.utc), B.vault("files")
    names = sorted(b.name for b in box.list_blobs(name_starts_with="restore-tests/"))
    if not names:
        return ["the backups have never been test-restored"]
    r = json.loads(box.download_blob(names[-1]).readall())
    if not r["ok"]:
        return [f"the restore test of {r['started'][:10]} failed: " + "; ".join(r["errors"])[:300]]
    return [f"no restore test since {r['started'][:10]}"] if (now - dt.datetime.fromisoformat(r["started"])).days > 35 else []


def main() -> int:
    box, t0, started = B.vault("database"), time.time(), dt.datetime.now(dt.timezone.utc)
    m = B.last(box)
    if not m:
        raise SystemExit("no finished backup to restore")
    name = f"furp-restore-{started:%Y%m%d%H%M}"
    B.say(f"restore: {m['run']} into the temporary server {name}")
    out = {"backup": m["run"], "started": started.isoformat()}
    try:
        env = create(name, secrets.token_urlsafe(30) + "aA1")
        out["server_min"] = round((time.time() - t0) / 60, 1)
        out |= load(env, m, box)
    except Exception as e:  # noqa: BLE001
        out["errors"] = [*out.get("errors", []), f"stopped: {type(e).__name__}: {str(e)[:300]}"]
    finally:
        out["total_min"] = round((time.time() - t0) / 60, 1)
        if "--keep" not in sys.argv:
            azure("DELETE", f"{GROUP}/{name}")
            B.say(f"restore: deleted {name}")
    out["ok"] = not out["errors"]
    B.vault("files").upload_blob(f"restore-tests/{started:%Y-%m-%dT%H%M}.json", json.dumps(out), overwrite=False)
    B.note("restore test", 0 if out["ok"] else 1, "; ".join(out["errors"])[:280])
    B.say(f"restore: {json.dumps({**out, 'errors': out['errors'][:20], 'n_errors': len(out['errors'])})}")
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
