"""Polite fetch + raw archive (loader/fetch.py, loader/rawarchive.py). A local HTTP server and a folder standing in for the blob
container: no Azure, no real government site, no shared database (the index is in memory)."""
import datetime as dt
import http.server
import os
import threading

import pytest

from loader import fetch, rawarchive


class Handler(http.server.BaseHTTPRequestHandler):
    body = b"hello world" * 1000
    etag = '"v1"'
    honor_conditional = True
    fail_first = 0          # answer 429 this many times first
    hits: list = []
    seen_ua: list = []

    def log_message(self, *a):
        pass

    def do_HEAD(self):
        self.do_GET(head=True)

    def do_GET(self, head=False):
        cls = type(self)
        cls.seen_ua.append(self.headers.get("User-Agent"))
        cls.hits.append((self.command, self.path, self.headers.get("If-None-Match")))
        if self.path == "/robots.txt":
            data = b"User-agent: *\nDisallow: /private\n"
            self.send_response(200); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data); return
        if cls.fail_first > 0:
            cls.fail_first -= 1
            self.send_response(429); self.send_header("Retry-After", "7"); self.send_header("Content-Length", "0"); self.end_headers(); return
        if cls.honor_conditional and self.headers.get("If-None-Match") == cls.etag:
            self.send_response(304); self.end_headers(); return
        self.send_response(200)
        self.send_header("ETag", cls.etag)
        self.send_header("Last-Modified", "Wed, 16 Dec 2026 10:00:00 GMT")
        self.send_header("Content-Length", str(len(cls.body)))
        self.send_header("Content-Disposition", 'attachment; filename="orig_name.zip"')
        self.end_headers()
        if not head:
            self.wfile.write(cls.body)


@pytest.fixture
def srv(monkeypatch, tmp_path):
    Handler.body, Handler.etag, Handler.honor_conditional, Handler.fail_first = b"hello world" * 1000, '"v1"', True, 0
    Handler.hits, Handler.seen_ua = [], []
    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    host = f"127.0.0.1:{s.server_address[1]}"
    monkeypatch.setattr(fetch, "STATE_DIR", tmp_path / "fetchstate")
    monkeypatch.setitem(fetch.HOSTS, host, {"interval": 0.0})
    sleeps = []
    monkeypatch.setattr(fetch, "_sleep", lambda s_: sleeps.append(s_))
    store = rawarchive.LocalStore(tmp_path / "container")
    monkeypatch.setattr(rawarchive, "_store", store)
    monkeypatch.setattr(rawarchive, "_store_set", True)
    monkeypatch.setattr(rawarchive, "_index", rawarchive.MemoryIndex())
    monkeypatch.setattr(fetch, "FROM_ARCHIVE", None)
    monkeypatch.delenv("NP_NOW", raising=False)
    s.base = f"http://{host}"
    s.store, s.sleeps, s.tmp = store, sleeps, tmp_path
    yield s
    s.shutdown()


def test_first_download_is_archived_with_manifest(srv):
    r = fetch.download(srv.base + "/data/file.zip", srv.tmp / "raw" / "file.zip", source="t_src", status=lambda *_: None)
    assert r.status == "downloaded" and r.changed and (srv.tmp / "raw" / "file.zip").read_bytes() == Handler.body
    rec = rawarchive.index().find(source="t_src")[0]
    assert rec["blob"] == f"t_src/{dt.datetime.now(dt.timezone.utc):%Y-%m-%d}/orig_name.zip"   # the name the server gave it
    assert srv.store.get_bytes(rec["blob"]) == Handler.body
    import json
    m = json.loads(srv.store.get_bytes(rec["blob"] + ".manifest.json"))
    assert m["url"].endswith("/data/file.zip") and m["sha256"] == rec["sha256"] and m["size"] == len(Handler.body)
    assert m["etag"] == '"v1"' and m["last_modified"] and m["loader_version"] and m["fetched_at_utc"].endswith("Z")
    assert srv.store.props(rec["blob"])["tier"] == "Cool"
    assert json.loads(srv.store.get_bytes("t_src/latest.json"))["files"][0]["blob"] == rec["blob"]


