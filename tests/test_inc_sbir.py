"""loader.sbir update: a fake SBIR.gov; an unchanged file is not downloaded."""
import pytest

from loader import sbir

OLD, NEW = "Tue, 01 Dec 2026 05:47:23 GMT", "Tue, 08 Dec 2026 05:47:23 GMT"


def test_same_file_is_not_fetched(tmp_path, monkeypatch):
    monkeypatch.setattr(sbir, "RAW", tmp_path)
    monkeypatch.setattr(sbir, "FILE", tmp_path / "a.csv")
    monkeypatch.setattr(sbir, "published", lambda: OLD)
    monkeypatch.setattr(sbir.fetch, "download", lambda *a, **k: pytest.fail("downloaded"))
    (tmp_path / "a.csv").write_text("x")
    (tmp_path / "award_data_no_abstract.stamp").write_text(OLD)
    assert sbir.download() is False
    with pytest.raises(RuntimeError):
        sbir.refuse_old(NEW)
