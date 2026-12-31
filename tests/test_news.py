"""FURP in the News (app/news.py): the page, the About-page list, and spotting news-site referrers."""

import datetime as dt

import yaml
from starlette.testclient import TestClient

from app import main, news

client = TestClient(main.app)

LOG = (
    '1.2.3.4 - - [21/Oct/2026:10:00:00 -0500] "GET /org/131624086 HTTP/1.1" 200 5 '
    '"https://www.nytimes.com/2026/10/21/met.html" "Mozilla/5.0"\n'
    '1.2.3.5 - - [21/Oct/2026:10:01:00 -0500] "GET /org/131624086 HTTP/1.1" 200 5 "https://www.google.com/" "Mozilla/5.0"\n'
    '1.2.3.6 - - [21/Oct/2026:10:02:00 -0500] "GET / HTTP/1.1" 200 5 "https://www.nytimes.com/x" "Googlebot"\n')


def test_empty_page_says_nothing_yet():
    html = client.get("/about/news").text
    assert "FURP in the News" in html and "Nothing yet" in html and "newborn" in html


def test_articles_newest_first_and_about_shows_three(monkeypatch, tmp_path):
    f = tmp_path / "news.yml"
    f.write_text(
        '- {outlet: A, headline: Old story, date: 2026-11-01, url: "https://a.example/1"}\n'
        '- {outlet: B, headline: New story, date: 2026-12-01, url: "https://b.example/2"}\n'
        '- {outlet: C, headline: Mid story, date: 2026-11-15, url: "https://c.example/3"}\n'
        '- {outlet: D, headline: Oldest, date: 2026-10-25, url: "https://d.example/4"}\n')
    monkeypatch.setattr(news, "ARTICLES", f)
    assert [a["headline"] for a in news.articles()] == ["New story", "Mid story", "Old story", "Oldest"]
    html = client.get("/about").text
    assert "New story" in html and "Old story" in html and "Oldest" not in html


def test_front_page_shows_the_newest_stories_once_there_are_any(monkeypatch, tmp_path):
    f = tmp_path / "news.yml"
    f.write_text("[]")
    monkeypatch.setattr(news, "ARTICLES", f)
    assert 'id="stories"' not in client.get("/?more=1").text          # nothing yet: no empty heading on the front page
    f.write_text("".join(f'- {{outlet: Paper {i}, headline: Story {i}, date: 2026-12-{i:02d}, url: "https://a.example/{i}"}}\n'
                         for i in range(1, 8)))
    html = client.get("/?more=1").text
    block = html[html.index('id="stories"'):html.index('id="browse"')]                 # above "Browse everything"
    assert [i for i in range(1, 8) if f">Story {i}</a>" in block] == [3, 4, 5, 6, 7]
    assert block.index("Story 7") < block.index("Story 3") and "Paper 7" in block and 'href="/about/news"' in block


def test_every_article_in_the_file_is_shown():
    # A headline with a colon and no quotes makes the file unreadable, and the pages then show nothing.
    assert len(news.articles()) == len(yaml.safe_load(news.ARTICLES.read_text(encoding="utf-8")) or [])


def test_news_hosts():
    assert news.is_news("www.nytimes.com") and news.is_news("dallasnews.com")
    assert not news.is_news("www.google.com") and not news.is_news("furp.org") and not news.is_news("t.co")


def test_referrals_from_the_nginx_log(monkeypatch, tmp_path):
    log = tmp_path / "access.log"
    log.write_text(LOG)
    monkeypatch.setattr(news, "NGINX_LOGS", [log])
    tz = dt.timezone(dt.timedelta(hours=-5))
    r = news.news_referrals(dt.datetime(2026, 10, 21, tzinfo=tz), dt.datetime(2026, 10, 22, tzinfo=tz))
    assert r["visits"] == 1 and r["pages"][0]["to"] == "/org/131624086" and "nytimes.com" in r["sites"]
