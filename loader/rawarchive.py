"""Raw intake archive (owner, 2026-12-18): every source file we download is kept, untouched, in Azure Blob Storage so a rebuild
never has to hit a government site again.

Account furprawarchive (resource group np-explorer-us, West US 3, Standard LRS, blob versioning ON, 7-day soft delete),
private container furp-raw. Layout:  <source>/<YYYY-MM-DD>/<original filename>  and  <source>/<YYYY-MM-DD>/<filename>.manifest.json
(source URL, fetch time UTC, size, SHA-256, ETag/Last-Modified as served, loader git commit), plus <source>/latest.json.

Tiers: everything is Archive except the newest copy of each source file (a "slot") and its newest manifest, which stay Cool so a
quick rebuild is possible. When a newer copy arrives the previous newest moves to Archive right after the upload; a lifecycle rule
(blob index tag policy=archive) is the safety net for the rest. The index of what we hold is the Postgres table raw_archive
(new table, created on first use), so "do we already have this?" is one cheap query and never needs Archive-tier reads.

An upload failure never stops a loader and never loses the download: it is logged, recorded as a failed row, printed as
"raw archive: FAILED ..." and retried by `retry` (nightly). Credentials: env FURP_RAW_CONNECTION_STRING (.env on prod and dev only, mode 600).
Env: FURP_RAW_CONNECTION_STRING, FURP_RAW_CONTAINER (default furp-raw), FURP_RAW_DIR (a local folder instead of Azure: tests, dry runs),
FURP_RAW_DISABLE=1 (archive off), FURP_RAW_NOWAIT=1 (a restore from Archive tier exits instead of waiting for the rehydration),
FURP_RAW_REHYDRATE_PRIORITY (Standard | High), FURP_RAW_TMP (folder for backfill tar bundles, default /bulk).

CLI (plain `python -m loader.rawarchive`, not -I):
  status                 what the archive holds (files, GB by tier, failures)
  ls [source]            list sources, or the files of one
  backfill [--root /bulk --root /data/raw ...] [--rate MB/s] [--dry-run] [--only folder]   archive files already on this host
  retry                  re-upload failed rows whose local file still exists
  check                  nightly: print a line per failure of the last 24 h (stderr), exit 0
  restore SOURCE NAME [--date D|latest] [--to DIR]   fetch one file back (rehydrates from Archive tier if needed)
  cost                   monthly storage cost estimate from the index
  lifecycle              (re)apply the lifecycle rule (needs az login)
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import uuid
import time
from pathlib import Path

from app import config as _config  # noqa: F401  (loads .env: FURP_RAW_CONNECTION_STRING)

CONTAINER = os.environ.get("FURP_RAW_CONTAINER", "furp-raw")
CHUNK = 16 * 1024 * 1024
ROOT = Path(__file__).resolve().parent.parent
_lock = threading.Lock()


# ---------------------------------------------------------------- loader version
_ver: str | None = None


def loader_version() -> str:
    """Git commit of the code that parsed the download (short hash), 'unknown' without git."""
    global _ver
    if _ver is None:
        try:
            _ver = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--short", "HEAD"], capture_output=True, text=True,
                                  timeout=10).stdout.strip() or "unknown"
        except Exception:
            _ver = "unknown"
    return _ver


# ---------------------------------------------------------------- stores
class LocalStore:
    """A folder standing in for the container (tests, dry runs). Tiers and tags are kept in a sidecar file."""

    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.meta_path = self.root / ".meta.json"

    def _meta(self) -> dict:
        try:
            return json.loads(self.meta_path.read_text())
        except Exception:
            return {}

    def _save(self, m: dict) -> None:
        self.meta_path.write_text(json.dumps(m))

    def _record(self, blob, tier, tags) -> None:
        with _lock:
            m = self._meta()
            m[blob] = {"tier": tier, "tags": tags or {}, "rehydrate": None}
            self._save(m)

    def put_file(self, blob, src, *, tier="Cool", tags=None, metadata=None, reader=None) -> str:
        p = self.root / blob
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(src, "rb") as f, open(p, "wb") as o:
            g = reader(f) if reader else f
            while True:
                b = g.read(CHUNK)
                if not b:
                    break
                o.write(b)
        self._record(blob, tier, tags)
        return uuid.uuid4().hex      # no real versions in the fake: a same-day re-upload overwrites

    def put_bytes(self, blob, data: bytes, *, tier="Cool", tags=None) -> None:
        p = self.root / blob
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        self._record(blob, tier, tags)

    def get_bytes(self, blob) -> bytes | None:
        p = self.root / blob
        return p.read_bytes() if p.exists() else None

    def props(self, blob) -> dict | None:
        m = self._meta().get(blob)
        if m is None or not (self.root / blob).exists():
            return None
        return {"tier": m["tier"], "archive_status": m.get("rehydrate"), "size": (self.root / blob).stat().st_size}

    def set_tier(self, blob, tier, *, tags=None, rehydrate=False, version_id=None) -> None:
        with _lock:
            m = self._meta()
            if blob not in m:
                return
            m[blob]["tier"] = tier        # rehydration is instant in the fake
            if tags is not None:
                m[blob]["tags"] = tags
            self._save(m)

    def download(self, blob, dest, version_id=None) -> None:
        if self.props(blob) is None:
            raise FileNotFoundError(blob)
        with open(self.root / blob, "rb") as f, open(dest, "wb") as o:
            while True:
                b = f.read(CHUNK)
                if not b:
                    break
                o.write(b)

    def list(self, prefix="") -> list[tuple[str, int, str]]:
        return sorted((k, (self.root / k).stat().st_size, v["tier"]) for k, v in self._meta().items()
                      if k.startswith(prefix) and (self.root / k).exists())


def _tier(t: str):
    from azure.storage.blob import StandardBlobTier
    return StandardBlobTier(t)


class AzureStore:
    def __init__(self, conn: str, container: str):
        from azure.storage.blob import ContainerClient
        self.cc = ContainerClient.from_connection_string(conn, container, max_block_size=CHUNK, max_single_put_size=CHUNK,
                                                         connection_timeout=60, read_timeout=300)

    def put_file(self, blob, src, *, tier="Cool", tags=None, metadata=None, reader=None) -> str:
        size = os.path.getsize(src)
        with open(src, "rb") as f:
            res = self.cc.get_blob_client(blob).upload_blob(reader(f) if reader else f, length=size, overwrite=True, max_concurrency=4,
                                      standard_blob_tier=_tier(tier), tags=tags, metadata=metadata)
        return (res or {}).get("version_id") or ""

    def put_bytes(self, blob, data: bytes, *, tier="Cool", tags=None) -> None:
        from azure.storage.blob import ContentSettings
        self.cc.upload_blob(blob, data, overwrite=True, standard_blob_tier=_tier(tier), tags=tags,
                            content_settings=ContentSettings(content_type="application/json"))

    def get_bytes(self, blob) -> bytes | None:
        from azure.core.exceptions import ResourceNotFoundError
        try:
            return self.cc.download_blob(blob).readall()
        except ResourceNotFoundError:
            return None

    def props(self, blob, version_id=None) -> dict | None:
        from azure.core.exceptions import ResourceNotFoundError
        try:
            p = self.cc.get_blob_client(blob, version_id=version_id or None).get_blob_properties()
        except ResourceNotFoundError:
            return None
        return {"tier": str(p.blob_tier), "archive_status": p.archive_status, "size": p.size}

    def set_tier(self, blob, tier, *, tags=None, rehydrate=False, version_id=None) -> None:
        bc = self.cc.get_blob_client(blob, version_id=version_id or None)
        if rehydrate:
            bc.set_standard_blob_tier(_tier(tier), rehydrate_priority=os.environ.get("FURP_RAW_REHYDRATE_PRIORITY", "Standard"))
        else:
            bc.set_standard_blob_tier(_tier(tier))
        if tags is not None and not version_id:
            bc.set_blob_tags(tags)

    def download(self, blob, dest, version_id=None) -> None:
        with open(dest, "wb") as f:
            self.cc.download_blob(blob, version_id=version_id or None, max_concurrency=4).readinto(f)

    def list(self, prefix="") -> list[tuple[str, int, str]]:
        return [(b.name, b.size, str(b.blob_tier)) for b in self.cc.list_blobs(name_starts_with=prefix or None)]


_store = None
_store_set = False


def set_store(s) -> None:
    """Tests: use a fake store (None turns the archive off)."""
    global _store, _store_set
    _store, _store_set = s, True


def _connection_string() -> str:
    """The value holds semicolons and .env has no quotes, so a shell that sources .env (". ./.env" in cron) passes on only the first
    part: every upload and retry from such a job failed (found 2026-12-24). Then the file itself is read."""
    v = os.environ["FURP_RAW_CONNECTION_STRING"]
    if "AccountName=" not in v and "BlobEndpoint=" not in v:
        from dotenv import dotenv_values
        v = dotenv_values(Path(__file__).resolve().parent.parent / ".env").get("FURP_RAW_CONNECTION_STRING") or v
    return v


def store():
    global _store, _store_set
    if _store_set:
        return _store
    if os.environ.get("FURP_RAW_DISABLE") == "1":
        _store = None
    elif os.environ.get("FURP_RAW_DIR"):
        _store = LocalStore(os.environ["FURP_RAW_DIR"])
    elif os.environ.get("FURP_RAW_CONNECTION_STRING"):
        _store = AzureStore(_connection_string(), CONTAINER)
    else:
        _store = None
    _store_set = True
    return _store


# ---------------------------------------------------------------- index (Postgres table raw_archive; memory for tests)
COLS = ("source", "slot", "url", "name", "dest_name", "blob", "day", "size", "sha256", "etag", "last_modified", "fetched_at",
        "loader_version", "tier", "kind", "status", "error", "local_path", "version_id")


class MemoryIndex:
    def __init__(self):
        self.rows: list[dict] = []

    def add(self, r: dict) -> None:
        self.rows.append(dict(r))

    def find(self, source=None, url=None, name=None, dest_name=None, sha256=None, slot=None, day=None, status="ok") -> list[dict]:
        out = []
        for r in self.rows:
            if status and r["status"] != status:
                continue
            if any(v is not None and r.get(k) != v for k, v in (("source", source), ("url", url), ("name", name),
                                                                ("dest_name", dest_name), ("sha256", sha256), ("slot", slot))):
                continue
            if day is not None and str(r["day"]) != str(day):
                continue
            out.append(dict(r))
        return sorted(out, key=lambda r: r["fetched_at"], reverse=True)

    def update(self, blob: str, version_id=None, **kw) -> None:
        for r in self.rows:
            if r["blob"] == blob and r["status"] == "ok" and (version_id is None or r.get("version_id") == version_id):
                r.update(kw)

    def failures(self, hours=24) -> list[dict]:
        cut = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)
        return [dict(r) for r in self.rows if r["status"] == "failed" and r["fetched_at"] >= cut]

    def delete_failed(self, blob) -> None:
        self.rows = [r for r in self.rows if not (r["status"] == "failed" and r["blob"] == blob)]

    def all(self, status="ok") -> list[dict]:
        return [dict(r) for r in self.rows if not status or r["status"] == status]


class PgIndex:
    DDL = """CREATE TABLE IF NOT EXISTS raw_archive (
        id bigserial PRIMARY KEY, source text NOT NULL, slot text NOT NULL, url text, name text NOT NULL, dest_name text, blob text NOT NULL,
        day date NOT NULL, size bigint, sha256 text, etag text, last_modified text, fetched_at timestamptz NOT NULL DEFAULT now(),
        loader_version text, tier text, kind text, status text NOT NULL DEFAULT 'ok', error text, local_path text, version_id text);
        CREATE INDEX IF NOT EXISTS raw_archive_src ON raw_archive (source, slot, fetched_at DESC);
        CREATE INDEX IF NOT EXISTS raw_archive_url ON raw_archive (url);
        CREATE INDEX IF NOT EXISTS raw_archive_sha ON raw_archive (sha256);"""
    _ready = False

    def _conn(self):
        from loader import db
        conn = db.connect(autocommit=True)
        if not PgIndex._ready:
            try:
                conn.execute(self.DDL)
            except Exception:
                pass   # a race with another process creating it
            PgIndex._ready = True
        return conn

    def add(self, r: dict) -> None:
        with self._conn() as c:
            c.execute(f"INSERT INTO raw_archive ({','.join(COLS)}) VALUES ({','.join('%s' for _ in COLS)})", [r.get(k) for k in COLS])

    def find(self, source=None, url=None, name=None, dest_name=None, sha256=None, slot=None, day=None, status="ok") -> list[dict]:
        w, a = [], []
        for col, v in (("source", source), ("url", url), ("name", name), ("dest_name", dest_name), ("sha256", sha256),
                       ("slot", slot), ("day", day), ("status", status)):
            if v is not None:
                w.append(f"{col} = %s")
                a.append(v)
        with self._conn() as c:
            cur = c.execute(f"SELECT {','.join(COLS)} FROM raw_archive {'WHERE ' + ' AND '.join(w) if w else ''} "
                            "ORDER BY fetched_at DESC LIMIT 5000", a)
            return [dict(zip(COLS, r)) for r in cur.fetchall()]

    def update(self, blob: str, version_id=None, **kw) -> None:
        if kw:
            with self._conn() as c:
                c.execute(f"UPDATE raw_archive SET {','.join(k + ' = %s' for k in kw)} WHERE blob = %s AND status = 'ok'"
                          + (" AND version_id = %s" if version_id is not None else ""), [*kw.values(), blob] + ([version_id] if version_id is not None else []))

    def failures(self, hours=24) -> list[dict]:
        with self._conn() as c:
            cur = c.execute(f"SELECT {','.join(COLS)} FROM raw_archive WHERE status = 'failed' "
                            "AND fetched_at > now() - make_interval(hours => %s)", [int(hours)])
            return [dict(zip(COLS, r)) for r in cur.fetchall()]

    def delete_failed(self, blob) -> None:
        with self._conn() as c:
            c.execute("DELETE FROM raw_archive WHERE status = 'failed' AND blob = %s", [blob])

    def all(self, status="ok") -> list[dict]:
        with self._conn() as c:
            cur = c.execute(f"SELECT {','.join(COLS)} FROM raw_archive {'WHERE status = %s' if status else ''}", [status] if status else [])
            return [dict(zip(COLS, r)) for r in cur.fetchall()]


_index = None


def set_index(i) -> None:
    global _index
    _index = i


def index():
    global _index
    if _index is None:
        _index = PgIndex()
    return _index


# ---------------------------------------------------------------- helpers
def sha256_file(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(8 * 1024 * 1024)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def slot_of(name: str) -> str:
    """The identity of 'the same file, newer copy': the file name with digit runs folded (sbir_2026-12-17.csv ~ sbir_2026-12-24.csv)."""
    return re.sub(r"\d+", "#", name)


def clean_name(name: str) -> str:
    name = os.path.basename(name.replace("\\", "/")) or "file"
    return re.sub(r"[^\w.\-+=,@ ()\[\]~]", "_", name)[:200]


def _tags(policy: str, source: str) -> dict:
    return {"policy": policy, "source": re.sub(r"[^\w .+\-=:/]", "_", source)[:200]}


class _Throttle:
    """Wraps a file object so reads are limited to rate bytes/s (backfill)."""

    def __init__(self, f, rate):
        self.f, self.rate, self.t0, self.n = f, rate, time.time(), 0

    def read(self, n=-1):
        b = self.f.read(n)
        self.n += len(b)
        if self.rate:
            ahead = self.n / self.rate - (time.time() - self.t0)
            if ahead > 0:
                time.sleep(ahead)
        return b

    def __getattr__(self, k):
        return getattr(self.f, k)


# ---------------------------------------------------------------- archive
def find_same(source: str, sha256: str, name: str) -> dict | None:
    """A copy already archived with this hash (same source and file name): the thing we never re-upload."""
    try:
        rows = index().find(source=source, sha256=sha256, name=name)
    except Exception:
        return None
    return rows[0] if rows else None


def archive_file(source: str, path, *, url: str | None = None, name: str | None = None, dest_name: str | None = None,
                 etag: str | None = None, last_modified: str | None = None, fetched_at: dt.datetime | None = None,
                 sha256: str | None = None, kind: str = "download", day: str | None = None, rate: float | None = None,
                 tier_new: str = "Cool", status=print) -> dict | None:
    """Upload one untouched source file plus its manifest; never raises. Returns the index record or None (disabled / failed)."""
    st = store()
    if st is None:
        return None
    path = Path(path)
    fetched_at = fetched_at or dt.datetime.now(dt.timezone.utc)
    name = clean_name(name or path.name)
    dest_name = dest_name or path.name
    day = day or fetched_at.strftime("%Y-%m-%d")
    blob = f"{source}/{day}/{name}"
    rec = dict(source=source, slot=slot_of(dest_name), url=url, name=name, dest_name=dest_name, blob=blob, day=day, etag=etag,
               last_modified=last_modified, fetched_at=fetched_at, loader_version=loader_version(), tier=tier_new, kind=kind,
               status="ok", error=None, local_path=str(path), size=None, sha256=None)
    try:
        rec["size"] = path.stat().st_size
        rec["sha256"] = sha256 = sha256 or sha256_file(path)
        same = find_same(source, sha256, name)
        if same and same.get("blob") and st.props(same["blob"]) is not None:
            return same                                   # already in the archive with this hash: nothing to upload
        there = st.props(blob)
        if there and there.get("tier") == "Archive":          # Azure refuses to overwrite an archived blob: keep both copies
            blob = rec["blob"] = f"{source}/{day}/{fetched_at:%H%M%S}-{name}"
        prev = index().find(source=source, slot=rec["slot"])
        t0 = time.time()
        rec["version_id"] = st.put_file(blob, path, tier=tier_new, tags=_tags("newest" if tier_new == "Cool" else "archive", source),
                    metadata={"sha256": sha256}, reader=(lambda f: _Throttle(f, rate)) if rate else None)
        manifest = {"source": source, "url": url, "name": name, "dest_name": dest_name, "blob": blob, "size": rec["size"],
                    "sha256": sha256, "fetched_at_utc": fetched_at.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "etag": etag, "last_modified": last_modified, "loader_version": rec["loader_version"], "kind": kind}
        st.put_bytes(blob + ".manifest.json", json.dumps(manifest, indent=1).encode(), tier=tier_new,
                     tags=_tags("newest" if tier_new == "Cool" else "archive", source))
        index().add(rec)
        _supersede(st, prev, rec, tier_new)
        st.put_bytes(f"{source}/latest.json", json.dumps(_latest_summary(source), indent=1).encode(), tier="Cool")
        status(f"raw archive: {blob} ({rec['size'] / 1e6:,.1f} MB, {tier_new}) in {time.time() - t0:.0f}s")
        return rec
    except Exception as e:  # noqa: BLE001 - the loader must go on
        rec.update(status="failed", error=f"{type(e).__name__}: {e}"[:500], blob=blob)
        try:
            index().add(rec)
        except Exception:
            pass
        status(f"raw archive: FAILED {blob}: {rec['error']} (the download is kept locally; `loader.rawarchive retry` re-uploads)")
        return None


def _supersede(st, prev: list[dict], new: dict, tier_new: str) -> None:
    """The previous newest copy of this file (and its manifest) moves to Archive tier. A same-day re-download of changed bytes
    lands on the same blob name: the old bytes are then a blob version, and that version is the one moved."""
    if tier_new != "Cool":
        return
    for r in prev:
        if r.get("tier") != "Cool" or (r["blob"] == new["blob"] and r.get("version_id") == new.get("version_id")):
            continue
        same = r["blob"] == new["blob"]
        if not same and str(r["day"]) == str(new["day"]) and r["name"] != new["name"]:
            continue            # one set of files (exportdockets-1996 ... -2026), not older copies of this one: 2026-12-24
        for b in ((r["blob"],) if same else (r["blob"], r["blob"] + ".manifest.json")):
            try:
                st.set_tier(b, "Archive", tags=_tags("archive", r["source"]), version_id=r.get("version_id") if same else None)
            except Exception:
                pass
        index().update(r["blob"], version_id=r.get("version_id") if same else None, tier="Archive")


def _latest_summary(source: str) -> dict:
    newest: dict[str, dict] = {}
    for r in index().find(source=source):
        newest.setdefault(r["slot"], r)
    keep = ("name", "blob", "url", "size", "sha256", "etag", "last_modified", "fetched_at", "loader_version")
    return {"source": source, "updated_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "files": [{k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in r.items() if k in keep} for r in newest.values()]}


# ---------------------------------------------------------------- restore (--from-archive)
class NotArchived(Exception):
    pass


class Rehydrating(Exception):
    pass


def lookup(source: str, *, name: str | None = None, url: str | None = None, date: str = "latest") -> dict:
    rows = []
    if name:
        rows = index().find(source=source, dest_name=name) or index().find(source=source, name=name)
    elif url:
        rows = index().find(source=source, url=url)
    if date and date != "latest":
        rows = [r for r in rows if str(r["day"]) == date]
    if not rows:
        raise NotArchived(f"{source}/{name or url} ({date}) is not in the raw archive")
    return rows[0]


def _is_old_version(rec: dict) -> bool:
    """True when a newer upload replaced this row's bytes under the same blob name (so these bytes are a blob version)."""
    return any(r["blob"] == rec["blob"] and r.get("version_id") != rec.get("version_id") and r["fetched_at"] > rec["fetched_at"]
               for r in index().find(source=rec["source"], slot=rec["slot"]))


