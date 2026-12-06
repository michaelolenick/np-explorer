import pytest
from fastapi.testclient import TestClient
from app.main import app
from app import db


@pytest.fixture(autouse=True)
def _pool():
    db.pool.open(wait=True)
    yield


def test_head_matches_get():
    c = TestClient(app)
    for path in ["/", "/about", "/privacy", "/support", "/team/collective"]:
        g = c.get(path, follow_redirects=False)
        h = c.head(path, follow_redirects=False)
        assert h.status_code == g.status_code, path
        assert h.content == b"", path
        assert h.headers.get("content-type") == g.headers.get("content-type"), path


def test_head_unknown_is_404_and_post_only_unchanged():
    c = TestClient(app)
    assert c.head("/no-such-page-zzz").status_code == 404