def test_user_agent_comes_from_report_to(srv, monkeypatch):
    monkeypatch.setattr("app.config.REPORT_TO", "someone@example.org")
    assert fetch.user_agent() == "FURP.org public-records research (contact: someone@example.org)"
    fetch.get(srv.base + "/x", crawl=False)
    assert Handler.seen_ua[-1] == "FURP.org public-records research (contact: someone@example.org)"


def test_unchanged_is_not_downloaded_again(srv):
    fetch.download(srv.base + "/f.zip", srv.tmp / "f.zip", source="t_src", status=lambda *_: None)
    r = fetch.download(srv.base + "/f.zip", srv.tmp / "f.zip", source="t_src", status=lambda *_: None)
    assert r.status == "unchanged" and not r.changed
    assert Handler.hits[-1][2] == '"v1"'                       # conditional GET sent the ETag
    assert len(rawarchive.index().find(source="t_src")) == 1   # nothing uploaded twice


def test_server_ignoring_conditional_but_same_etag_is_unchanged(srv):
    Handler.honor_conditional = False
    fetch.download(srv.base + "/f.zip", srv.tmp / "f.zip", source="t_src", status=lambda *_: None)
    r = fetch.download(srv.base + "/f.zip", srv.tmp / "f.zip", source="t_src", status=lambda *_: None)
    assert r.status == "unchanged"
    assert len(rawarchive.index().find(source="t_src")) == 1


def test_newer_copy_moves_previous_to_archive_tier(srv, monkeypatch):
    real = rawarchive.archive_file
    monkeypatch.setattr(rawarchive, "archive_file", lambda *a, **k: real(*a, **{**k, "day": "2026-12-01"}))
    fetch.download(srv.base + "/f.zip", srv.tmp / "f.zip", source="t_src", status=lambda *_: None)
    monkeypatch.setattr(rawarchive, "archive_file", real)
    first = rawarchive.index().find(source="t_src")[0]
    Handler.body, Handler.etag = b"new content" * 50, '"v2"'
    r = fetch.download(srv.base + "/f.zip", srv.tmp / "f.zip", source="t_src", status=lambda *_: None)
    assert r.status == "downloaded"
    rows = rawarchive.index().find(source="t_src")
    assert len(rows) == 2
    assert rows[0]["tier"] == "Cool" and rows[1]["tier"] == "Archive"
    assert srv.store.props(first["blob"])["tier"] == "Archive" and srv.store.props(first["blob"] + ".manifest.json")["tier"] == "Archive"


def test_same_hash_different_etag_is_not_uploaded_again(srv):
    fetch.download(srv.base + "/f.zip", srv.tmp / "f.zip", source="t_src", status=lambda *_: None)
    Handler.etag = '"v2"'                                       # republished, identical bytes
    r = fetch.download(srv.base + "/f.zip", srv.tmp / "f.zip", source="t_src", status=lambda *_: None)
    assert r.status == "unchanged"
    assert len(rawarchive.index().find(source="t_src")) == 1


def test_missing_local_file_is_restored_from_archive(srv):
    p = srv.tmp / "f.zip"
    fetch.download(srv.base + "/f.zip", p, source="t_src", status=lambda *_: None)
    p.unlink()
    n = len(Handler.hits)
    r = fetch.download(srv.base + "/f.zip", p, source="t_src", status=lambda *_: None)
    assert r.status == "restored" and p.read_bytes() == Handler.body
    assert [h for h in Handler.hits[n:] if h[0] == "GET"][0][2] == '"v1"'     # one conditional request, 304, no body


