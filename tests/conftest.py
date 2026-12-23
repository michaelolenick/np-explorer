"""Shared test setup. No test ever reaches a real language model: the fallback list is empty here unless a test
sets LLM_FALLBACK_MODELS itself (tests/test_llm_fallback.py does, with httpx.post replaced)."""
import os

import pytest


@pytest.fixture(autouse=True)
def _no_real_fallback_models(monkeypatch):
    monkeypatch.setenv("LLM_FALLBACK_MODELS", "")        # always empty (a server .env may list real models); tests set their own
    for v in ("AI_PAUSED", "TRANSLATE_VIA", "TRANSLATE_MODEL", "TRANSLATE_FALLBACK", "LLM_SOCIAL_MODELS"):     # the .env on a server sets them; tests choose their own
        monkeypatch.delenv(v, raising=False)
    if "LLM_VIA" in os.environ:                       # the .env on a server sets it; tests choose their own
        monkeypatch.delenv("LLM_VIA")


@pytest.fixture(autouse=True)
def _no_real_turnstile(monkeypatch):
    """The .env on a server holds the real Cloudflare Turnstile keys (app/turnstile.py); tests that need them set their own."""
    monkeypatch.delenv("TURNSTILE_SITE_KEY", raising=False)
    monkeypatch.delenv("TURNSTILE_SECRET", raising=False)


@pytest.fixture
def openrouter_approved(monkeypatch, tmp_path):
    """The owner's yes for OpenRouter (app/openrouter_gate.py) in a temp dir, for tests that stub httpx.post."""
    (tmp_path / "openrouter_ok.txt").write_text("until 2999-01-01")
    monkeypatch.setenv("OPENROUTER_APPROVAL_DIR", str(tmp_path))


@pytest.fixture(autouse=True)
def _no_front_page_snapshot(monkeypatch, tmp_path):
    """The front page is served from snapshots/home.html when it exists (app/homesnap.py); tests render the live page unless they build their own."""
    from app import homesnap
    monkeypatch.setattr(homesnap, "DIR", tmp_path / "snapshots")
    monkeypatch.setattr(homesnap, "_mem", {"key": None, "body": None})


@pytest.fixture(autouse=True)
def _no_real_raw_archive(monkeypatch):
    """The .env on a server holds the real raw-archive credentials (loader/rawarchive.py); no test ever reaches Azure or its index table."""
    from loader import rawarchive
    monkeypatch.delenv("FURP_RAW_CONNECTION_STRING", raising=False)
    monkeypatch.delenv("FURP_RAW_DIR", raising=False)
    monkeypatch.setattr(rawarchive, "_store", None)
    monkeypatch.setattr(rawarchive, "_store_set", True)
    monkeypatch.setattr(rawarchive, "_index", rawarchive.MemoryIndex())
