"""The nightly-load check (scripts/health.py): a loader's count line is not an error (owner, 2026-11-28)."""
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("health_mod", ROOT / "scripts" / "health.py")
health = importlib.util.module_from_spec(spec)
sys.modules["health_mod"] = health
spec.loader.exec_module(health)


def _other(tmp_path, lines):
    log = tmp_path / "nightly.log"
    log.write_text("\n".join([health.NIGHTLY_MARK + "2026-11-28 07:30 UTC ==="] + lines) + "\n")
    return next(c for c in health.check_loads(log) if c.key.startswith("load other"))


def test_count_lines_with_failed_zero_pass(tmp_path):
    c = _other(tmp_path, ['{"companies": 25, "filings": 25, "built": 0, "cached": 25, "failed": 0, "no_filing": 0}',
                          "{'companies': 1058, 'filings': 1126, 'built': 0, 'cached': 1126, 'failed': 0, 'no_filing': 3}"])
    assert c.ok


def test_a_real_error_still_fails(tmp_path):
    assert not _other(tmp_path, ["Traceback (most recent call last):"]).ok
    assert not _other(tmp_path, ["psycopg.errors.DeadlockDetected: deadlock detected", "Error: boom"]).ok


def test_urgent_check_leads_as_stuck_from_night_one():
    ok = health.Check("a", "fine", True)
    bad = health.Check("signup welcome", "no welcome", False, "3 of 3", kind="data", urgent=True)
    subject, text = health.report([ok, bad], {}, [ok, bad], history={})
    assert "STUCK" in subject and "STUCK (urgent" in text


def test_each_failed_loader_has_its_own_line(tmp_path):
    log = tmp_path / "nightly.log"
    log.write_text("\n".join([health.NIGHTLY_MARK + "2026-12-24 07:30 UTC ===", "cms care compare failed (exit 1): boom", "sam failed (exit 1): ",
                              "raw archive upload failed: puc_tx/2026-12-23/exportdockets-1998.xlsx: ResourceExistsError: refused"]) + "\n")
    bad = {c.key: c for c in health.check_loads(log) if not c.ok and c.key.startswith("load ")}
    assert set(bad) == {"load cms care compare", "load sam", "load raw_archive"}
    assert "1 uploads failed (puc_tx)" in bad["load raw_archive"].detail


def test_puc_age_says_stalled_n_nights():
    assert health.puc_age_check({"TX": 0.2, "FL": 1.1}).ok
    c = health.puc_age_check({"TX": 5.3, "FL": 0.1})
    assert not c.ok and c.urgent and c.detail == "stalled 5 nights: TX"