def restore(source: str, dest, *, name: str | None = None, url: str | None = None, date: str = "latest", status=print,
            sleep=time.sleep, poll: int = 120, max_wait_h: float = 30) -> Path:
    """Bring one archived file back to dest (a path). Archive-tier blobs are rehydrated first (hours): the operator is told, and the
    call waits (or raises Rehydrating when FURP_RAW_NOWAIT=1). The result is checked against the recorded SHA-256."""
    st = store()
    if st is None:
        raise NotArchived("raw archive is not configured (FURP_RAW_CONNECTION_STRING)")
    rec = lookup(source, name=name, url=url, date=date)
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    blob = rec["blob"]
    ver = rec.get("version_id") if rec.get("tier") == "Archive" and _is_old_version(rec) else None
    p = st.props(blob, version_id=ver) if ver else st.props(blob)
    if p is None:
        raise NotArchived(f"blob {blob} is missing from the container")
    if p["tier"] == "Archive":
        if not p.get("archive_status"):
            st.set_tier(blob, "Cool", rehydrate=True, version_id=ver)
            status(f"raw archive: {blob} is in Archive tier; rehydrating it now (standard priority takes up to ~15 hours)")
        waited = 0.0
        while True:
            p = st.props(blob, version_id=ver) if ver else st.props(blob)
            if p["tier"] != "Archive":
                break
            if os.environ.get("FURP_RAW_NOWAIT") == "1" or waited > max_wait_h * 3600:
                raise Rehydrating(f"{blob} is rehydrating ({p.get('archive_status')}); run the same command again later")
            status(f"raw archive: waiting for {blob} to rehydrate ({p.get('archive_status')}), {waited / 3600:.1f} h so far")
            sleep(poll)
            waited += poll
    tmp = dest.with_name(dest.name + ".restore")
    st.download(blob, tmp, version_id=ver) if ver else st.download(blob, tmp)
    if rec.get("sha256") and sha256_file(tmp) != rec["sha256"]:
        tmp.unlink(missing_ok=True)
        raise NotArchived(f"{blob}: checksum does not match the manifest")
    os.replace(tmp, dest)
    status(f"raw archive: restored {blob} -> {dest}")
    return dest


