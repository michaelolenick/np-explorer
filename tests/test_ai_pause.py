"""Owner, 2026-12-09: the search translation runs on OpenRouter with an OpenAI model; every other model call is paused (AI_PAUSED=1)."""
from app import ask, llm_fallback, openai_compat


def test_paused_blocks_every_other_call_without_a_request(monkeypatch):
    monkeypatch.setenv("AI_PAUSED", "1")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    monkeypatch.setattr("httpx.post", lambda *a, **k: (_ for _ in ()).throw(AssertionError("a request was made while paused")))
    assert ask.paused() and not ask.enabled()
    r = ask.post({"model": "m", "max_tokens": 5, "messages": []}, 5)
    assert r.status_code == 503
    out = llm_fallback.retry("explain", {"model": "m"}, 5, lambda b: True, "m", why="x")
    assert out["body"] is None and "paused" in out["error"]


def test_translation_goes_to_openrouter_with_the_openai_model(monkeypatch):
    monkeypatch.setenv("AI_PAUSED", "1")
    monkeypatch.setenv("TRANSLATE_VIA", "openrouter")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    seen = {}

    def fake(url, **kw):
        seen["url"], seen["model"], seen["auth"] = url, kw["json"]["model"], kw["headers"]["Authorization"]

        class R:
            status_code = 200

            def json(self):
                return {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}], "usage": {}}
        return R()
    monkeypatch.setattr("httpx.post", fake)
    assert ask.search_enabled() and ask.translate_enabled()
    r = ask.translate_post({"model": "claude-sonnet-5-5", "max_tokens": 50, "messages": [{"role": "user", "content": "q"}]}, 5)
    assert r.status_code == 200
    assert seen["url"] == openai_compat.OPENROUTER_CHAT and seen["model"] == ask.TRANSLATE_MODEL and not seen["model"].startswith("anthropic/")   # which model is the owner's choice (.env)
    assert seen["auth"] == "Bearer k"
