"""Sitemaps for every public record page, stored in Azure Blob Storage (account furpstore, container `sitemaps`).

One nightly job (this module, run by scripts/load.py) streams every kind's rows from the database, cuts them into files
of at most 50,000 URLs / 45 MB, gzips them and uploads only the files whose contents changed. The web servers serve
/sitemap.xml and /sitemaps/* by fetching from the container through app/sitemapserve.py behind a one-hour nginx cache,
so every sitemap URL stays on furp.org and the blob address is never exposed.

* Kinds live in loader/smk_*.py (see loader/smkind.py for the SQL contract). Order inside a kind: records with the most
  cross-reference datasets first (xlinks), then a stable key.
* <lastmod> = the later of the record's own date and the date of its newest cross-reference (xlinks.added); records
  with neither get the dataset's load date, never today's date. A new cross-reference therefore changes the record's
  lastmod and its file's contents, and the file is rewritten; unchanged files are not touched.
* /sitemap.xml lists pages and the priority files first, then every child file. An index holds at most 50,000 files;
  beyond that sitemap-2.xml, sitemap-3.xml ... are written (and must be listed in robots.txt and Search Console).
* run() returns the new URLs for loader/indexnow.py.

CLI:  python -m loader.sitemap run [--only kind,kind]   build (SITEMAP_DIR=<dir> writes to a local folder instead of the blob)
      python -m loader.sitemap check [--n 20] [--base http://127.0.0.1:8000]   fetch random listed URLs: 200, no redirect, no noindex
      python -m loader.sitemap counts                   URLs and files by type
"""

from __future__ import annotations

import gzip
import hashlib
import importlib
import io
import json
import os
import random
import re
import sys
from datetime import date, datetime
from xml.sax.saxutils import escape

from app.config import SITE_URL
from loader import db

MAX_URLS = 50000
MAX_BYTES = 45 * 1024 * 1024          # protocol limit is 50 MB uncompressed; stay clear of it
MAX_INDEX = 50000
STATE = "_state/state.json"
GROUPS = ["smk_core", "smk_a", "smk_b", "smk_c"]
PRIORITY_FIRST = ["pages", "priority-org", "priority-funder", "priority-person"]
LATE = {"person"}                      # a re-cluster can renumber many people; their URLs go last to IndexNow
STATIC_PAGES = ["/", "/categories", "/boards", "/schools", "/schools/990s", "/schools/pay", "/schools/student-loans", "/about",
                "/data", "/privacy", "/terms", "/support", "/contact", "/more", "/get-ideas", "/about/news", "/developers",
                "/recalls", "/fara", "/fara/registrants", "/fara/principals", "/fara/people", "/energy", "/energy/puc", "/epa",
                "/epa/cases", "/gleif", "/form5500", "/openpayments", "/pay", "/pay/search", "/today", "/about/daily",
                "/how-to-spot-a-fake", "/nearby", "/deep", "/top", "/student-loans", "/sellers",
                "/how-to-use", "/stories", "/the-wire", "/team", "/team/collective", "/join"]


# ---------------------------------------------------------------- storage

class Store:
    """The `sitemaps` container, or a local folder when SITEMAP_DIR is set (tests, dry runs)."""

    def __init__(self):
        self.dir = os.environ.get("SITEMAP_DIR")
        self._cc = None

    def _container(self):
        if self._cc is None:
            from azure.identity import DefaultAzureCredential, ManagedIdentityCredential
            from azure.storage.blob import ContainerClient
            cred = DefaultAzureCredential() if os.environ.get("BLOB_USE_DEFAULT_CREDENTIAL") else ManagedIdentityCredential()
            self._cc = ContainerClient(os.environ.get("SITEMAP_ACCOUNT_URL", "https://furpstore.blob.core.windows.net"),
                                       os.environ.get("SITEMAP_CONTAINER", "sitemaps"), credential=cred)
        return self._cc

    def put(self, name: str, data: bytes) -> None:
        if self.dir:
            p = os.path.join(self.dir, name)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p + ".tmp", "wb") as f:
                f.write(data)
            os.replace(p + ".tmp", p)
            return
        from azure.storage.blob import ContentSettings
        ctype = "application/gzip" if name.endswith(".gz") else "application/xml" if name.endswith(".xml") else "application/json"
        self._container().upload_blob(name, data, overwrite=True,
                                      content_settings=ContentSettings(content_type=ctype, cache_control="public, max-age=3600"))

    def get(self, name: str) -> bytes | None:
        if self.dir:
            try:
                with open(os.path.join(self.dir, name), "rb") as f:
                    return f.read()
            except OSError:
                return None
        from azure.core.exceptions import ResourceNotFoundError
        try:
            return self._container().download_blob(name).readall()
        except ResourceNotFoundError:
            return None

    def delete(self, name: str) -> None:
        if self.dir:
            try:
                os.remove(os.path.join(self.dir, name))
            except OSError:
                pass
            return
        from azure.core.exceptions import ResourceNotFoundError
        try:
            self._container().delete_blob(name)
        except ResourceNotFoundError:
            pass

    def names(self, prefix: str = "") -> list[str]:
        if self.dir:
            out = []
            for root, _, files in os.walk(self.dir):
                for f in files:
                    out.append(os.path.relpath(os.path.join(root, f), self.dir))
            return [n for n in out if n.startswith(prefix)]
        return [b.name for b in self._container().list_blobs(name_starts_with=prefix)]


