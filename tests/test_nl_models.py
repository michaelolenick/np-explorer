"""The question reader falls back to the second model when the first fails or calls no tool."""
from app import ask, nl_models, openai_compat


def test_fallback_model(monkeypatch):
    monkeypatch.setattr(ask, "TRANSLATE_MODEL", "first/model")
    monkeypatch.setenv("TRANSLATE_FALLBACK", "second/model")
    monkeypatch.setattr(nl_models, "record", lambda *a: None)
    tried = []

    def fake(payload, timeout, use_model=None, via=None):
        tried.append(use_model)
        if use_model == "first/model":
            return openai_compat.Resp(429, {"error": {}})
        return openai_compat.Resp(200, {"content": [{"type": "tool_use", "name": "x", "input": {}}]})

    monkeypatch.setattr(openai_compat, "post", fake)
    r = nl_models.post({"messages": [{"role": "user", "content": "q"}]}, 5)
    assert r.status_code == 200 and tried == ["first/model", "second/model"]
