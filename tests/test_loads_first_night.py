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
    assert daily.failed_tonight(bad, []) == ["cms care compare load failed last night, tell Claude"]
    assert daily.failed_tonight(bad, ["cms care compare stalled 1 night, x"]) == []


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