# ---------------------------------------------------------------- backfill of files already on disk
SKIP_DIRS = {"lost+found", "dropbox-home", "ingest", "police", "ntee", "xlinks", "parsed", "tmp", "__pycache__"}
SKIP_SUFFIX = (".log", ".part", ".tmp", ".restore", ".lock", ".pyc", ".swp", ".marker")
SKIP_NAMES = {"swapfile2"}
# Folders under a root that hold our own derived/truncated copies, not the files as served (sellers/raw: truncated EDGAR pages).
NOT_ORIGINALS = {("sellers", "raw")}


def skip_dir(name: str) -> bool:
    """Folders that are derived data or scratch, not downloads (wikipedia/extract*, gdelt/parsed, ...)."""
    return name in SKIP_DIRS or name.startswith((".", "extract"))


def iter_files(root: Path):
    for dirpath, dirnames, files in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not skip_dir(d))
        for f in sorted(files):
            if f.endswith(SKIP_SUFFIX) or f in SKIP_NAMES or f.startswith("."):
                continue
            yield Path(dirpath) / f


def _mtime(p: Path) -> float:
    try:
        return p.stat().st_mtime
    except OSError:
        return 0.0


def _volumes(files: list[Path], limit: int) -> list[list[tuple[Path, os.stat_result]]]:
    """Group small files of one folder into tar volumes of at most `limit` bytes (deterministic: sorted by name)."""
    vols, cur, size = [], [], 0
    for f in files:
        try:
            st_ = f.stat()
        except OSError:
            continue
        if cur and size + st_.st_size > limit:
            vols.append(cur)
            cur, size = [], 0
        cur.append((f, st_))
        size += st_.st_size
    if cur:
        vols.append(cur)
    return vols


