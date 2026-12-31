"""The jobs that failed at the same hour every night (owner, 2026-12-31): order, locks, the download window, and saying why."""
import datetime as dt
import importlib.util
import re
import subprocess
from pathlib import Path

from loader import fetch, form5500, offpeak, source, xref

ROOT = Path(__file__).resolve().parent.parent
SH = (ROOT / "scripts/nightly.sh").read_text()
SRC = re.search(r"^src\(\) \{.*?^\}", SH, re.M | re.S)[0].replace(".venv/bin/python", "true")


def night(tmp_path, code):
    r = subprocess.run(["sh", "-c", SRC + f"\nsrc \"cups\" python3 -c '{code}'\necho \"rc $?\""], cwd=tmp_path, capture_output=True, text=True)
    return r.stdout, r.stderr


def test_a_failure_always_says_why(tmp_path, capsys):
    out, err = night(tmp_path, 'print("cups NY failed: ValueError: bad row"); print("done"); raise SystemExit(1)')
    assert "cups failed (exit 1): cups NY failed: ValueError: bad row" in err and out.endswith("rc 1\n") and "done" in out
    assert "cups failed (exit 1): stopped without printing anything" in night(tmp_path, "raise SystemExit(1)")[1]
    p = source.Problems("property", lambda s: None)
    p.add("NY", RuntimeError("only 5 entities read"))
    assert p.code(0) == 1 and capsys.readouterr().err == "property failed: NY: RuntimeError: only 5 entities read\n"


def test_the_clock_bound_loads_run_early():
    at = [SH.index(f'src "{s}" ') for s in ("irs status", "property", "form5500", "reclass bots", "form adv", "gov payroll")]
    assert at == sorted(at)


def test_a_big_file_waits_for_the_window_and_its_step_runs_then(tmp_path, monkeypatch):
    monkeypatch.setattr(fetch, "DEFERRED", tmp_path / "c" / "d.txt")
    monkeypatch.setattr(offpeak, "seconds_until_download_quiet", lambda now=None: 11 * 3600)
    monkeypatch.delenv("NP_NOW", raising=False)
    monkeypatch.setenv("NP_STEP", "form5500")
    for _ in (1, 2):
        assert fetch._offpeak("a.zip", 200_000_000, lambda s: None) == "defer"
    assert fetch.DEFERRED.read_text() == "form5500\n"
    monkeypatch.setattr(offpeak, "is_download_quiet", lambda now=None: False)
    assert fetch.take_deferred() == []
    monkeypatch.setattr(offpeak, "is_download_quiet", lambda now=None: True)
    assert fetch.take_deferred() == ["form5500"] and fetch.take_deferred() == []
    assert "take_deferred" in (ROOT / "scripts/retry_sources.sh").read_text()
    assert subprocess.run(["sh", "-n", str(ROOT / "scripts/retry_sources.sh")]).returncode == 0


def test_form5500_goes_on_without_the_big_file(tmp_path, monkeypatch):
    monkeypatch.setattr(form5500, "RAW", tmp_path)
    monkeypatch.setattr(form5500.fetch, "download", lambda url, path, **k: fetch.Result(None, "deferred", url))
    try:
        form5500.fetch_new("F_5500_SF_2019_Latest.zip", 2019)
        raise AssertionError
    except form5500.Later:
        pass
    body = (ROOT / "loader/form5500.py").read_text()
    assert "(not later, changed" in body                         # a night with a file still waiting is not "checked today"


def test_one_sweep_at_a_time_and_no_giving_up(monkeypatch):
    seen = []

    class Lock:
        def close(self):
            seen.append("free")
    monkeypatch.setattr(xref.db, "only_one", lambda name: seen.append(name) or Lock())
    monkeypatch.setattr(xref, "_sweep", lambda **k: seen.append("sweep") or {})
    xref.sweep()
    assert seen == ["xref sweep", "sweep", "free"]
    said = []

    class Conn:
        def execute(self, q, a=None):
            said.append(q)

        def commit(self):
            pass
    xref.refresh_counts(Conn())
    assert said.index("SET lock_timeout = 0") < next(i for i, q in enumerate(said) if "advisory" in q)


def test_the_sitemap_lets_go_after_each_kind():
    body = (ROOT / "loader/sitemap.py").read_text()
    run = body[body.index("def run("):body.index("def _priority(")]
    assert run.count("conn.commit()") == 2 and run.index("conn.commit()") < run.index("for k in kinds:")


def test_one_failure_is_reported_once(tmp_path):
    spec = importlib.util.spec_from_file_location("health_nc", ROOT / "scripts/health.py")
    h = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(h)
    log = tmp_path / "nightly.log"
    log.write_text(h.NIGHTLY_MARK + "x ===\nraw archive: a.zip in 1sTraceback (most recent call last):\nRuntimeError: a.zip broke\n"
                   "cups failed (exit 1): RuntimeError: a.zip broke\nproperty NY failed: ValueError: x\nproperty failed (exit 1): property failed: NY: ValueError: x\n")
    bad = [c.what for c in h.check_loads(log) if not c.ok and c.key.startswith("load ")]
    assert sorted(bad) == ["Nightly load: cups", "Nightly load: property"]
