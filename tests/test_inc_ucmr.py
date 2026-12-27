"""loader.ucmr update: only a newer file is read; older local files are refused."""
import pytest

from loader import ucmr

OLD, NEW = "Thu, 04 Apr 2024 14:05:35 GMT", "Thu, 15 Oct 2026 15:55:20 GMT"


def test_newer():
    assert ucmr.newer({3: OLD, 5: NEW}, {3: OLD, 5: OLD}) == [5]
    assert ucmr.newer({3: OLD}, {3: NEW}) == [] and ucmr.newer({3: OLD}, {}) == [3]


def test_older_local_files_are_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(ucmr, "RAW", tmp_path)
    for n in (3, 4, 5):
        (tmp_path / f"ucmr{n}.stamp").write_text(OLD)
    ucmr.refuse_old({3: OLD})
    with pytest.raises(RuntimeError):
        ucmr.refuse_old({5: NEW})