def backfill(roots: list[str], *, rate_mb: float = 40, dry_run: bool = False, only: str | None = None, status=print,
             tar_threshold: int = 200, small_cutoff: int = 5 * 1024 * 1024, tar_limit: int = 2 * 1024 ** 3,
             quiet_only: bool = True) -> dict:
    """Archive the original files that are already on this host. Source = top folder under the root; nested folders are kept in the
    file name with ~ between the parts, so every blob stays at <source>/<date>/<one name>; the date is the file's mtime; the newest
    copy per slot is Cool, the rest Archive. A folder with more than `tar_threshold` small files (page dumps: 422k EDGAR pages)
    is bundled into tar volumes of <= 2 GB named <folder>.tar or <folder>-partNNN.tar (original file names inside). Throttled to
    rate_mb MB/s; resumable: a file whose hash is already archived is skipped. Oldest first, so the newest copy of each slot is
    uploaded last and stays Cool."""
    import tarfile
    tot = {"files": 0, "bytes": 0, "skipped": 0, "failed": 0, "tars": 0}
    rate = rate_mb * 1e6 if rate_mb else None
    items: list[tuple[str, str, Path | list, float]] = []   # source, name, path or tar volume members, mtime
    for r in roots:
        root = Path(r)
        if not root.is_dir():
            continue
        for top in sorted(p for p in root.iterdir() if p.is_dir() and not skip_dir(p.name)):
            if only and top.name != only:
                continue
            by_dir: dict[Path, list[Path]] = {}
            for f in iter_files(top):
                by_dir.setdefault(f.parent, []).append(f)
            for d, fs in by_dir.items():
                if tuple(d.relative_to(root).parts[:2]) in NOT_ORIGINALS:
                    continue
                small = []
                for f in fs:
                    try:
                        if f.stat().st_size < small_cutoff:
                            small.append(f)
                    except OSError:
                        pass
                bundle = len(small) > tar_threshold
                if bundle:
                    vols = _volumes(small, tar_limit)
                    rel = "~".join(d.relative_to(top).parts) or top.name
                    for i, vol in enumerate(vols, 1):
                        tn = f"{rel}.tar" if len(vols) == 1 else f"{rel}-part{i:03d}.tar"
                        items.append((top.name, tn, vol, max(s.st_mtime for _, s in vol)))
                    small_set = set(small)
                    fs = [f for f in fs if f not in small_set]
                for f in fs:
                    items.append((top.name, "~".join(f.relative_to(top).parts), f, _mtime(f)))
        for f in sorted(p for p in root.iterdir() if p.is_file() and not p.name.startswith(".") and not p.name.endswith(SKIP_SUFFIX)
                        and p.name not in SKIP_NAMES):
            items.append(("misc-" + root.name.strip("/").replace("/", "-"), f.name, f, _mtime(f)))
    items.sort(key=lambda it: it[3])
    for source, name, obj, mtime in items:
        if not dry_run and quiet_only:
            from loader import offpeak          # heavy work waits for the quiet hours (NP_NOW=1 skips)
            offpeak.wait("raw archive backfill", status=status)
        try:
            when = dt.datetime.fromtimestamp(mtime, dt.timezone.utc)
            if isinstance(obj, list):               # a tar volume
                size = sum(s.st_size for _, s in obj)
                tot["tars"] += 1
                if dry_run:
                    tot["bytes"] += size
                    tot["files"] += 1
                    continue
                tmp = Path(os.environ.get("FURP_RAW_TMP", "/bulk")) / f".rawtar-{os.getpid()}.tar"
                try:
                    with tarfile.open(tmp, "w") as tf:
                        for f, _ in obj:
                            tf.add(f, arcname=f.name)
                    sha = sha256_file(tmp)
                    if find_same(source, sha, clean_name(name)):
                        tot["skipped"] += 1
                        continue
                    rec = archive_file(source, tmp, name=name, dest_name=name, fetched_at=when, sha256=sha, kind="backfill-tar",
                                       rate=rate, status=status)
                finally:
                    tmp.unlink(missing_ok=True)
                tot["failed"] += rec is None
                tot["files"] += rec is not None
                tot["bytes"] += size if rec else 0
                continue
            size = obj.stat().st_size
            if dry_run:
                tot["files"] += 1
                tot["bytes"] += size
                continue
            sha = sha256_file(obj)
            if find_same(source, sha, clean_name(name)):
                tot["skipped"] += 1
                continue
            rec = archive_file(source, obj, name=name, dest_name=name, fetched_at=when, sha256=sha, kind="backfill", rate=rate,
                               status=status)
            if rec is None:
                tot["failed"] += 1
            else:
                tot["files"] += 1
                tot["bytes"] += size
        except FileNotFoundError:
            continue
    return tot


