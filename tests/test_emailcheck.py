import pytest

from app import emailcheck as ec


@pytest.mark.parametrize("bad", ["hi...liz.zi.e.da.r.de.n@gmail.com", "a..b@gmail.com", ".a@gmail.com", "a.@gmail.com",
                                 "a b@gmail.com", "a@", "@x.com", "a@x", "a<b>@x.com", "a,b@x.com", "", None,
                                 'a"b@x.com', "é@x.com", "a@@x.com"])
def test_rejects(bad):
    addr, problem = ec.check(bad)
    assert addr is None and problem == ec.PROBLEM


@pytest.mark.parametrize("good", ["jane.doe@gmail.com", "Jane+news@Example.org", "o'brien@example.co.uk", "a_b-c@sub.example.com"])
def test_accepts_and_keeps_as_entered(good):
    addr, problem = ec.check("  " + good + " ")
    assert problem is None and addr.split("@")[0] == good.split("@")[0]


def test_gmail_dots_and_plus_are_one_inbox():
    base = ec.canonical("janedoe@gmail.com")
    for v in ["jane.doe@gmail.com", "j.a.n.e.d.o.e@Gmail.com", "janedoe+x@gmail.com", "jane.doe+a.b@googlemail.com"]:
        assert ec.canonical(v) == base


def test_other_domains_keep_dots_and_plus():
    assert ec.canonical("a.b@example.com") != ec.canonical("ab@example.com")
    assert ec.canonical("a+x@example.com") != ec.canonical("a@example.com")


def test_bot_like():
    assert ec.bot_like("l.i.z.z.i.e.d.a.r.d.e.n@gmail.com")
    assert not ec.bot_like("jane.doe@gmail.com")
    assert not ec.bot_like("l.i.z.z.i.e@example.com")


def test_signup_endpoint_rejects_bad_address_with_clear_message(monkeypatch):
    from fastapi.testclient import TestClient
    from app import contact, reporters
    from app.main import app
    called = []
    monkeypatch.setattr(reporters, "signup_result", lambda e, s="page": called.append(e) or "ok")
    monkeypatch.setattr(reporters.SIGNUP_LIMIT, "allow", lambda k: True)
    monkeypatch.setattr(reporters.SIGNUP_DAY_LIMIT, "allow", lambda k: True)
    c = TestClient(app)
    for bad in ["hi...liz.zi.e@gmail.com", ".a@gmail.com", "a.@gmail.com"]:
        r = c.post("/get-ideas", headers={"X-FURP-Signup": "1"}, data={"email": bad, "t": contact.issue_token(now=1)})
        assert r.status_code == 400 and r.json() == {"ok": False, "message": ec.PROBLEM}
    assert called == []                                        # nothing reached the mailer


def test_postmark_300_becomes_a_validation_error(monkeypatch):
    from fastapi.testclient import TestClient
    from app import contact, reporters
    from app.main import app
    monkeypatch.setattr(reporters, "signup_result", lambda e, s="page": "invalid")
    monkeypatch.setattr(reporters.SIGNUP_LIMIT, "allow", lambda k: True)
    monkeypatch.setattr(reporters.SIGNUP_DAY_LIMIT, "allow", lambda k: True)
    r = TestClient(app).post("/get-ideas", headers={"X-FURP-Signup": "1"},
                             data={"email": "fine@example.com", "t": contact.issue_token(now=1)})
    assert r.status_code == 400 and "check your email" in r.json()["message"]


def test_dot_variant_of_an_active_gmail_is_not_a_second_subscription():
    from app import db, reporters
    db.pool.open(wait=True)
    a, b = "dotdup.test.one@gmail.com", "dot.dup.test.one+x@gmail.com"
    with db.conn() as conn:
        conn.execute("DELETE FROM idea_subscribers WHERE email = ANY(%s)", ([a, b],))
        conn.execute("INSERT INTO idea_subscribers (email, token, status, confirmed) VALUES (%s, %s, \x27active\x27, now())", (a, "tok-dotdup-test-1234567890"))
    try:
        assert reporters.signup_result(b, "page") == "ok"
        with db.conn() as conn:
            assert conn.execute("SELECT count(*) AS n FROM idea_subscribers WHERE email = ANY(%s)", ([a, b],)).fetchone()["n"] == 1
    finally:
        with db.conn() as conn:
            conn.execute("DELETE FROM idea_email_events WHERE subscriber_id IN (SELECT id FROM idea_subscribers WHERE email = ANY(%s))", ([a, b],))
            conn.execute("DELETE FROM idea_subscribers WHERE email = ANY(%s)", ([a, b],))
