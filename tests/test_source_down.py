"""A source outage is not a failure: the data stays, it is tried again, and only two nights in a row make it a REPEAT (owner, 2026-12-28)."""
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


def test_one_night_is_a_note_two_are_a_repeat():
    one, two = Down(("nhtsa", 1, "empty file", True)), Down(("nhtsa", 2, "empty file", True))
    assert datasets.down_lines(one) == ["nhtsa: source down, data unchanged, will retry (empty file)"] and datasets.repeats(one) == []
    assert datasets.down_lines(two) == [] and datasets.repeats(two) == ["nhtsa: source down 2 nights in a row, data unchanged, still retrying (empty file)"]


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
