"""loader.orangebook update: nothing is read unless the FDA's file is newer; older local files are refused."""
import pytest

from loader import orangebook

OLD, NEW = "Fri, 11 Dec 2026 17:28:09 GMT", "Fri, 08 Jan 2027 17:28:09 GMT"


def test_older_local_file_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(orangebook, "RAW", tmp_path)
    with pytest.raises(RuntimeError):
        orangebook.refuse_old(None)
    (tmp_path / "orangebook.date").write_text(OLD)
    with pytest.raises(RuntimeError):
        orangebook.refuse_old(NEW)
    orangebook.refuse_old(OLD)