def test_from_archive_flag_never_touches_the_network(srv, monkeypatch):
    p = srv.tmp / "f.zip"
    fetch.download(srv.base + "/f.zip", p, source="t_src", status=lambda *_: None)
    p.unlink()
    argv = ["prog", "download", "--from-archive", "latest", "load"]
    assert fetch.cli_init(argv) == "latest" and argv == ["prog", "download", "load"]
    n = len(Handler.hits)
    r = fetch.download(srv.base + "/f.zip", p, source="t_src", status=lambda *_: None)
    assert r.status == "restored" and p.read_bytes() == Handler.body and len(Handler.hits) == n
    argv2 = ["prog", "--from-archive=2020-01-01"]
    fetch.cli_init(argv2)
    assert fetch.FROM_ARCHIVE == "2020-01-01" and argv2 == ["prog"]
    with pytest.raises(rawarchive.NotArchived):
        fetch.download(srv.base + "/f.zip", p, source="t_src", status=lambda *_: None)


def test_rehydrates_archive_tier_and_says_so(srv):
    p = srv.tmp / "f.zip"
    fetch.download(srv.base + "/f.zip", p, source="t_src", status=lambda *_: None)
    blob = rawarchive.index().find(source="t_src")[0]["blob"]
    srv.store.set_tier(blob, "Archive")
    said = []
    out = rawarchive.restore("t_src", srv.tmp / "back.zip", name="f.zip", status=said.append)
    assert out.read_bytes() == Handler.body and any("rehydrating" in s for s in said)


def test_retry_after_then_success_and_giving_up(srv):
    Handler.fail_first = 2
    r = fetch.get(srv.base + "/x", crawl=False)
    assert r.status_code == 200
    assert len(srv.sleeps) >= 1 and max(srv.sleeps) >= 6.9        # honoured Retry-After: 7
    Handler.fail_first = 99
    with pytest.raises(fetch.FetchError):
        fetch.get(srv.base + "/x", crawl=False)


def test_robots_disallow_blocks_crawl_requests(srv):
    assert fetch.robots_allowed(srv.base + "/public/page")
    with pytest.raises(fetch.RobotsDisallowed):
        fetch.get(srv.base + "/private/page")
    assert not any(h[1] == "/private/page" for h in Handler.hits)


def test_big_file_outside_quiet_hours_is_deferred_unless_np_now(srv, monkeypatch):
    from loader import offpeak
    monkeypatch.setattr(fetch, "BIG_MB", 0.001)
    monkeypatch.setattr(offpeak, "seconds_until_download_quiet", lambda now=None: 20 * 3600.0)
    r = fetch.download(srv.base + "/f.zip", srv.tmp / "f.zip", source="t_src", status=lambda *_: None)
    assert r.deferred and not (srv.tmp / "f.zip").exists()
    monkeypatch.setenv("NP_NOW", "1")
    assert fetch.download(srv.base + "/f.zip", srv.tmp / "f.zip", source="t_src", status=lambda *_: None).status == "downloaded"


def test_big_file_waits_when_quiet_hours_are_near(srv, monkeypatch):
    from loader import offpeak
    monkeypatch.setattr(fetch, "BIG_MB", 0.001)
    waited = []
    state = {"secs": 600.0}
    monkeypatch.setattr(offpeak, "seconds_until_download_quiet", lambda now=None: state["secs"])
    monkeypatch.setattr(offpeak, "wait_download", lambda label, status=print, sleep=None: (waited.append(label), state.update(secs=0.0)))
    r = fetch.download(srv.base + "/f.zip", srv.tmp / "f.zip", source="t_src", status=lambda *_: None)
    assert r.status == "downloaded" and waited


def test_archive_failure_never_loses_the_download(srv, monkeypatch):
    def boom(*a, **k):
        raise OSError("storage down")
    monkeypatch.setattr(srv.store, "put_file", boom)
    said = []
    r = fetch.download(srv.base + "/f.zip", srv.tmp / "f.zip", source="t_src", status=said.append)
    assert r.status == "downloaded" and (srv.tmp / "f.zip").read_bytes() == Handler.body and not r.archived
    assert any("FAILED" in s for s in said) and len(rawarchive.index().failures(1)) == 1
    monkeypatch.undo() if False else None


