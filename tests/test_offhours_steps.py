"""One dataset failing in the 2 AM job never stops the ones after it (December 20 to 27, 2026)."""
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load():
    spec = importlib.util.spec_from_file_location("offhours", ROOT / "scripts/offhours.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_the_rest_still_runs_and_the_failure_is_named(monkeypatch, tmp_path):
    m, ran, said = load(), [], []
    monkeypatch.setattr(m, "LOCK_FILE", tmp_path / "l")
    monkeypatch.setattr(m, "log", said.append)
    monkeypatch.setattr(m, "done", lambda k: True)
    monkeypatch.setattr(m, "start_lobbying_crawl", lambda: ran.append("crawl"))
    monkeypatch.setattr(m.db, "connect", lambda **k: (_ for _ in ()).throw(RuntimeError("no database here")))
    from loader import alt_names
    monkeypatch.setattr(alt_names, "build", lambda **k: ran.append("names"))
    monkeypatch.setattr(alt_names, "llm_suggest", lambda **k: ran.append("suggest"))

    def boom():
        raise TimeoutError("statement timeout")
    monkeypatch.setattr(m, "recalls", boom)
    for n in ("fec", "lobbying", "usaspending"):
        monkeypatch.setattr(m, n, lambda n=n: ran.append(n))
    assert m.main() == 1
    assert ran == ["crawl", "names", "suggest", "fec", "lobbying", "usaspending"]
    assert "food recalls failed: TimeoutError: statement timeout" in said and "food recalls" in said[-1]


def test_no_table_the_pages_read_is_truncated():
    assert "TRUNCATE food" not in (ROOT / "loader/recalls.py").read_text().replace("not TRUNCATE", "")