# ---------------------------------------------------------------- kinds

def all_kinds():
    kinds, static = [], list(STATIC_PAGES)
    for g in GROUPS:
        try:
            m = importlib.import_module(f"loader.{g}")
        except ModuleNotFoundError as e:
            if e.name != f"loader.{g}":
                raise
            continue
        kinds += getattr(m, "KINDS", [])
        static += getattr(m, "STATIC", [])
    names = [k.name for k in kinds]
    dup = {n for n in names if names.count(n) > 1}
    if dup:
        raise SystemExit(f"duplicate sitemap kinds: {sorted(dup)}")
    return kinds, list(dict.fromkeys(static))


def _wrap(k) -> str:
    """The kind's SQL with the cross-reference counts joined in and richness-tier ordering applied."""
    if k.xkind:
        return (f"SELECT t.*, x.d, coalesce(x.n, 0) FROM ({k.sql}) t "
                f"LEFT JOIN sm_xmax x ON x.kind = {_lit(k.xkind)} AND x.key = t.xkey "
                f"ORDER BY least(coalesce(x.n, 0), 3) DESC, t.sk")
    return f"SELECT t.*, NULL::date, 0 FROM ({k.sql}) t ORDER BY t.sk"


def _lit(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


_FB: dict = {}


def _fallback(conn, k, kinds_state, today) -> date:
    f = k.fallback
    if f and f.lstrip().upper().startswith("SELECT"):
        if f not in _FB:
            _FB[f] = conn.execute(f).fetchone()[0]
        v = _FB[f]
        if isinstance(v, datetime):
            v = v.date()
        if v:
            return min(v, today)
    elif f:
        return min(date.fromisoformat(f), today)
    first = kinds_state.setdefault(k.name, {}).setdefault("first", today.isoformat())
    return date.fromisoformat(first)


# ---------------------------------------------------------------- build

_LOC = re.compile(r"<loc>([^<]+)</loc>")


def _gz(text: str) -> bytes:
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as f:
        f.write(text.encode("utf-8"))
    return buf.getvalue()


def _urlset(entries: list[str]) -> str:
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
            + "".join(entries) + "</urlset>\n")


class _Say:
    phase = ""

    def emit(self, msg):
        print(msg, flush=True)


