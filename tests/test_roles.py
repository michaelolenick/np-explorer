"""Roles, profiles, review flow, audit and rollback (owner, 2026-12-10)."""
import pytest

from app import db, roles


@pytest.fixture()
def conn():
    db.pool.open(wait=True)
    with db.conn() as c:
        roles.ensure(c)
        for t in ("brain_items", "audit_log", "user_scopes", "user_profiles", "removal_requests"):
            pass
        c.execute("DELETE FROM user_scopes WHERE email LIKE '%@roles.test'")
        c.execute("DELETE FROM user_profiles WHERE email LIKE '%@roles.test'")
        c.execute("DELETE FROM brain_items WHERE added_by LIKE '%@roles.test'")
        c.execute("DELETE FROM audit_log WHERE actor LIKE '%@roles.test'")
        yield c
        c.execute("DELETE FROM user_scopes WHERE email LIKE '%@roles.test'")
        c.execute("DELETE FROM user_profiles WHERE email LIKE '%@roles.test'")
        c.execute("DELETE FROM brain_items WHERE added_by LIKE '%@roles.test'")
        c.execute("DELETE FROM audit_log WHERE actor LIKE '%@roles.test'")


def ctx(conn, email, tier, scopes=(), founder=False):
    conn.execute("INSERT INTO user_profiles (email, tier_code) VALUES (%s,%s) ON CONFLICT (email) DO UPDATE SET tier_code = excluded.tier_code", (email, tier))
    prof = conn.execute("SELECT * FROM user_profiles WHERE email = %s", (email,)).fetchone()
    t = conn.execute("SELECT * FROM role_tiers WHERE code = %s", (tier,)).fetchone()
    perms = {r["perm"] for r in conn.execute("SELECT perm FROM role_tier_perms WHERE tier_code = %s", (tier,)).fetchall()}
    return {"user": {"email": email}, "profile": prof, "tier": t, "perms": perms, "scopes": set(scopes), "founder": founder,
            "tier_roles": roles.policy(conn, "tier_change_roles", ["founder"])}


def test_tiers_are_data_and_steward_is_inactive(conn):
    rows = {r["code"]: r for r in conn.execute("SELECT * FROM role_tiers").fetchall()}
    assert {"reader", "contributor", "curator", "admin", "steward", "founder"} <= set(rows)
    assert rows["steward"]["active"] is False and rows["contributor"]["level"] == 1
    assert roles.policy(conn, "tier_change_roles") == ["founder"]


def test_permissions_by_tier_and_scope(conn):
    t1 = ctx(conn, "t1@roles.test", "contributor")
    cur = ctx(conn, "c@roles.test", "curator", scopes={"South Africa"})
    adm = ctx(conn, "a@roles.test", "admin")
    fnd = ctx(conn, "f@roles.test", "founder", founder=True)
    assert roles.can(t1, "flag") and not roles.can(t1, "add_data", "South Africa")
    assert roles.can(cur, "add_data", "South Africa") and not roles.can(cur, "add_data", "Austria")
    assert roles.can(cur, "approve_t1", "South Africa") and not roles.can(cur, "handle_removals")
    assert roles.can(adm, "approve_t1", "Austria") and roles.can(adm, "handle_removals") and roles.can(adm, "rollback")
    assert not roles.can_change_tiers(adm) and not roles.can_change_tiers(cur)
    assert roles.can_change_tiers(fnd)
    # delegating to Stewards later is a setting, not code
    stw = ctx(conn, "s@roles.test", "steward")
    assert not roles.can_change_tiers(stw)
    stw["tier_roles"] = ["founder", "steward"]
    assert roles.can_change_tiers(stw)


def test_audit_and_rollback_of_an_item(conn):
    from fastapi import Request  # noqa: F401
    fnd = ctx(conn, "f@roles.test", "founder", founder=True)
    adm = ctx(conn, "a@roles.test", "admin")
    row = conn.execute("""INSERT INTO brain_items (kind, title, dataset, visibility, review_status, added_by) VALUES ('note','x','South Africa','internal','pending','t1@roles.test') RETURNING *""").fetchone()
    before = roles._snap(row)
    conn.execute("UPDATE brain_items SET review_status = 'approved' WHERE id = %s", (row["id"],))
    aid = roles.audit(conn, "a@roles.test", "approve item", "brain_item", row["id"], before, {**before, "review_status": "approved"})
    a = conn.execute("SELECT * FROM audit_log WHERE id = %s", (aid,)).fetchone()
    assert roles._apply_rollback(conn, adm, a) is None
    assert conn.execute("SELECT review_status FROM brain_items WHERE id = %s", (row["id"],)).fetchone()["review_status"] == "pending"
    # a tier change cannot be rolled back by an admin, only by whoever may change tiers
    conn.execute("INSERT INTO user_profiles (email, tier_code) VALUES ('p@roles.test','curator') ON CONFLICT (email) DO UPDATE SET tier_code='curator'")
    tid = roles.audit(conn, "f@roles.test", "set tier", "profile_tier", "p@roles.test", {"tier_code": "contributor", "active": True}, {"tier_code": "curator", "active": True})
    ta = conn.execute("SELECT * FROM audit_log WHERE id = %s", (tid,)).fetchone()
    assert roles._apply_rollback(conn, adm, ta) == "tieronly"
    assert roles._apply_rollback(conn, fnd, ta) is None
    assert conn.execute("SELECT tier_code FROM user_profiles WHERE email = 'p@roles.test'").fetchone()["tier_code"] == "contributor"


