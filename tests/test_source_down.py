"""A source outage is not a failure: the data stays, it is tried again, and only three days make it STUCK or a REPEAT (owner, 2026-12-28 and 30)."""
import datetime as dt
import subprocess
import zipfile
from pathlib import Path

import pytest
import requests

from loader import datasets, fetch, source

ROOT = Path(__file__).resolve().parent.parent
SRC = subprocess.run(["sed", "-n", "/^src() {/,/^}/p", str(ROOT / "scripts/nightly.sh")], capture_output=True, text=True).stdout


def test_what_is_the_sources_doing_and_what_is_ours():
    for e in (source.SourceDown("x"), fetch.FetchError("u: HTTP 500"), requests.HTTPError("503"), requests.ConnectionError(), ConnectionResetError(),
              zipfile.BadZipFile("x"), OSError("https://x.gov/a: HTTP 502")):
        assert source.is_down(e), e
    for e in (KeyError("col"), RuntimeError("the new table is empty"), OSError(28, "No space left on device"), fetch.RobotsDisallowed("x"),
              fetch.FetchError("x: busy with another transfer (interactive request not queued)")):
        assert not source.is_down(e), e


def test_an_empty_tiny_or_html_file_never_replaces_the_good_one(tmp_path):
    good, part = tmp_path / "a.zip", tmp_path / "a.zip.part"
    good.write_bytes(b"good")
    for body, last in ((b"", 0), (b"PK" + b"x" * 1000, 5_000_000), (b"<!DOCTYPE html><p>Down for maintenance", 0)):
        part.write_bytes(body)
        with pytest.raises(source.SourceDown):
            fetch.refuse_bad(part, len(body), {"size": last}, good, "https://x.gov/a.zip")
        assert good.read_bytes() == b"good" and not part.exists()
    part.write_bytes(b"PK" + b"x" * 1000)
    fetch.refuse_bad(part, 1002, {"size": 5_000_000}, good, "https://x.gov/day.zip", varies=True)       # a daily change file
    fetch.refuse_bad(part, 1002, {"size": 1100}, good, "https://x.gov/a.zip")
    assert part.exists()


def test_several_sources_one_down(capsys):
    p = source.Problems("gov payroll", lambda s: None)
    p.add("gov_pa", fetch.FetchError("https://p.gov/all?key=SECRET: gave up after 5 tries (HTTP 500)"))
    assert (p.code(0), p.code(5)) == (75, 0)
    err = capsys.readouterr().err
    assert err.startswith("source down: gov_pa") and "SECRET" not in err
    p.add("gov_x", KeyError("salary"))
    assert p.code(5) == 1


def run_src(tmp_path, code):
    sh = SRC + f"""src "cups" python3 -c '{code}' && echo BOARDS\necho "rc $?"\n"""
    r = subprocess.run(["sh", "-c", sh], cwd=tmp_path, capture_output=True, text=True)
    return r.stdout, r.stderr


def test_the_nightly_says_source_down_and_not_failed(tmp_path):
    out, err = run_src(tmp_path, 'import sys; print("source down: x.gov HTTP 500", file=sys.stderr); sys.exit(1)')
    assert "cups: source down, data unchanged, will retry: x.gov HTTP 500" in err and "failed" not in err and out == "rc 75\n"
    out, err = run_src(tmp_path, 'import sys; print("source down: b HTTP 500", file=sys.stderr)')           # the other sources brought rows
    assert "will retry" in err and out.startswith("BOARDS")
    out, err = run_src(tmp_path, "raise KeyError(1)")
    assert "cups failed (exit 1): KeyError: 1" in err and "rc 1" in out
    assert run_src(tmp_path, "raise SystemExit(10)")[1] == ""                                             # the UK loaders: changed


def test_the_site_check_does_not_count_it(tmp_path):
    import importlib.util
    spec = importlib.util.spec_from_file_location("health_sd", ROOT / "scripts/health.py")
    h = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(h)
    log = tmp_path / "nightly.log"
    log.write_text(h.NIGHTLY_MARK + "x ===\ngov payroll gov_pa: source down, data unchanged: HTTPError: 500\nsource down: gov_pa (HTTPError: 500)\n"
                   "gov payroll: source down, data unchanged, will retry: gov_pa (HTTPError: 500)\n")
    assert [c.what for c in h.check_loads(log) if not c.ok and c.key.startswith("load ")] == []


class Down:
    def __init__(self, *rows):
        self.rows, self.q = rows, ""

    def execute(self, q, a=None):
        self.q = q
        return self

    def fetchall(self):
        return list(self.rows) if "downs" in self.q else []


def test_a_note_until_the_third_day_then_a_repeat():
    """Owner, 2026-12-30: "don't mark a source-down as STUCK until it's been down 3+ days"."""
    conn = Down(("gov payroll", {"gov_pa": {"since": _ago(2.9), "texted": False}, "gov_tx": {"since": _ago(3), "texted": True}}, "HTTP 500"))
    assert datasets.down_lines(conn, NOW) == ["gov payroll gov_pa: source down, data unchanged, will retry (HTTP 500)"]
    assert datasets.repeats(conn, NOW) == ["gov payroll gov_tx: source down 3 days, data unchanged, still retrying (HTTP 500)"]


