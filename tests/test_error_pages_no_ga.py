"""Error pages (404, 500, 429, busy, space denied) carry no Google tag; normal pages keep it. Status codes stay right."""
from fastapi.testclient import TestClient

from app import main
from app.main import app, templates


def _client():
    return TestClient(app, raise_server_exceptions=False)


def test_404_has_status_and_no_gtag():
    templates.env.globals["ga_id"] = "G-TEST123"
    r = _client().get("/this-path-does-not-exist-xyz")
    assert r.status_code == 404
    assert "gtag" not in r.text and "googletagmanager" not in r.text


def test_error_templates_skip_tag_and_about_keeps_it():
    templates.env.globals["ga_id"] = "G-TEST123"
    from starlette.requests import Request
    req = Request({"type": "http", "method": "GET", "path": "/x", "query_string": b"", "headers": [], "server": ("t", 80), "scheme": "http"})
    for name, code in (("500.html", 500), ("429.html", 429), ("busy.html", 503), ("404.html", 404)):
        resp = main.render(req, name, status_code=code)
        html = resp.body.decode()
        assert resp.status_code == code
        assert "googletagmanager" not in html and "ga.js" not in html and "m.js" not in html, name
    r = _client().get("/about")
    assert r.status_code == 200 and "/static/m.js" in r.text
