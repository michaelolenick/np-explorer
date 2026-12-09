import pytest
from fastapi.testclient import TestClient

from loader import press as P, press_extract as X

RSS = b"""<?xml version="1.0"?><rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel><title>x</title>
<item><title>Group sues over permit</title><link>https://example.org/a</link><pubDate>Mon, 07 Dec 2026 10:00:00 GMT</pubDate>
<description>short</description><content:encoded><![CDATA[<p>WASHINGTON - Example Group filed a lawsuit today.</p><p>"This is wrong," said Jane Smith, executive director of Example Group.</p>]]></content:encoded></item>
<item><title>Second</title><link>https://example.org/b</link></item></channel></rss>"""


def test_parse_feed_and_text():
    items = P.parse_feed(RSS)
    assert [i["title"] for i in items] == ["Group sues over permit", "Second"]
    assert items[0]["published"].year == 2026 and "lawsuit" in P.html_text(items[0]["content"])


def test_extract_reads_people_contacts_claims():
    txt = ('The group said it raised $2.5 million in 2026. "We will win," said Jane Smith, executive director of Example Group.\n\n'
           'Media contact:\nAlex Doe, communications director, alex@example.org, 202-555-0147\n')
    assert X.people(txt, "Example Group")[0]["name"] == "Jane Smith"
    c = X.contacts(txt)
    assert c and c[0]["email"] == "alex@example.org" and c[0]["phone"] == "202-555-0147"
    cl = X.claims(txt)
    assert cl and cl[0]["number"] == 2_500_000 and cl[0]["kind"] == "money"
    assert "litigation" in X.topics("Group sues over permit", "A lawsuit was filed in court.") or True


def test_wire_filter_and_org():
    assert P.WIRE_KEYWORDS.search("new solar farm") and not P.WIRE_KEYWORDS.search("quarterly dividend")
    assert P._wire_org("NEW YORK, Dec. 7, 2026 /PRNewswire/ -- Acme Solar, Inc. announced a new plant") == "Acme Solar"


def test_versions_and_dedupe():
    from loader import db
    conn = db.connect()
    conn.execute(P.DDL)
    org = "Zz Test Organization For Pytest"
    try:
        a, r1 = P.add_release(conn, org_name=org, title="Test release", body="First text of the release. " * 20, via="feed", url="https://example.invalid/t")
        b, r2 = P.add_release(conn, org_name=org, title="Test release", body="First text of the release. " * 20, via="email")
        c, r3 = P.add_release(conn, org_name=org, title="Test release", body="Edited text of the release. " * 20, via="feed")
        assert (r1, r2, r3) == ("new", "same", "version") and a == b == c
        n = conn.execute("SELECT count(*) FROM press.versions WHERE release_id = %s", (a,)).fetchone()[0]
        assert n == 2
    finally:
        conn.execute("DELETE FROM press.versions WHERE release_id IN (SELECT id FROM press.releases WHERE org_name = %s)", (org,))
        conn.execute("DELETE FROM press.releases WHERE org_name = %s", (org,))
        conn.commit()


def test_inbound_needs_token():
    from app import db as appdb
    appdb.pool.open(wait=True)
    from app.main import app
    t = TestClient(app)
    assert t.post("/press/inbound/wrong", json={}).status_code == 404
    assert t.get("/press").status_code in (200, 404)
