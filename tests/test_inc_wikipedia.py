"""Weekly Wikipedia update: only pages whose revision changed are refetched."""
from loader import wikipedia as w


class R:
    def __init__(self, d):
        self.d = d

    def raise_for_status(self):
        pass

    def json(self):
        return self.d


def test_changed_pages():
    held = {"A": ("Q1", None, "2026-11-11"), "B": ("Q2", None, "2026-11-11"), "C": ("Q3", 5, "2026-11-11"), "D": ("Q4", 6, "2026-11-11")}
    seen = {"A": (1, "2026-10-01T00:00:00Z", None), "B": (2, "2026-12-01T00:00:00Z", None),
            "C": (5, "2026-12-01T00:00:00Z", None), "D": (7, "2026-12-01T00:00:00Z", None)}
    assert w.changed_pages(held, seen) == ["B", "D"]


def test_api_pages_follows_continue_and_normalized():
    answers = [R({"continue": {"rvcontinue": "x"}, "query": {"normalized": [{"from": "a b", "to": "A b"}],
                  "pages": [{"title": "A b", "revisions": [{"revid": 1, "timestamp": "t", "slots": {"main": {"content": "text"}}}]}]}}),
               R({"query": {"pages": [{"title": "C", "revisions": [{"revid": 2}]}, {"title": "Gone", "missing": True}]}})]
    asked = []
    out = w._api_pages(["a b", "C", "Gone"], "ids|content", lambda u: asked.append(u) or answers.pop(0))
    assert out == {"a b": (1, "t", "text"), "C": (2, None, None)}
    assert len(asked) == 2 and "rvslots=main" in asked[0] and "rvcontinue=x" in asked[1]