# ---------------------------------------------------------------- reports
PRICE = {   # USD, Azure Blob Standard LRS list prices (US West; verify at azure.microsoft.com/pricing/details/storage/blobs)
    "Cool": 0.0152, "Archive": 0.00099, "write_cool_10k": 0.10, "write_archive_10k": 0.11, "read_archive_10k": 5.50,
    "rehydrate_gb": 0.022,
}


def cost_report() -> dict:
    rows = index().all()
    by = {"Cool": 0, "Archive": 0}
    for r in rows:
        by["Cool" if r.get("tier") == "Cool" else "Archive"] += r.get("size") or 0
    gb = {k: v / 1e9 for k, v in by.items()}
    storage = gb["Cool"] * PRICE["Cool"] + gb["Archive"] * PRICE["Archive"]
    nightly_ops = 30 * 40 * 4 / 10000 * PRICE["write_cool_10k"]       # ~40 uploads a day, 4 writes each (file, manifest, latest, tier)
    rehyd = 0.10 * gb["Archive"] * PRICE["rehydrate_gb"] / 12          # a rebuild reading 10% of the Archive set once a year
    return {"files": len(rows), "gb_cool": round(gb["Cool"], 1), "gb_archive": round(gb["Archive"], 1),
            "storage_usd_month": round(storage, 2), "operations_usd_month": round(nightly_ops, 2),
            "rehydration_usd_month_amortised": round(rehyd, 2), "one_time_backfill_write_usd": round(len(rows) * 2 / 10000 * PRICE["write_archive_10k"], 2),
            "monthly_total_usd": round(storage + nightly_ops + rehyd, 2)}