def test_the_site_check_says_stuck_only_from_the_third_day():
    import importlib.util
    spec = importlib.util.spec_from_file_location("health_sk", ROOT / "scripts/health.py")
    h = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(h)
    ago = lambda d: (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=d)).isoformat()      # noqa: E731
    row = lambda d: Down(("gov payroll", {"gov_pa": {"since": ago(d), "texted": True}}, "HTTP 500"))      # noqa: E731
    young, old = h.check_sources(row(1)), h.check_sources(row(4))
    subject, text = h.report(young, {}, young)
    assert "STUCK" not in subject + text and "all 1 checks passed" in subject
    subject, text = h.report(old, {}, old, h.update_state({}, old, dt.date.today()))
    assert subject.startswith("1 STUCK since " + ago(4)[:10]) and "Source down: gov payroll gov_pa: down 4 days" in text
    assert not old[0].urgent and h.plan(old) == []                                    # no text and no repair from here
    s = importlib.util.spec_from_file_location("daily_sk", ROOT / "scripts/daily_text.py")
    d = importlib.util.module_from_spec(s)
    s.loader.exec_module(d)
    assert d.plain_stuck(text, {}, dt.date.today()) == []                             # the 7:10 text says it once, by itself


def test_every_load_can_be_found_again_and_fsis_is_never_retried():
    sh = (ROOT / "scripts/nightly.sh").read_text()
    for d in datasets.DATASETS:
        if d.step and d.step != "federal awards":
            assert f'src "{d.step}" ' in sh, d.step
    assert "fsis recalls" in datasets.NO_RETRY


def test_a_loader_that_dies_of_an_outage_prints_one_line():
    r = subprocess.run(["python3", "-c", "import sys; sys.path.insert(0, '.')\nfrom loader import source\nsys.excepthook = source.hook\n"
                        "raise source.SourceDown('x.gov sent an empty file')"], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 1 and r.stderr == "source down: x.gov sent an empty file\n"


NOW = dt.datetime(2026, 12, 30, 12, tzinfo=dt.timezone.utc)


def _ago(days):
    return (NOW - dt.timedelta(days=days)).isoformat()


def test_each_source_has_its_own_count_of_days():
    before = {"gov_pa": {"since": _ago(2), "texted": False}, "gov_tx": {"since": _ago(5), "texted": True}}
    after = datasets.outages(before, ["gov_pa", "gov_ny"], NOW)
    assert after == {"gov_pa": before["gov_pa"], "gov_ny": {"since": NOW.isoformat(), "texted": False}}      # Texas answered: forgotten


def test_a_text_only_after_three_days_and_once():
    outs = {"gov_pa": {"since": _ago(4.5), "texted": False}, "gov_tx": {"since": _ago(9), "texted": True}, "gov_ny": {"since": _ago(2.9), "texted": False}}
    conn = Down(("gov payroll", outs, ""), ("sbir", {"sbir": {"since": _ago(3.1), "texted": False}}, ""))
    assert [said for _, _, said in datasets.long_down(conn, NOW)] == [
        "gov payroll gov_pa: source down 4 days, our data unchanged, still retrying", "sbir: source down 3 days, our data unchanged, still retrying"]


def test_every_source_that_is_down_is_named_however_many(capsys):
    p = source.Problems("x", lambda s: None)
    for i in range(30):
        p.add(f"state_{i}", source.SourceDown("no answer " * 20))
    assert p.code(False) == source.EXIT
    out = next(x for x in capsys.readouterr().err.splitlines() if x.startswith(source.OUT))
    assert out.removeprefix(source.OUT).split("; ") == [f"state_{i}" for i in range(30)]


def test_tried_again_every_12_hours():
    assert datasets.RETRY_HOURS == 12 and "20 * * * *" in (ROOT / "deploy/cron/np-source-retry").read_text()


def test_no_text_for_a_clean_summary_or_a_site_that_is_down(tmp_path):
    import importlib.util
    spec = importlib.util.spec_from_file_location("health_nt", ROOT / "scripts/health.py")
    h = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(h)

    def bad(text):
        log = tmp_path / "nightly.log"
        log.write_text(h.NIGHTLY_MARK + "x ===\n" + text)
        return [c.detail for c in h.check_loads(log) if not c.ok and c.key.startswith("load ")]
    assert bad("gov_payroll: 19 rows changed, 0 sources down, 0 failed\ngov_payroll: 0 rows changed, 1 sources down, 0 failed\n"
               "update: 0 filings, 0 holder rows, links +0 -0, 0 failed\n"
               "business registry co: co download failed: https://x.gov/a.csv: HTTP 503\n"
               "sources out: gov_pa\nform5500: no new data in 101 files (dated before ours), skipped\n") == []
    assert bad("gov_payroll: 0 rows changed, 0 sources down, 2 failed\n")                     # ours
    assert bad("business registry ak: ak download failed: https://x.gov/a.csv: HTTP 401\n")   # refused, not down
    assert bad("form5500 failed (exit 1): KeyError: 'EIN'\n") and bad("Traceback (most recent call last):\nValueError: odd\n")