def test_retry_command_uploads_failed_rows(srv, monkeypatch):
    real = srv.store.put_file
    monkeypatch.setattr(srv.store, "put_file", lambda *a, **k: (_ for _ in ()).throw(OSError("down")))
    fetch.download(srv.base + "/f.zip", srv.tmp / "f.zip", source="t_src", status=lambda *_: None)
    monkeypatch.setattr(srv.store, "put_file", real)
    assert rawarchive.main(["retry"]) == 0
    assert len(rawarchive.index().find(source="t_src")) == 1 and not rawarchive.index().failures(1)


def test_archive_disabled_is_harmless(srv, monkeypatch):
    monkeypatch.setattr(rawarchive, "_store", None)
    r = fetch.download(srv.base + "/f.zip", srv.tmp / "f.zip", source="t_src", status=lambda *_: None)
    assert r.status == "downloaded" and not r.archived


def test_backfill_tiers_dates_and_tar(tmp_path, monkeypatch):
    store = rawarchive.LocalStore(tmp_path / "c")
    monkeypatch.setattr(rawarchive, "_store", store)
    monkeypatch.setattr(rawarchive, "_store_set", True)
    monkeypatch.setattr(rawarchive, "_index", rawarchive.MemoryIndex())
    root = tmp_path / "bulk"
    (root / "src1").mkdir(parents=True)
    old, new = root / "src1" / "data_2026-01-01.csv", root / "src1" / "data_2026-02-01.csv"
    old.write_text("a"); new.write_text("bb")
    os.utime(old, (1767225600, 1767225600)); os.utime(new, (1769904000, 1769904000))      # 2026-01-01, 2026-02-01
    (root / "src1" / "run.log").write_text("skip me")
    (root / "src1" / "pages").mkdir()
    for i in range(210):
        (root / "src1" / "pages" / f"p{i}.json").write_text("{}")
    monkeypatch.setenv("FURP_RAW_TMP", str(tmp_path))
    tot = rawarchive.backfill([str(root)], rate_mb=0, quiet_only=False, status=lambda *_: None)
    assert tot["failed"] == 0 and tot["tars"] == 1
    rows = {r["name"]: r for r in rawarchive.index().all()}
    assert rows["data_2026-01-01.csv"]["tier"] == "Archive" and rows["data_2026-02-01.csv"]["tier"] == "Cool"
    assert rows["data_2026-01-01.csv"]["blob"] == "src1/2026-01-01/data_2026-01-01.csv"
    assert "pages.tar" in rows and "run.log" not in rows
    again = rawarchive.backfill([str(root)], rate_mb=0, quiet_only=False, status=lambda *_: None)
    assert again["files"] == 0 and again["skipped"] >= 2        # resumable: nothing uploaded twice


def test_download_window_is_nights_and_weekends_eastern_plus_quiet_hours():
    from zoneinfo import ZoneInfo
    from loader import offpeak
    C = ZoneInfo("America/Chicago")
    assert offpeak.is_download_quiet(dt.datetime(2026, 12, 16, 1, 30, tzinfo=C))        # Wed 02:30 ET: the nightly cron
    assert offpeak.is_download_quiet(dt.datetime(2026, 12, 16, 21, 0, tzinfo=C))        # Wed 22:00 ET
    assert offpeak.is_download_quiet(dt.datetime(2026, 12, 19, 12, 0, tzinfo=C))        # Saturday
    assert not offpeak.is_download_quiet(dt.datetime(2026, 12, 16, 11, 0, tzinfo=C))    # Wed 12:00 ET
    assert offpeak.seconds_until_download_quiet(dt.datetime(2026, 12, 16, 11, 0, tzinfo=C)) == 7 * 3600   # Wed 12:00 ET -> 19:00 ET


def test_interactive_request_fails_fast_when_host_is_busy(srv):
    import fcntl
    host = srv.base.split("//")[1]
    lk = fetch._HostLock(host)
    with lk:                                   # a bulk transfer holds the host
        import time as _t
        t0 = _t.time()
        with pytest.raises(fetch.FetchError):
            fetch.get(srv.base + "/x", crawl=False, interactive=True)
        assert _t.time() - t0 < 6
    assert fetch.get(srv.base + "/x", crawl=False, interactive=True).status_code == 200
    Handler.fail_first = 1
    with pytest.raises(fetch.FetchError):      # one try, no backoff
        fetch.get(srv.base + "/x", crawl=False, interactive=True)


