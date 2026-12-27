"""A failed nightly load reaches the owner the first night, by name (owner, 2026-12-25)."""
import importlib.util
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


health, daily = _load("health"), _load("daily_text")
RUN = """=== nightly run 2026-12-24 07:30 UTC ===
Traceback (most recent call last):
  File "loader/cms.py", line 400, in summarize
psycopg.errors.DependentObjectsStillExist: cannot drop table cms.companies because other objects depend on it
cms: nh_providers 2026-11-01
cms care compare failed (exit 1): psycopg.errors.DependentObjectsStillExist: cannot drop table cms.companies
"""


def _bad(tmp_path, text):
    log = tmp_path / "nightly.log"
    log.write_text(text)
    return log, [c for c in health.check_loads(log) if not c.ok and c.key.startswith("load ")]


def test_a_failed_load_is_one_problem_and_urgent(tmp_path):
    _, bad = _bad(tmp_path, RUN)
    assert [c.key for c in bad] == ["load cms care compare"] and bad[0].urgent


def test_an_unexplained_error_is_still_reported_and_counted_by_itself(tmp_path):
    _, one = _bad(tmp_path, RUN + "Traceback (most recent call last):\nValueError: odd thing 5\n")
    _, two = _bad(tmp_path, RUN + "KeyError: another thing\n")
    a, b = [next(c for c in x if c.key.startswith("load other")) for x in (one, two)]
    assert a.urgent and a.key != b.key


def test_texted_the_first_night_by_name(tmp_path, monkeypatch):
    from app import emergency
    sent = []
    monkeypatch.setattr(emergency, "text", lambda key, message, hours=6: sent.append(message) or True)
    log, _ = _bad(tmp_path, RUN)
    assert health.loads_only(log) == 0
    assert len(sent) == 1 and "cms care compare" in sent[0]
    ok, _ = _bad(tmp_path, "=== nightly run x ===\nall fine\n")
    health.loads_only(ok)
    assert len(sent) == 1


def test_the_morning_text_has_last_nights_failures(tmp_path):
    _, bad = _bad(tmp_path, RUN)
    assert daily.failed_tonight(bad, []) == [
        "cms care compare failed last night: a leaderboard still uses the table being replaced"]
    assert daily.failed_tonight(bad, ["cms care compare stalled 1 night, x"]) == []


def test_the_reason_is_said_in_a_few_words(tmp_path):
    """2026-12-27: seven leaderboards and Alaska's refusal read as eight mysteries, each "tell Claude"."""
    lock = "another loader is already running: funders (lock held on /data/raw/.loader.lock)\n"
    run = "=== nightly run x ===\n" + "".join(f"{lock}{n} boards failed (exit 3): {lock}" for n in ("device", "trials", "sam")) + (
        "business registry ak: ak download failed: https://x.gov/a.CSV: curl exit 0, HTTP 401  (https://x.gov/a.CSV); loading the file already on disk\n")
    _, bad = _bad(tmp_path, run)
    assert daily.failed_tonight(bad, []) == [
        "3 loads (device boards, trials boards, sam boards) failed last night: another load was running and it did not get its turn",
        "business registry ak failed last night: the source site refused us (HTTP 401)"]


def test_reasons():
    from app.load_why import why
    for detail, words in {
            "x failed (exit 1): urllib.error.HTTPError: HTTP Error 503: Service Unavailable": "the source site was down (HTTP 503)",
            "x failed (exit 1): requests.HTTPError: 404 Client Error: Not Found for url": "the source file moved (HTTP 404)",
            "x failed (exit 137): ": "the server ran out of memory",
            "x failed (exit 1): psycopg.OperationalError: FATAL: sorry, too many clients already": "no free database connection",
            "x failed (exit 1): OSError: [Errno 28] No space left on device": "the disk was full",
            "x failed (exit 1): ValueError: odd thing": "error: ValueError: odd thing",
            "x failed (exit 4): ": "stopped with code 4 and no message"}.items():
        assert why(detail) == words, detail


def test_boards_wait_for_the_other_loader(tmp_path):
    """The Sunday funders job held the lock and every board rebuild of that hour gave up at once (December 20 and 27)."""
    load, path, now = _load("load"), tmp_path / "lock", [0.0]
    held = load.take_lock(path, "funders", 0)
    assert held and path.read_text() == "funders"

    def sleep(s):
        now[0] += s
        if now[0] > 100:
            held.close()
    got = load.take_lock(path, "boards", 3600, sleep=sleep, clock=lambda: now[0])
    assert got and 100 < now[0] < 200 and path.read_text() == "boards"
    assert load.take_lock(path, "other", 0) is None and path.read_text() == "boards"
    assert all(load.LOCK_WAIT[c] >= 3600 for c in ("boards", "funders", "colleges")) and "nightly" not in load.LOCK_WAIT


def test_the_check_runs_before_anything_that_waits_for_the_evening():
    sh = (ROOT / "scripts/nightly.sh").read_text()
    first = sh.index("health.py --loads")
    assert sh.count("health.py --loads") == 2 and first < sh.index('src "gdelt daily"') < sh.index('src "xlinks"')


def test_no_loader_drops_a_table_a_leaderboard_reads():
    """UK companies (Dec 18 to 22), then CMS (Dec 24): Postgres refuses the drop, so the load fails every time. Use merge_table or swap_table."""
    boards = "\n".join(p.read_text() for p in (ROOT / "app").glob("*board*.py"))
    for p in (ROOT / "loader").glob("*.py"):
        for t in re.findall(r"DROP TABLE(?: IF EXISTS)? ([a-z_]\w*\.\w+)", p.read_text()):
            if not t.endswith(("_new", "_old")):
                assert not re.search(rf"\b(FROM|JOIN)\s+{re.escape(t)}\b", boards, re.I), f"{p.name} drops {t}"