def run(status=None, only: set[str] | None = None) -> list[str]:
    status = status or _Say()
    status.phase = "sitemap"
    store = Store()
    raw = store.get(STATE)
    state = json.loads(raw) if raw else {}
    prev: dict = state.get("files", {})
    kinds_state: dict = state.get("kinds", {})
    have_previous = bool(prev)
    prev_built = state.get("built", "")
    today = date.today()
    files: dict[str, dict] = {} if not only else {n: v for n, v in prev.items()}
    counts: dict[str, int] = {}
    added: dict[str, list[str]] = {}
    rewritten = [0]

    def emit_file(name, kind, entries, locs, newest):
        body = _urlset(entries)
        sha = hashlib.sha1(body.encode("utf-8")).hexdigest()
        old = prev.get(name)
        if not old or old.get("sha1") != sha:
            data = _gz(body)
            if have_previous and old:
                prior = store.get(name)
                seen = set(_LOC.findall(gzip.decompress(prior).decode("utf-8"))) if prior else set()
                added.setdefault(kind, []).extend(u for u in locs if u not in seen)
            elif have_previous:
                added.setdefault(kind, []).extend(locs)
            store.put(name, data)
            rewritten[0] += 1
        stamp = newest if newest != date.min else (date.fromisoformat(old["lastmod"]) if old and old.get("sha1") == sha else today)
        files[name] = {"sha1": sha, "lastmod": stamp.isoformat(), "n": len(entries), "kind": kind}

    kinds, static = all_kinds()
    with db.connect() as conn:
        if not only:
            _priority(conn, status, emit_file, today, static)
        conn.execute("DROP TABLE IF EXISTS sm_xmax")
        conn.execute("CREATE TEMP TABLE sm_xmax AS SELECT src_kind AS kind, src_key AS key, max(added)::date AS d, "
                     "count(DISTINCT dst_kind) AS n FROM xlinks GROUP BY 1, 2")
        conn.execute("CREATE INDEX ON sm_xmax (kind, key)")
        conn.execute("ANALYZE sm_xmax")
        conn.commit()           # one transaction over the whole hour kept every table read so far locked: lobbying failed at 02:25 every night (2026-12-31)
        for k in kinds:
            if only and k.name not in only:
                continue
            if any(not conn.execute("SELECT to_regclass(%s) IS NOT NULL", (t,)).fetchone()[0] for t in k.requires):
                status.emit(f"sitemap: {k.name} skipped (missing {k.requires})")
                continue
            fb = _fallback(conn, k, kinds_state, today)
            before = rewritten[0]
            n = total = 0
            entries: list[str] = []
            locs: list[str] = []
            size = 0
            newest = date.min

            def flush():
                nonlocal n, entries, locs, size, newest
                if entries:
                    n += 1
                    emit_file(f"{k.name}-{n:05d}.xml.gz", k.name, entries, locs, newest)
                entries, locs, size, newest = [], [], 0, date.min

            try:
                with conn.cursor(name="sm_" + re.sub("[^a-z0-9]", "_", k.name)) as cur:
                    cur.itersize = 20000
                    cur.execute(_wrap(k))
                    for r in cur:
                        p = k.path(r)
                        if not p:
                            continue
                        own, xd = r[-4], r[-2]
                        d = max([x for x in (own, xd) if x and x.year >= 1990], default=fb)
                        d = min(d, today)
                        loc = escape(SITE_URL + p)
                        line = f"<url><loc>{loc}</loc><lastmod>{d.isoformat()}</lastmod></url>\n"
                        if len(entries) >= k.per_file or size + len(line) > MAX_BYTES:
                            flush()
                        entries.append(line)
                        locs.append(loc)
                        size += len(line)
                        newest = max(newest, d)
                        total += 1
                    flush()
                conn.commit()
            except Exception as e:  # noqa: BLE001 - one kind failing must not lose the others; its previous files stay
                status.emit(f"sitemap: {k.name} FAILED, previous files kept ({type(e).__name__}: {str(e)[:200]})")
                for nm, v in prev.items():
                    if v.get("kind") == k.name:
                        files.setdefault(nm, v)
                try:
                    conn.rollback()
                except Exception:  # noqa: BLE001
                    pass
                continue
            counts[k.name] = total
            kinds_state.setdefault(k.name, {})["count"] = total
            store.put(STATE, json.dumps({"files": {**{n: v for n, v in prev.items() if n not in files}, **files},
                                         "kinds": kinds_state, "built": prev_built}, sort_keys=True).encode())
            status.emit(f"sitemap: {k.name}: {total:,} URLs in {n} files, {rewritten[0] - before} rewritten")

    pages_n = len(static)
    if not only:
        _index(store, files, today)
        stale = set(prev) - set(files)
        for name in stale:
            store.delete(name)
    state = {"files": files, "kinds": kinds_state, "built": datetime.now().isoformat(timespec="seconds")}
    store.put(STATE, json.dumps(state, sort_keys=True).encode())
    new = sum(len(v) for v in added.values())
    status.emit(f"sitemap: {len(files)} files, {sum(counts.values()) + pages_n:,} URLs, {rewritten[0]} files rewritten, {new:,} new URLs")
    order = PRIORITY_FIRST + [k.name for k in kinds if k.name not in LATE] + sorted(LATE)
    return [u.replace("&amp;", "&") for k in sorted(added, key=lambda k: order.index(k) if k in order else len(order))
            for u in added[k]]


def _priority(conn, status, emit_file, today, static):
    from app import slugs, top
    emit_file("pages.xml.gz", "pages",
              [f"<url><loc>{escape(SITE_URL + u)}</loc></url>\n" for u in static + _boards_pages()],
              [escape(SITE_URL + u) for u in static + _boards_pages()], date.min)
    try:
        from loader import priority
        priority.build()
    except Exception as e:  # noqa: BLE001 - last night's list stands; the sitemap still builds
        status.emit(f"sitemap: priority pages not rebuilt ({e})")
    if conn.execute("SELECT to_regclass('priority_pages') IS NOT NULL").fetchone()[0]:
        seen: set[str] = set()
        for kind, slug_kind in (("org", "org"), ("funder", "org"), ("person", "person")):
            rows = conn.execute("SELECT ident, name FROM priority_pages WHERE kind = %s ORDER BY rank", (kind,)).fetchall()
            hub = [f"/top/{kind}/{p}" for p, _, _ in top.pages(len(rows))]
            paths = [x for x in hub + [slugs.canonical(slug_kind, i, n) for i, n in rows] if x not in seen]
            seen.update(paths)
            emit_file(f"priority-{kind}.xml.gz", f"priority-{kind}",
                      [f"<url><loc>{escape(SITE_URL + u)}</loc></url>\n" for u in paths],
                      [escape(SITE_URL + u) for u in paths], date.min)