@pytest.fixture
def box(monkeypatch, tmp_path):
    """A store that, like Azure, refuses to overwrite an archived file."""
    class Strict(rawarchive.LocalStore):
        def put_file(self, blob, src, **kw):
            if (self.props(blob) or {}).get("tier") == "Archive":
                raise RuntimeError("BlobArchived: This operation is not permitted on an archived blob.")
            return super().put_file(blob, src, **kw)
    st = Strict(tmp_path / "c")
    monkeypatch.setattr(rawarchive, "_store", st)
    monkeypatch.setattr(rawarchive, "_store_set", True)
    monkeypatch.setattr(rawarchive, "_index", rawarchive.MemoryIndex())
    monkeypatch.setenv("FURP_RAW_TMP", str(tmp_path))
    return st


def test_a_set_of_yearly_files_is_not_versions_of_one_file(box):
    """2026-12-23: exportdockets-1996 ... -2026 each pushed the one before into Archive, and the day's second run was refused 31 times."""
    for y in (2024, 2025, 2026):
        fetch.archive_bytes("puc_tx", f"exportdockets-{y}.xlsx", f"first {y}".encode())
    assert {t for b, _, t in box.list("puc_tx/2") if "manifest" not in b} == {"Cool"}
    for y in (2024, 2025, 2026):
        assert fetch.archive_bytes("puc_tx", f"exportdockets-{y}.xlsx", f"second {y}".encode())["status"] == "ok"
    assert rawarchive.index().failures(24) == []


def test_an_archived_copy_of_today_is_kept_beside_the_new_one(box):
    a = fetch.archive_bytes("s", "x.json", b"one")
    box.set_tier(a["blob"], "Archive")
    b = fetch.archive_bytes("s", "x.json", b"two")
    assert b["blob"] != a["blob"] and box.get_bytes(a["blob"]) == b"one" and box.get_bytes(b["blob"]) == b"two"


def test_a_failed_response_upload_keeps_its_file_and_retry_sends_it(box, monkeypatch):
    real = box.put_file
    monkeypatch.setattr(box, "put_file", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down")))
    assert fetch.archive_bytes("s", "y.json", b"data") is None
    kept = rawarchive.index().failures(24)[0]["local_path"]
    assert open(kept, "rb").read() == b"data"
    monkeypatch.setattr(box, "put_file", real)
    rawarchive.main(["retry"])
    assert rawarchive.index().failures(24) == [] and not os.path.exists(kept)


def test_a_connection_string_cut_by_the_shell_is_read_from_the_file(monkeypatch):
    import dotenv
    whole = "DefaultEndpointsProtocol=https;AccountName=a;AccountKey=k"
    monkeypatch.setattr(dotenv, "dotenv_values", lambda p: {"FURP_RAW_CONNECTION_STRING": whole})
    monkeypatch.setenv("FURP_RAW_CONNECTION_STRING", "DefaultEndpointsProtocol=https")
    assert rawarchive._connection_string() == whole


def test_an_older_local_copy_is_not_taken_for_the_current_one(tmp_path, monkeypatch):
    """The download history is shared by both servers, the disks are not (2026-12-27: old files were loaded over new rows)."""
    import hashlib
    from loader import fetch, rawarchive
    dest, new = tmp_path / "f.zip", b"new bytes"
    dest.write_bytes(b"old bytes")
    prev = {"sha256": hashlib.sha256(new).hexdigest(), "size": len(new), "dest_name": "f.zip"}
    monkeypatch.setattr(rawarchive, "restore", lambda *a, **k: dest.write_bytes(new))
    r = fetch._unchanged(dest, prev, "https://x.test/f.zip", "x", lambda m: None, True)
    assert r.status == "restored" and dest.read_bytes() == new
    assert fetch._unchanged(dest, prev, "https://x.test/f.zip", "x", lambda m: None, True).status == "unchanged"
