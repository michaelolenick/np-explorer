"""Group C loaders on the shared polite-fetch helper (loader/fetch.py): no network, fetch is stubbed."""
import json
import re
from pathlib import Path

import pytest

from loader import fetch

ROOT = Path(__file__).resolve().parent.parent
CONVERTED = ["clinicaltrials", "ferc", "puc", "press", "gdelt_parse", "uk_charities", "uk_companies", "gov_payroll",
             "state_files", "business_registry", "virginia_registry", "property_az", "property_pwc", "property_registry", "k12", "tuition",
             "cohort_default", "za_pmg", "za_register", "sellers"]
CONVERTED += [m for m in ("fmcsa", "parcels") if (ROOT / "loader" / f"{m}.py").exists()]     # another agent's new loaders, once committed


class Resp:
    def __init__(self, body=b"{}", status=200, headers=None):
        self.content, self.status_code, self.headers = body, status, headers or {}
        self.cookies = {}

    @property
    def text(self):
        return self.content.decode()

    def json(self):
        return json.loads(self.content)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


@pytest.mark.parametrize("mod", CONVERTED)
def test_no_private_user_agent_or_email(mod):
    src = (ROOT / "loader" / f"{mod}.py").read_text()
    assert not re.search(r"[\w.+-]+@[\w-]+\.(org|com|edu)", src), f"{mod} still hardcodes an email address"
    assert "from loader import" in src and "fetch" in src


@pytest.mark.parametrize("mod", [m for m in CONVERTED if m != "business_registry"])
def test_no_direct_network_calls_left(mod):
    src = (ROOT / "loader" / f"{mod}.py").read_text()
    assert not re.search(r"urlopen\(|urlretrieve\(|httpx\.|requests\.(get|post)\(|\"curl\"", src), f"{mod} still talks to the network directly"


def test_clinicaltrials_get_goes_through_fetch(monkeypatch):
    from loader import clinicaltrials as ct
    seen = []
    monkeypatch.setattr(fetch, "get", lambda url, **kw: seen.append((url, kw)) or Resp(b'{"totalStudies": 7}'))
    assert ct.remote_size() == 7
    assert seen[0][0].endswith("/stats/size") and seen[0][1]["crawl"] is False


def test_state_files_failure_is_a_download_failed(monkeypatch, tmp_path):
    from loader import state_files
    monkeypatch.setattr(state_files, "ROOT", tmp_path)

    def boom(*a, **k):
        raise fetch.FetchError("HTTP 403")
    monkeypatch.setattr(state_files.polite, "download", boom)
    with pytest.raises(state_files.DownloadFailed) as e:
        state_files.fetch("ak")
    assert "403" in str(e.value) and not state_files.path("ak").exists()


def test_state_files_deferred_is_nothing_new(monkeypatch, tmp_path, capsys):
    from loader import state_files
    monkeypatch.setattr(state_files, "ROOT", tmp_path)
    monkeypatch.setattr(state_files.polite, "download", lambda *a, **k: fetch.Result(None, "deferred"))
    state_files.fetch("ia")
    assert "deferred" in capsys.readouterr().out


def test_parcels_stamps_use_fetch(monkeypatch):
    parcels = pytest.importorskip("loader.parcels")
    def fake_get(url, **kw):
        if "views" in url:
            return Resp(b'{"rowsUpdatedAt": 123}')
        return Resp(b'{"rows": [{"c": 5, "m": "2026-01-01"}]}')
    monkeypatch.setattr(fetch, "get", fake_get)
    monkeypatch.setattr(fetch, "head", lambda url, **kw: {"last-modified": "Wed, 16 Dec 2026 10:00:00 GMT", "content-type": "application/zip"})
    st = parcels.stamps()
    assert st["nyc"] == "123" and st["phl"] == "5|2026-01-01" and st["hcad"].endswith("GMT")


def test_gdelt_fetch_404_is_none_and_200_is_bytes(monkeypatch):
    from loader import gdelt_parse as gp
    monkeypatch.setattr(gp.polite, "get", lambda url, **kw: Resp(b"", 404))
    assert gp.fetch("http://x/y.zip") is None
    monkeypatch.setattr(gp.polite, "get", lambda url, **kw: Resp(b"zipbytes"))
    assert gp.fetch("http://x/y.zip") == b"zipbytes"


def test_puc_get_wraps_fetch_errors(monkeypatch):
    from loader import puc
    monkeypatch.setattr(fetch, "FROM_ARCHIVE", None)
    monkeypatch.setattr(fetch, "get", lambda *a, **k: (_ for _ in ()).throw(fetch.RobotsDisallowed("no")))
    with pytest.raises(RuntimeError):
        puc.get("https://example.org/x")


def test_uk_charities_download_maps_results(monkeypatch, tmp_path):
    from loader import uk_charities as uc
    monkeypatch.setattr(uc, "RAW", tmp_path)
    monkeypatch.setattr(uc, "FILES", ["charity"])
    monkeypatch.setattr(uc, "ensure_schema", lambda conn: None)
    calls = []

    class Conn:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, sql, params=None):
            calls.append(sql.split()[0])
            class C:
                def fetchone(self_): return None
            return C()
        def commit(self): pass
    monkeypatch.setattr(uc.db, "connect", lambda: Conn())
    monkeypatch.setattr(uc.fetch, "download", lambda *a, **k: fetch.Result(None, "deferred"))
    assert uc.download() == 0