def _boards_pages():
    from app import boards
    return [f"/boards/{b.slug}" for b in boards.visible()]


def _index(store, files, today):
    names = [n for n in files if n == "pages.xml.gz" or n.startswith("priority-")]
    names = sorted(names, key=lambda n: (PRIORITY_FIRST.index(n.split(".")[0]) if n.split(".")[0] in PRIORITY_FIRST else 9, n))
    names += sorted(n for n in files if n not in names)
    chunks = [names[i:i + MAX_INDEX] for i in range(0, len(names), MAX_INDEX)] or [[]]
    for i, chunk in enumerate(chunks, 1):
        out = ['<?xml version="1.0" encoding="UTF-8"?>\n<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n']
        out += [f"<sitemap><loc>{SITE_URL}/sitemaps/{n}</loc><lastmod>{files[n]['lastmod']}</lastmod></sitemap>\n" for n in chunk]
        out.append("</sitemapindex>\n")
        store.put("sitemap.xml" if i == 1 else f"sitemap-{i}.xml", "".join(out).encode())
    if len(chunks) > 1:
        print(f"sitemap: {len(names)} files need {len(chunks)} index files: list sitemap-2.xml ... in robots.txt and Search Console", flush=True)
    store.put("all.xml", store.get("sitemap.xml") or b"")


# ---------------------------------------------------------------- check and counts

def _noindex(headers, html: str) -> bool:
    if "noindex" in headers.get("x-robots-tag", "").lower():
        return True
    return any("noindex" in m.lower() for m in re.findall(r'<meta[^>]+name=["\']robots["\'][^>]*>', html[:60000], re.I))


def check(n: int = 20, base: str = "http://127.0.0.1:8000", per_kind: int = 0, kinds: set[str] | None = None) -> int:
    """Fetch random URLs from different child files; each must be 200, not redirect, not noindex."""
    import httpx
    store = Store()
    state = json.loads(store.get(STATE) or b"{}")
    names = [x for x, v in state.get("files", {}).items() if not kinds or v["kind"] in kinds]
    by_kind: dict[str, list[str]] = {}
    for x in names:
        by_kind.setdefault(state["files"][x]["kind"], []).append(x)
    picks: list[tuple[str, str]] = []
    if per_kind:
        for kind, fs in by_kind.items():
            for f in random.sample(fs, min(len(fs), per_kind)):
                picks.append((kind, f))
    else:
        for f in random.sample(names, min(len(names), n)):
            picks.append((state["files"][f]["kind"], f))
    bad = 0
    tested = 0
    with httpx.Client(base_url=base, timeout=60, follow_redirects=False,
                      headers={"Host": SITE_URL.split("//")[1], "X-Forwarded-Proto": "https", "User-Agent": "FURP sitemap check"}) as c:
        for kind, f in picks:
            data = store.get(f)
            urls = [u.replace("&amp;", "&") for u in _LOC.findall(gzip.decompress(data).decode())]
            url = random.choice(urls)
            path = url.replace(SITE_URL, "")
            try:
                r = c.get(path)
                problem = (f"status {r.status_code} -> {r.headers.get('location', '')}" if r.status_code != 200
                           else "noindex" if _noindex(r.headers, r.text) else "")
            except Exception as e:  # noqa: BLE001
                problem = f"error {type(e).__name__}"
            tested += 1
            if problem:
                bad += 1
            print(("FAIL " if problem else "ok   ") + f"{kind:22} {f:34} {path[:90]} {problem}", flush=True)
    print(f"checked {tested}, failed {bad}")
    return bad


def counts():
    state = json.loads(Store().get(STATE) or b"{}")
    by: dict[str, list[int]] = {}
    for v in state.get("files", {}).values():
        c = by.setdefault(v["kind"], [0, 0])
        c[0] += v["n"]
        c[1] += 1
    for k, (u, f) in sorted(by.items()):
        print(f"{k:28} {u:>12,} URLs {f:>5} files")
    print(f"{'TOTAL':28} {sum(v[0] for v in by.values()):>12,} URLs {sum(v[1] for v in by.values()):>5} files")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    args = sys.argv[2:]
    def opt(name, default=None):
        return args[args.index(name) + 1] if name in args else default
    if cmd == "run":
        o = opt("--only")
        run(only=set(o.split(",")) if o else None)
    elif cmd == "check":
        sys.exit(1 if check(int(opt("--n", 20)), opt("--base", "http://127.0.0.1:8000"), int(opt("--per-kind", 0)),
                            set(opt("--only").split(",")) if opt("--only") else None) else 0)
    elif cmd == "counts":
        counts()
