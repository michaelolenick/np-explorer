"""The question box gets the focus back after an answer and after a refresh (static/nav.js)."""
from pathlib import Path

from starlette.testclient import TestClient

from app import db, main

db.pool.open(wait=True)

client = TestClient(main.app)


def test_nav_js_refocuses_the_question_box():
    js = Path(__file__).resolve().parents[1].joinpath("static/nav.js").read_text()
    assert 'form.search #q' in js and "focusQuestionBox" in js and "pageshow" in js and "preventScroll" in js


def test_result_pages_have_the_box_and_load_nav_js():
    html = client.get("/search?q=smith").text
    assert 'id="q"' in html and "/static/nav.js" in html
