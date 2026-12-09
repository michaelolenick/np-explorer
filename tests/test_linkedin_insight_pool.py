import pytest

from app import db, linkedin


def test_candidates_come_from_the_stored_insights():
    """Since 2026-11-28 the daily pool holds insight intents; linkedin.candidates() ran them as searches and always got 0."""
    db.pool.open(wait=True)
    day, cands = linkedin.candidates()
    if day is None:
        pytest.skip("no pool")
    with db.conn() as conn:
        n = conn.execute("SELECT count(*) AS n FROM home_ideas WHERE pool = %s AND intent->>'intent' = 'insight'", (day,)).fetchone()["n"]
    if not n:
        pytest.skip("pool has no insight intents")
    assert len(cands) > 0 and all(c["data"].get("rows") for c in cands)
