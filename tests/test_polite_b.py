"""Group B loaders (SEC/IRS/securities/finance/patents) go through loader.fetch. No network: fetch.download / fetch.get are stubbed."""
import json
from pathlib import Path

import pytest

from loader import fetch


def _deferred(url, dest, **kw):
    return fetch.Result(None, "deferred", url)


class _Resp:
    def __init__(self, status=200, body=b"{}", headers=None):
        self.status_code, self.content, self.headers = status, body, headers or {}
        self.text = body.decode("utf-8", "replace")
        self.url = "http://x"

    def json(self):
        return json.loads(self.content)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise IOError(self.status_code)

    def close(self):
        pass

    def iter_content(self, n):
        yield self.content


def test_irs_download_deferred_is_quiet(tmp_path, monkeypatch):
    from loader import irs
    monkeypatch.setattr(fetch, "download", _deferred)
    monkeypatch.setattr(fetch, "head", lambda url, **k: {})
    monkeypatch.setattr(irs, "check_disk", lambda: None)
    with pytest.raises(irs.Deferred):          # nothing local to use yet: loud, so a caller never parses a missing file
        irs.download("https://apps.irs.gov/x.zip", tmp_path / "x.zip")
    (tmp_path / "x.zip").write_bytes(b"old")   # a local copy exists: the run goes on with it
    assert irs.download("https://apps.irs.gov/x.zip", tmp_path / "x.zip") == tmp_path / "x.zip"


def test_sec_bulk_zip_deferred_and_404(tmp_path, monkeypatch):
    from loader import sec_bulk
    monkeypatch.setattr(sec_bulk, "RAW", tmp_path)
    monkeypatch.setattr(fetch, "download", _deferred)
    assert sec_bulk._zip("https://www.sec.gov/files/a.zip", "a.zip") is None

    def nf(url, dest, **kw):
        raise fetch.FetchError(f"{url}: HTTP 404")
    monkeypatch.setattr(fetch, "download", nf)
    assert sec_bulk._zip("https://www.sec.gov/files/a.zip", "a.zip") is None


def test_sec_bulk_api_404_is_none(monkeypatch):
    from loader import sec_bulk
    monkeypatch.setattr(fetch, "get", lambda url, **k: _Resp(404))
    assert sec_bulk._get("https://data.sec.gov/x", crawl=False) is None


def test_s1_get_download_maps_404_and_deferred(tmp_path, monkeypatch):
    from loader import s1
    monkeypatch.setattr(fetch, "download", _deferred)
    assert s1._get("https://www.sec.gov/x", tmp_path / "x.gz") is None

    def nf(url, dest, **kw):
        raise fetch.FetchError(f"{url}: HTTP 404")
    monkeypatch.setattr(fetch, "download", nf)
    assert s1._get("https://www.sec.gov/x", tmp_path / "x.gz") is None


def test_s1_terms_get_limit(monkeypatch):
    from loader import s1_terms
    monkeypatch.setattr(fetch, "get", lambda url, **k: _Resp(200, b"x" * 100))
    assert s1_terms._get("https://www.sec.gov/a", 50) is None
    assert s1_terms._get("https://www.sec.gov/a", 500) == b"x" * 100
    monkeypatch.setattr(fetch, "get", lambda url, **k: _Resp(404))
    assert s1_terms._get("https://www.sec.gov/a") is None


def test_fec_download_deferred(tmp_path, monkeypatch):
    from loader import fec
    monkeypatch.setattr(fec, "RAW", tmp_path)
    monkeypatch.setattr(fetch, "download", _deferred)
    assert fec._download("indiv", 2024) is None


def test_uspto_download_deferred_returns_none(tmp_path, monkeypatch):
    from loader import uspto
    monkeypatch.setenv("USPTO_API_KEY", "k")
    monkeypatch.setattr(uspto, "DATA", tmp_path)
    monkeypatch.setattr(uspto, "count", lambda *a, **k: None)
    monkeypatch.setattr(uspto, "newest", lambda p, n: {"fileReleaseDate": "2026-01-01", "fileDownloadURI": "https://x/y.zip"})
    monkeypatch.setattr(fetch, "download", _deferred)
    assert uspto.download("P", "y.zip") is None


def test_usaspending_download_deferred(tmp_path, monkeypatch):
    from loader import usaspending
    monkeypatch.setattr(usaspending, "RAW", tmp_path)
    monkeypatch.setattr(fetch, "download", _deferred)
    assert usaspending._download("FY2024_All_Contracts_Full_1.zip") is None
    assert usaspending.load_file(2024, "contract", "FY2024_All_Contracts_Full_1.zip") == 0


def test_recalls_deferred_keeps_loaded_rows(tmp_path, monkeypatch):
    from loader import recalls
    monkeypatch.setattr(recalls, "RAW", tmp_path)
    listing = {"results": {"food": {"enforcement": {"partitions": [{"file": "https://download.open.fda.gov/a.json.zip"}]}}}}
    monkeypatch.setattr(fetch, "get", lambda url, **k: _Resp(200, json.dumps(listing).encode()))
    monkeypatch.setattr(fetch, "archive_bytes", lambda *a, **k: None)
    monkeypatch.setattr(fetch, "download", _deferred)
    assert recalls.fetch_fda(lambda m: None) is None
    assert recalls.load(lambda m: None) == 0


def test_regs_key_not_in_url(monkeypatch):
    from loader import regs
    seen = {}

    def get(url, params=None, **k):
        seen.update(url=url, params=params, headers=k.get('headers'))
        return _Resp(200, b'{"data": []}', {})
    monkeypatch.setattr(fetch, "get", get)
    monkeypatch.setattr(regs, "PAUSE", 0)
    assert regs.api("dockets", {"a": 1}) == {"data": []}
    assert "api_key" not in seen["url"] and "api_key" not in seen["params"] and "X-Api-Key" in seen["headers"]


def test_no_private_user_agents():
    root = Path(__file__).resolve().parent.parent / "loader"
    for n in ("irs", "adv", "sec_bulk", "s1", "ex21", "buybacks", "registrations", "pensions", "recalls", "fdic", "regs", "fred", "usasub"):
        text = (root / f"{n}.py").read_text()
        assert "urllib.request" not in text and "urlopen" not in text, n