LIFECYCLE = {"rules": [
    {"enabled": True, "name": "tag-archive-to-archive", "type": "Lifecycle", "definition": {
        "filters": {"blobTypes": ["blockBlob"], "blobIndexMatch": [{"name": "policy", "op": "==", "value": "archive"}]},
        "actions": {"baseBlob": {"tierToArchive": {"daysAfterModificationGreaterThan": 0}}}}},
    {"enabled": True, "name": "old-versions-to-archive", "type": "Lifecycle", "definition": {
        "filters": {"blobTypes": ["blockBlob"], "prefixMatch": ["furp-raw/"]},
        "actions": {"version": {"tierToArchive": {"daysAfterCreationGreaterThan": 0}}}}}]}


def main(argv: list[str]) -> int:
    cmd = argv[0] if argv else "status"
    rest = argv[1:]

    def opt(flag, default=None):
        return rest[rest.index(flag) + 1] if flag in rest else default

    if cmd == "status":
        rows = index().all()
        by: dict[str, list] = {}
        for r in rows:
            by.setdefault(r.get("tier") or "?", []).append(r.get("size") or 0)
        print(f"archive: {len(rows):,} files, " + ", ".join(f"{t} {sum(v) / 1e9:,.1f} GB ({len(v):,})" for t, v in sorted(by.items())))
        print(f"failures (24 h): {len(index().failures(24))}")
    elif cmd == "ls":
        rows = index().all()
        if rest:
            for r in sorted((x for x in rows if x["source"] == rest[0]), key=lambda x: (x["slot"], str(x["day"]))):
                print(f"{r['day']}  {r['tier']:8} {(r['size'] or 0) / 1e6:>10,.1f} MB  {r['name']}")
        else:
            agg: dict[str, list[int]] = {}
            for r in rows:
                a = agg.setdefault(r["source"], [0, 0])
                a[0] += 1
                a[1] += r.get("size") or 0
            for s, (n, b) in sorted(agg.items()):
                print(f"{s:28} {n:6,} files {b / 1e9:>9,.2f} GB")
    elif cmd == "backfill":
        roots = [rest[i + 1] for i, a in enumerate(rest) if a == "--root"] or ["/bulk", "/data/raw"]
        print(backfill(roots, rate_mb=float(opt("--rate", 40)), dry_run="--dry-run" in rest, only=opt("--only")))
    elif cmd == "retry":
        n = 0
        for r in index().failures(24 * 14):
            p = Path(r.get("local_path") or "")
            if p.is_file():
                index().delete_failed(r["blob"])
                if archive_file(r["source"], p, url=r["url"], name=r["name"], dest_name=r["dest_name"], etag=r["etag"],
                                last_modified=r["last_modified"], fetched_at=r["fetched_at"], kind=r["kind"] or "download"):
                    n += 1
                    if r["kind"] == "response" and p.name.startswith("tmp") and p.suffix == ".raw":
                        p.unlink()          # fetch.archive_bytes kept it only for this retry
        print(f"retried: {n} uploaded")
    elif cmd == "check":
        f = index().failures(24)
        for r in f:
            print(f"raw archive upload failed: {r['blob']}: {r['error']}", file=sys.stderr)
        print(f"raw archive check: {len(f)} failures in the last 24 h")
    elif cmd == "restore":
        if len(rest) < 2:
            print(__doc__)
            return 2
        try:
            restore(rest[0], Path(opt("--to", ".")) / rest[1], name=rest[1], date=opt("--date", "latest"))
        except Rehydrating as e:
            print(e)
            return 75
    elif cmd == "cost":
        print(json.dumps(cost_report(), indent=1))
    elif cmd == "lifecycle":
        p = Path("/tmp/furp-raw-lifecycle.json")
        p.write_text(json.dumps(LIFECYCLE))
        return subprocess.run(["az", "storage", "account", "management-policy", "create", "--account-name",
                               os.environ.get("FURP_RAW_ACCOUNT", "furprawarchive"), "-g", "np-explorer-us", "--policy", f"@{p}"]).returncode
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
