"""Owner, 2026-12-01: OpenRouter is the backup, for people only (not scripts, pasted hint text, or past the cap)."""
from types import SimpleNamespace

from app import openrouter_gate as g


def req(ua="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 Safari/605.1.15", **h):
    return SimpleNamespace(headers={"user-agent": ua, **h}, state=SimpleNamespace(), cookies={}, client=None)


def test_pasted_site_text_is_caught():
    assert g.pasted_site_text('Try a census search like "revenue per resident in [place]"')
    assert g.pasted_site_text("x" * 401)
    assert not g.pasted_site_text("nonprofits in Ohio with the most revenue")


def test_looks_human(monkeypatch):
    from app import analytics
    monkeypatch.setattr(analytics, "bot_reason", lambda r, has_cookie: None)
    assert g.looks_human(req(**{"sec-fetch-mode": "navigate"}))
    assert not g.looks_human(req())                                    # no browser headers
    assert not g.looks_human(req(ua="python-requests/2.31", **{"sec-fetch-mode": "navigate"}))
    monkeypatch.setattr(analytics, "bot_reason", lambda r, has_cookie: "spoofed referrer")
    assert not g.looks_human(req(**{"sec-fetch-mode": "navigate"}))


def test_backup_only_for_people_under_cap_and_with_off_switch(monkeypatch, tmp_path):
    monkeypatch.setenv("OPENROUTER_APPROVAL_DIR", str(tmp_path))
    monkeypatch.setattr(g, "_used_today", lambda: 0)
    monkeypatch.setattr(g, "ask_owner", lambda what, *a: True)
    assert not g.backup_ok()                                           # default: not flagged human
    tok = g.human.set(True)
    try:
        assert g.backup_ok()
        (tmp_path / "openrouter_backup_off.txt").write_text("off")
        assert not g.backup_ok()
        (tmp_path / "openrouter_backup_off.txt").unlink()
        monkeypatch.setattr(g, "_used_today", lambda: g.DAILY_CAP)
        assert not g.backup_ok()
    finally:
        g.human.reset(tok)
