import datetime as dt

from app import db, insights, linkedin


def test_candidates_come_from_the_stored_insights(monkeypatch):
    """Since 2026-11-28 the daily pool holds insight intents; linkedin.candidates() ran them as searches and always got 0.
    Since 2026-12-22 only an insight that passed the freshness gate is a candidate, with its source and filing date."""
    db.pool.open(wait=True)
    item = {"id": -1, "question": "A finding (Form 990, filed May 1, 2026)", "url": "/insight/x"}
    monkeypatch.setattr("app.ideas.pool_items", lambda day=None: (dt.date(2026, 12, 22), [item]))
    monkeypatch.setattr(linkedin, "recently_posted", lambda: set())

    class Conn:
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def execute(self, *a):
            return type("R", (), {"fetchall": lambda s: [{"id": -1, "intent": {"intent": "insight", "slug": "x"}}]})()
    monkeypatch.setattr(linkedin.db, "conn", lambda *a, **k: Conn())
    run = {"hook": item["question"], "why": "", "title": "t", "cols": [],
           "rows": [{"n": 1, "cite": "Form 990, filed May 1, 2026"}]}
    monkeypatch.setattr(insights, "get_run", lambda slug, cleared_only=True: run)
    _, cands = linkedin.candidates()
    assert [(c["slug"], c["cite"]) for c in cands] == [("x", "Form 990, filed May 1, 2026")]
    monkeypatch.setattr(insights, "get_run", lambda slug, cleared_only=True: None)     # held: not a candidate
    assert linkedin.candidates()[1] == []
