"""Group A loaders go through loader.fetch (no network: fetch.download is stubbed)."""
import importlib
import re
import zipfile
from pathlib import Path

import pytest

from loader import fetch

MODS = ["orangebook", "sbir", "epa", "nhtsa", "ucmr", "fdadevice", "sam", "fcculs", "cms", "gleif", "fara", "form5500",
        "form5500_detail", "maib", "maib_reports", "nhgis", "census"]


@pytest.mark.parametrize("mod", MODS)
def test_no_direct_network(mod):
    src = Path(importlib.import_module(f"loader.{mod}").__file__).read_text()
    assert "urlopen" not in src and "urlretrieve" not in src and "httpx" not in src
    assert not re.search(r'subprocess\.run\(\[\s*"(curl|wget)"', src)
    assert not re.search(r"[\w.]+@[\w-]+\.(org|com)", src)
    assert "from loader import" in src and "fetch" in src


def _stub(monkeypatch, status="downloaded", content=None):
    calls = []

    def fake(url, dest, **kw):
        calls.append((url, Path(dest).name, kw.get("source")))
        dest = Path(dest)
        if status != "deferred":
            dest.parent.mkdir(parents=True, exist_ok=True)
            if content:
                content(dest)
        return fetch.Result(None if status == "deferred" else dest, status, url, last_modified="Mon, 01 Jan 2026 00:00:00 GMT")
    monkeypatch.setattr(fetch, "download", fake)
    return calls


def test_orangebook_download_and_deferred(tmp_path, monkeypatch):
    from loader import orangebook as ob
    monkeypatch.setattr(ob, "RAW", tmp_path)

    def mk(dest):
        with zipfile.ZipFile(dest, "w") as z:
            z.writestr("products.txt", "a~b\n")
    calls = _stub(monkeypatch, "downloaded", mk)
    got = ob.download(status=lambda *_: None)
    assert got and (tmp_path / "products.txt").exists() and calls[0][2] == "orangebook"
    (tmp_path / "products.txt").unlink()
    _stub(monkeypatch, "deferred")
    assert ob.download(status=lambda *_: None) == {}


def test_sbir_semantics(tmp_path, monkeypatch):
    from loader import sbir
    monkeypatch.setattr(sbir, "RAW", tmp_path)
    monkeypatch.setattr(sbir, "published", lambda: "Tue, 01 Dec 2026 10:00:00 GMT")
    monkeypatch.setattr(sbir, "FILE", tmp_path / "award_data_no_abstract.csv")
    _stub(monkeypatch, "deferred")
    assert sbir.download(status=lambda *_: None) is False
    _stub(monkeypatch, "downloaded", lambda d: d.write_text("x"))
    assert sbir.download(status=lambda *_: None) is True
    stamp = tmp_path / "award_data_no_abstract.stamp"
    assert stamp.exists()
    stamp.write_text(sbir.published())            # the copy here is the published one: not fetched again
    calls = _stub(monkeypatch, "downloaded", lambda d: d.write_text("y"))
    assert sbir.download(status=lambda *_: None) is False and not calls


def test_fara_and_maib(tmp_path, monkeypatch, capsys):
    from loader import fara, maib
    monkeypatch.setattr(fara, "RAW", tmp_path / "f")
    calls = _stub(monkeypatch, "downloaded", lambda d: d.write_bytes(b"x"))
    fara.download(status=lambda *_: None)
    assert {c[2] for c in calls} == {"fara"} and len(calls) == 3
    monkeypatch.setattr(maib, "DIR", tmp_path / "m")
    calls = _stub(monkeypatch, "deferred")
    maib.download()
    assert len(calls) == 4 and "deferred" in capsys.readouterr().out
