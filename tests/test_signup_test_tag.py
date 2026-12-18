"""Test signups are tagged (idea_subscribers.is_test, migration 0085) and never reported (owner, 2026-12-18): not in the daily report's
counts, not in the owner's signup notices, not in the urgent STUCK check. A normal address is still counted and alerted."""
import datetime as dt
import importlib.util
import sys
import uuid
from pathlib import Path

from signup_cleanup import sub_cleanup  # noqa: F401  (fixture)

from app import db, mailer, reporters

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("health_mod_tag", ROOT / "scripts" / "health.py")
health = importlib.util.module_from_spec(spec)
sys.modules["health_mod_tag"] = health
spec.loader.exec_module(health)


def _add(conn, email, is_test=None, events=("signup",), age="0 seconds"):
    cols, vals = ["email", "token", "status", "confirmed"], [email, uuid.uuid4().hex, "active"]
    q = "%s, %s, %s, now()"
    if is_test is not None:
        cols.append("is_test")
        vals.append(is_test)
        q += ", %s"
    sid = conn.execute(f"INSERT INTO idea_subscribers ({', '.join(cols)}) VALUES ({q}) RETURNING id", vals).fetchone()["id"]
    for k in events:
        conn.execute("INSERT INTO idea_email_events (kind, subscriber_id, detail, ts) VALUES (%s, %s, 'home', now() - %s::interval)", (k, sid, age))
    return sid


def _drop_real(*emails):
    with db.conn() as conn:
        ids = [r["id"] for r in conn.execute("SELECT id FROM idea_subscribers WHERE email = ANY(%s) AND NOT is_test", (list(emails),)).fetchall()]
        conn.execute("DELETE FROM idea_email_events WHERE subscriber_id = ANY(%s)", (ids,))
        conn.execute("DELETE FROM idea_subscribers WHERE id = ANY(%s)", (ids,))


def test_the_tag_follows_the_address_and_matches_the_pattern(sub_cleanup):
    db.pool.open(wait=True)
    tests = [f"test-{uuid.uuid4().hex[:8]}@example.com", f"x{uuid.uuid4().hex[:8]}@sub.example.org", f"e2e-{uuid.uuid4().hex[:8]}@furp.org"]
    real = f"reader.{uuid.uuid4().hex[:8]}@gmail.com"
    sub_cleanup(*tests)
    try:
        with db.conn() as conn:
            for a in tests + [real]:
                _add(conn, a, events=())
            tag = {r["email"]: r["is_test"] for r in conn.execute("SELECT email, is_test FROM idea_subscribers WHERE email = ANY(%s)", (tests + [real],)).fetchall()}
        assert all(tag[a] for a in tests) and not tag[real]
        assert all(reporters.is_test_address(a) for a in tests) and not reporters.is_test_address(real)
    finally:
        _drop_real(real)


def test_a_normal_signup_is_counted_and_a_test_signup_is_not(sub_cleanup):
    db.pool.open(wait=True)
    real = f"reader.{uuid.uuid4().hex[:8]}@gmail.com"
    test = sub_cleanup(f"test-{uuid.uuid4().hex[:8]}@example.com")
    start, end = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1), dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1)
    try:
        with db.conn() as conn:
            before = reporters.counts(conn, start, end)
            _add(conn, test, events=("signup", "welcome_sent"))
            assert reporters.counts(conn, start, end)["signups"] == before["signups"]                       # a test address: nothing changes
            assert reporters.counts(conn, start, end)["active_subscribers"] == before["active_subscribers"]
            assert reporters.counts(conn, start, end)["welcomes_sent"] == before["welcomes_sent"]
            _add(conn, real, events=("signup", "welcome_sent"))
            after = reporters.counts(conn, start, end)
        assert after["signups"] == before["signups"] + 1 and after["welcomes_sent"] == before["welcomes_sent"] + 1
        assert after["active_subscribers"] == before["active_subscribers"] + 1
    finally:
        _drop_real(real)


def test_owner_notices_skip_test_addresses_and_keep_real_ones(monkeypatch, sub_cleanup):
    db.pool.open(wait=True)
    seen = []
    monkeypatch.setattr(mailer, "notify_owner", lambda topic, subject, body, reply_to=None: seen.append(body))
    reporters._tell_owner("Email signup", "t subscribed", email=sub_cleanup(f"test-{uuid.uuid4().hex[:8]}@example.com"))
    reporters._tell_owner("Email signup", "f subscribed", email="furp.test@gmail.com")
    assert seen == []
    reporters._tell_owner("Email signup", "r subscribed", email=f"reader.{uuid.uuid4().hex[:8]}@gmail.com")
    assert seen == ["r subscribed"]


def test_signup_alert_check_ignores_test_signups_without_a_welcome(sub_cleanup):
    db.pool.open(wait=True)

    def missing():
        c = health.check_signups()[0]
        return int(c.detail.split(" of ")[0]), int(c.detail.split(" of ")[1].split(" ")[0])
    real = f"reader.{uuid.uuid4().hex[:8]}@gmail.com"
    test = sub_cleanup(f"test-{uuid.uuid4().hex[:8]}@example.com")
    try:
        m0, t0 = missing()
        with db.conn() as conn:
            _add(conn, test, events=("signup",), age="2 hours")
        assert missing() == (m0, t0)                       # a test signup with no welcome is not an alert
        with db.conn() as conn:
            _add(conn, real, events=("signup",), age="2 hours")
        assert missing() == (m0 + 1, t0 + 1)               # a real one is
    finally:
        _drop_real(real)


def test_cleanup_never_deletes_a_real_subscriber():
    db.pool.open(wait=True)
    real = f"reader.{uuid.uuid4().hex[:8]}@gmail.com"
    try:
        with db.conn() as conn:
            _add(conn, real)
        assert reporters.delete_test_subscribers([real]) == 0
        with db.conn() as conn:
            assert conn.execute("SELECT 1 FROM idea_subscribers WHERE email = %s", (real,)).fetchone()
    finally:
        _drop_real(real)


def test_the_nightly_e2e_does_not_look_for_a_signup_box_on_the_front_page():
    """The owner removed the front page box (2026-12-15, 2026-12-17); the e2e failed every night on 'no signup form on /'."""
    spec2 = importlib.util.spec_from_file_location("signup_e2e_mod", ROOT / "scripts" / "signup_e2e.py")
    e2e = importlib.util.module_from_spec(spec2)
    spec2.loader.exec_module(e2e)
    paths = [p for _, p in e2e.PAGES]
    assert "/" not in paths and "/get-ideas" in paths and len(paths) >= 3