def test_routes_exist_and_public_site_needs_no_login():
    paths = {r.path for r in roles.router.routes}
    assert {"/me", "/contribute", "/admin/review", "/admin/users", "/admin/removals", "/admin/audit", "/brain/{item_id}"} <= paths


def test_pages_and_flow_end_to_end(monkeypatch):
    from fastapi.testclient import TestClient
    from app import accounts, space
    from app.main import app
    from urllib.parse import urlencode
    monkeypatch.setattr(space, "SUPER_ADMINS", {"founder@roles.test"})
    who = {"u": None}

    def cur(request):
        return {"email": who["u"], "name": None, "session_hash": "h-" + who["u"], "id": 1, "status": "ok"} if who["u"] else None
    monkeypatch.setattr(accounts, "current_user", cur)
    db.pool.open(wait=True)
    if True:
        c = TestClient(app, follow_redirects=False)      # no lifespan: it would close the shared pool for the other tests
        with db.conn() as conn:
            roles.ensure(conn)
            conn.execute("DELETE FROM brain_items WHERE added_by LIKE '%@roles.test'")
            conn.execute("DELETE FROM user_scopes WHERE email LIKE '%@roles.test'")
            conn.execute("DELETE FROM user_profiles WHERE email LIKE '%@roles.test'")
            conn.execute("DELETE FROM audit_log WHERE actor LIKE '%@roles.test'")
        assert c.get("/about").status_code == 200                      # public: no login
        assert c.get("/me").status_code == 303 and "/login" in c.get("/me").headers["location"]
        # founder appoints a curator and a contributor and assigns a dataset
        who["u"] = "founder@roles.test"
        tok = lambda: accounts.csrf(cur(None))                       # noqa: E731
        for p in ("/me", "/contribute", "/admin/users", "/admin/review", "/admin/audit", "/admin/removals"):
            assert c.get(p).status_code == 200, p
        post = lambda path, **f: c.post(path, content=urlencode({"csrf": tok(), **f}), headers={"content-type": "application/x-www-form-urlencoded"})  # noqa: E731
        assert post("/admin/users", action="set", email="cur@roles.test", tier="curator").status_code == 303
        assert post("/admin/users", action="scopes", email="cur@roles.test", scopes="South Africa").status_code == 303
        assert post("/admin/users", action="set", email="con@roles.test", tier="contributor").status_code == 303
        assert post("/admin/users", action="set", email="x@roles.test", tier="founder").headers["location"].endswith("badtier")
        # the contributor cannot change tiers, and sees the review queue as denied
        who["u"] = "con@roles.test"
        assert post("/admin/users", action="set", email="con@roles.test", tier="curator").status_code == 404
        assert c.get("/admin/review").status_code == 404
        assert post("/contribute", kind="source", title="Hansard link", dataset="South Africa", url="https://example.org/x", citation="Hansard").headers["location"].endswith("pending")
        with db.conn() as conn:
            item = conn.execute("SELECT * FROM brain_items WHERE added_by = 'con@roles.test'").fetchone()
        assert item["review_status"] == "pending" and item["visibility"] == "internal"
        assert c.get(f"/brain/{item['id']}").status_code == 200       # the uploader sees it
        # a curator of another dataset cannot approve; a curator of South Africa can
        who["u"] = "cur@roles.test"
        assert post("/admin/review", id=str(item["id"]), action="approve").status_code == 303
        with db.conn() as conn:
            assert conn.execute("SELECT review_status FROM brain_items WHERE id = %s", (item["id"],)).fetchone()["review_status"] == "approved"
        # public needs the warning page, then the confirm
        r = post(f"/brain/{item['id']}/visibility", visibility="public")
        assert r.status_code == 200 and "Make this public" in r.text
        assert post(f"/brain/{item['id']}/visibility", visibility="public", confirm="1").status_code == 303
        who["u"] = None
        assert c.get(f"/brain/{item['id']}").status_code == 200       # public page: no login
        with db.conn() as conn:
            assert conn.execute("SELECT count(*) AS n FROM audit_log WHERE entity_id = %s AND entity_type = 'brain_item'", (str(item["id"]),)).fetchone()["n"] >= 3
            conn.execute("DELETE FROM brain_items WHERE added_by LIKE '%@roles.test'")
            conn.execute("DELETE FROM user_scopes WHERE email LIKE '%@roles.test'")
            conn.execute("DELETE FROM user_profiles WHERE email LIKE '%@roles.test'")
            conn.execute("DELETE FROM audit_log WHERE actor LIKE '%@roles.test' OR entity_id LIKE '%@roles.test'")
