"""Roles, profiles and the review flow for FURP's contributors and administrators (owner, 2026-12-10).

Public reading and searching need no login, ever. Accounts exist only for people who contribute or administer. This
module extends (does not replace) the magic-link login (app/accounts.py) and the FURP space and /admin (app/space.py):

- Founder = the existing super admin (space.is_super: SPACE_SUPER_ADMINS or space_people.is_super). Full access.
- Every other tier is DATA (role_tiers + role_tier_perms): rename or add tiers, or change what a tier may do, with SQL or the
  tier screen, no code change. Reader (tier 0) is anonymous and has no account. Steward (tier 4) is stored but inactive.
- Who may change tiers is a setting (policy_settings 'tier_change_roles', default ["founder"]); making it ["founder",
  "steward"] later delegates it with no code change.
- Items added to the FURP brain (brain_items): files, record sets, sources, notes, error flags. Each has a visibility
  (private: uploader + founder only; internal: FURP reads and indexes it, never shown on public pages, the default;
  public: shown at /brain/<id> after a warning confirmation), who added it, when, its citation, and a review status
  (pending, approved, rejected). Tier 1 items start pending; a Curator (in that dataset) or above approves. Curator
  additions in their own datasets are approved at once, logged and reversible. A Curator's source also waits for an
  Admin's approval (admin_ok) without hiding it.
- Every change (data, visibility, tier, scope, suppression) writes audit_log with before/after; Admin+ can roll it back,
  tier and scope changes only by whoever may change tiers (the Founder for now).
Tables are created on first use (IF NOT EXISTS), like the space tables.
"""
from __future__ import annotations

import json
import logging
import re
import secrets
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app import accounts, db

router = APIRouter()
log = logging.getLogger("np.roles")

KINDS = ("note", "source", "records", "file", "flag")
KIND_LABEL = {"note": "Note", "source": "Source", "records": "Record set", "file": "File (from my folder)", "flag": "Error flag"}
VISIBILITIES = ("private", "internal", "public")
VIS_LABEL = {"private": "Private", "internal": "Internal (FURP only)", "public": "Public"}
SCOPED = {"add_data", "edit_data", "approve_t1"}            # these apply only inside the user's assigned datasets
DEFAULT_DATASETS = ["South Africa", "Austria", "press releases", "UK", "DACH police", "US nonprofits", "Political money"]

# (code, level, name, description, active, permissions)
BASE = ["flag", "suggest_source", "comment", "upload_own"]
CUR = BASE + ["add_data", "edit_data", "approve_t1"]
ADM = CUR + ["approve_sources", "handle_removals", "bot_blocks", "disputes", "rollback", "view_audit", "view_users"]
STW = ADM + ["appoint_admins", "set_policy"]
SEED_TIERS = [
    ("reader", 0, "Reader", "Anyone, no account: read and search FURP.", True, []),
    ("contributor", 1, "Contributor", "Flag errors, suggest sources, comment, upload items to their own folder for review.", True, BASE),
    ("curator", 2, "Curator", "Add and edit data in their assigned datasets; approve Tier 1 submissions there.", True, CUR),
    ("admin", 3, "Admin", "Removal and suppression requests, bot blocks, disputes, rollbacks, across all datasets; approve curators' sources.", True, ADM),
    ("steward", 4, "Steward", "Sets policy and appoints admins (inactive for now).", False, STW),
    ("founder", 100, "Founder", "Super admin: full access to everything.", True, ["*"]),
]

DDL = """
CREATE TABLE IF NOT EXISTS role_tiers (code text PRIMARY KEY, level integer NOT NULL, name text NOT NULL, description text, active boolean NOT NULL DEFAULT true);
CREATE TABLE IF NOT EXISTS role_tier_perms (tier_code text NOT NULL REFERENCES role_tiers(code) ON UPDATE CASCADE ON DELETE CASCADE, perm text NOT NULL, PRIMARY KEY (tier_code, perm));
CREATE TABLE IF NOT EXISTS policy_settings (key text PRIMARY KEY, value jsonb NOT NULL, updated_by text, updated_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS user_profiles (email text PRIMARY KEY, name text, tier_code text NOT NULL DEFAULT 'reader' REFERENCES role_tiers(code) ON UPDATE CASCADE,
    bio text, affiliation text, active boolean NOT NULL DEFAULT true, appointed_by text, created_at timestamptz NOT NULL DEFAULT now(), last_active timestamptz);
CREATE TABLE IF NOT EXISTS user_scopes (email text NOT NULL, scope text NOT NULL, added_by text, added_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (email, scope));
CREATE TABLE IF NOT EXISTS brain_items (id bigserial PRIMARY KEY, kind text NOT NULL, title text NOT NULL, body text, dataset text, url text, citation text,
    visibility text NOT NULL DEFAULT 'internal', review_status text NOT NULL DEFAULT 'pending', admin_ok boolean, space_file_id bigint,
    added_by text NOT NULL, added_at timestamptz NOT NULL DEFAULT now(), reviewed_by text, reviewed_at timestamptz, review_note text,
    updated_by text, updated_at timestamptz, removed_at timestamptz);
CREATE INDEX IF NOT EXISTS brain_items_status ON brain_items (review_status, added_at);
CREATE INDEX IF NOT EXISTS brain_items_dataset ON brain_items (dataset);
CREATE TABLE IF NOT EXISTS audit_log (id bigserial PRIMARY KEY, at timestamptz NOT NULL DEFAULT now(), actor text NOT NULL, action text NOT NULL, entity_type text NOT NULL,
    entity_id text, before jsonb, after jsonb, note text, rolled_back_at timestamptz, rolled_back_by text);
CREATE INDEX IF NOT EXISTS audit_log_at ON audit_log (at DESC);
CREATE INDEX IF NOT EXISTS audit_log_actor ON audit_log (actor, at DESC);
CREATE TABLE IF NOT EXISTS removal_requests (id bigserial PRIMARY KEY, name text NOT NULL, email text, url text, message text, status text NOT NULL DEFAULT 'open',
    created_at timestamptz NOT NULL DEFAULT now(), created_by text, handled_by text, handled_at timestamptz, note text);
"""
_ready = False


def ensure(conn) -> None:
    global _ready
    if _ready:
        return
    conn.execute(DDL)
    for code, level, name, desc, active, perms in SEED_TIERS:
        if conn.execute("INSERT INTO role_tiers (code, level, name, description, active) VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                        (code, level, name, desc, active)).rowcount:
            for p in perms:
                conn.execute("INSERT INTO role_tier_perms (tier_code, perm) VALUES (%s,%s) ON CONFLICT DO NOTHING", (code, p))
    conn.execute("INSERT INTO policy_settings (key, value) VALUES ('tier_change_roles', %s::jsonb) ON CONFLICT DO NOTHING", (json.dumps(["founder"]),))
    _ready = True


def js(o) -> str:
    return json.dumps(o, default=str, ensure_ascii=False)


def audit(conn, actor: str, action: str, etype: str, eid, before=None, after=None, note: str | None = None) -> int:
    return conn.execute("""INSERT INTO audit_log (actor, action, entity_type, entity_id, before, after, note)
                           VALUES (%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s) RETURNING id""",
                        (actor, action, etype, str(eid) if eid is not None else None,
                         js(before) if before is not None else None, js(after) if after is not None else None, note)).fetchone()["id"]


# --- who is who ----------------------------------------------------------------------------------

def policy(conn, key: str, default=None):
    r = conn.execute("SELECT value FROM policy_settings WHERE key = %s", (key,)).fetchone()
    return r["value"] if r else default


def is_member(email: str) -> bool:
    """May this address get a login link? An active profile above Reader (appointed by the Founder)."""
    try:
        with db.conn() as conn:
            ensure(conn)
            return bool(conn.execute("""SELECT 1 FROM user_profiles p JOIN role_tiers t ON t.code = p.tier_code
                                        WHERE lower(p.email) = lower(%s) AND p.active AND t.level >= 1""", (email,)).fetchone())
    except Exception:  # noqa: BLE001 - never break login on this
        log.exception("is_member")
        return False


def touch(conn, email: str, name: str | None = None) -> None:
    """Create the profile on first sight (Reader, or Founder for a super admin) and stamp last_active."""
    from app import space
    ensure(conn)
    tier = "founder" if email.lower() in space.SUPER_ADMINS else "reader"
    conn.execute("""INSERT INTO user_profiles (email, name, tier_code, last_active) VALUES (lower(%s), %s, %s, now())
                    ON CONFLICT (email) DO UPDATE SET last_active = now(), name = coalesce(user_profiles.name, excluded.name)""", (email, name, tier))


def context(request: Request, conn) -> dict:
    """The viewer: user, profile, tier (dict), permissions, scopes, founder flag, csrf."""
    from app import space
    ensure(conn)
    user = accounts.current_user(request)
    ctx = {"user": user, "profile": None, "tier": None, "perms": set(), "scopes": set(), "founder": False, "csrf": accounts.csrf(user)}
    if not user:
        return ctx
    person = space.person_for(conn, user)
    founder = space.is_super(user, person)
    touch(conn, user["email"], user.get("name"))
    prof = conn.execute("SELECT * FROM user_profiles WHERE email = lower(%s)", (user["email"],)).fetchone()
    if founder and prof["tier_code"] != "founder":
        conn.execute("UPDATE user_profiles SET tier_code = 'founder' WHERE email = lower(%s)", (user["email"],))
        prof["tier_code"] = "founder"
    tier = conn.execute("SELECT * FROM role_tiers WHERE code = %s", (prof["tier_code"],)).fetchone()
    perms = {r["perm"] for r in conn.execute("SELECT perm FROM role_tier_perms WHERE tier_code = %s", (prof["tier_code"],)).fetchall()}
    if not prof["active"] and not founder:
        perms = set()
    if tier and not tier["active"] and not founder:
        perms = set()                                     # an inactive tier (Steward for now) grants nothing
    scopes = {r["scope"] for r in conn.execute("SELECT scope FROM user_scopes WHERE email = lower(%s)", (user["email"],)).fetchall()}
    ctx.update(profile=prof, tier=tier, perms=perms, scopes=scopes, founder=founder)
    return ctx


def can(c: dict, perm: str, dataset: str | None = None) -> bool:
    if c["founder"]:
        return True
    if "*" in c["perms"]:
        return True
    if perm not in c["perms"]:
        return False
    if perm in SCOPED and (c["tier"] or {}).get("level", 0) < 3:       # Admin and above work across all datasets
        return bool(dataset) and (dataset in c["scopes"] or "*" in c["scopes"])
    return True


def can_change_tiers(c: dict) -> bool:
    if c["founder"]:
        return True
    return bool(c["tier"]) and c["tier"]["code"] in c.get("tier_roles", ["founder"])


def _ctx(request: Request, conn) -> dict:
    c = context(request, conn)
    c["tier_roles"] = policy(conn, "tier_change_roles", ["founder"])
    c["vis_label"], c["kind_label"] = VIS_LABEL, KIND_LABEL
    return c


def _render(request: Request, template: str, status_code: int = 200, **ctx) -> HTMLResponse:
    from app.main import render
    resp = render(request, template, status_code=status_code, **ctx)
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _login(path: str) -> RedirectResponse:
    return RedirectResponse("/login?next=" + quote(path), status_code=303)


def _denied(request, c) -> HTMLResponse:
    return _render(request, "space_denied.html", status_code=404, **c)


def datasets(conn) -> list[str]:
    seen = {r["scope"] for r in conn.execute("SELECT DISTINCT scope FROM user_scopes").fetchall()}
    seen |= {r["dataset"] for r in conn.execute("SELECT DISTINCT dataset FROM brain_items WHERE dataset IS NOT NULL").fetchall()}
    return sorted(set(DEFAULT_DATASETS) | seen)


def clean(s, n=2000) -> str:
    return re.sub(r"[ \t]+", " ", (s or "").replace("\r", "")).strip()[:n]


# --- my profile ------------------------------------------------------------------------------------

@router.get("/me", response_class=HTMLResponse)
def me_page(request: Request, msg: str = ""):
    with db.conn() as conn:
        c = _ctx(request, conn)
        if not c["user"]:
            return _login("/me")
        mine = conn.execute("SELECT * FROM brain_items WHERE added_by = lower(%s) AND removed_at IS NULL ORDER BY added_at DESC LIMIT 100", (c["user"]["email"],)).fetchall()
        acts = conn.execute("SELECT * FROM audit_log WHERE actor = lower(%s) ORDER BY at DESC LIMIT 100", (c["user"]["email"],)).fetchall()
        return _render(request, "roles_me.html", mine=mine, acts=acts, msg=msg[:20], **c)


@router.post("/me")
async def me_save(request: Request):
    form = await accounts._form(request)
    with db.conn() as conn:
        c = _ctx(request, conn)
        if not c["user"] or not accounts.csrf_ok(c["user"], form):
            return _login("/me")
        who = c["user"]["email"].lower()
        before = {k: c["profile"][k] for k in ("name", "bio", "affiliation")}
        after = {"name": clean(form.get("name"), 120) or None, "bio": clean(form.get("bio"), 1500) or None,
                 "affiliation": clean(form.get("affiliation"), 200) or None}
        conn.execute("UPDATE user_profiles SET name = %s, bio = %s, affiliation = %s WHERE email = %s", (after["name"], after["bio"], after["affiliation"], who))
        audit(conn, who, "edit profile", "profile", who, before, after)
    return RedirectResponse("/me?msg=saved", status_code=303)


# --- adding to the brain -----------------------------------------------------------------------------

@router.get("/contribute", response_class=HTMLResponse)
def contribute_page(request: Request, msg: str = ""):
    with db.conn() as conn:
        c = _ctx(request, conn)
        if not c["user"]:
            return _login("/contribute")
        if not (c["perms"] & {"flag", "suggest_source", "upload_own", "add_data"}) and not c["founder"]:
            return _denied(request, c)
        files = conn.execute("""SELECT f.id, f.filename, d.name AS folder FROM space_files f JOIN space_folders d ON d.id = f.folder_id
                                JOIN space_people p ON p.id = d.person_id WHERE f.removed_at IS NULL AND lower(p.email) = lower(%s)
                                ORDER BY f.id DESC LIMIT 100""", (c["user"]["email"],)).fetchall()
        return _render(request, "roles_contribute.html", datasets=datasets(conn), kinds=KINDS, files=files, msg=msg[:20], **c)


@router.post("/contribute")
async def contribute_add(request: Request):
    form = await accounts._form(request)
    with db.conn() as conn:
        c = _ctx(request, conn)
        if not c["user"] or not accounts.csrf_ok(c["user"], form):
            return _login("/contribute")
        kind = form.get("kind", "")
        title, ds = clean(form.get("title"), 300), clean(form.get("dataset"), 80) or None
        need = {"flag": "flag", "source": "suggest_source", "note": "upload_own", "records": "upload_own", "file": "upload_own"}.get(kind)
        if kind not in KINDS or not title or not (can(c, need) or can(c, "add_data", ds)):
            return RedirectResponse("/contribute?msg=bad", status_code=303)
        vis = form.get("visibility", "internal")
        if vis not in ("private", "internal"):
            vis = "internal"                                       # public only after a Curator's confirmation
        fid = form.get("space_file_id", "")
        who = c["user"]["email"].lower()
        direct = can(c, "add_data", ds) and kind != "flag"         # Curator in their dataset (or Admin+): live at once
        status = "approved" if direct else "pending"
        admin_ok = None if not (direct and kind == "source" and not can(c, "approve_sources")) else False
        row = conn.execute("""INSERT INTO brain_items (kind, title, body, dataset, url, citation, visibility, review_status, admin_ok, space_file_id, added_by)
                              VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *""",
                           (kind, title, clean(form.get("body"), 20000) or None, ds, clean(form.get("url"), 500) or None,
                            clean(form.get("citation"), 1000) or None, vis, status, admin_ok, int(fid) if fid.isdigit() else None, who)).fetchone()
        audit(conn, who, "add item", "brain_item", row["id"], None, {k: row[k] for k in ("kind", "title", "dataset", "visibility", "review_status")})
    return RedirectResponse("/contribute?msg=" + ("live" if direct else "pending"), status_code=303)


# --- review ------------------------------------------------------------------------------------------

def _reviewable(conn, c) -> list[dict]:
    rows = conn.execute("SELECT * FROM brain_items WHERE removed_at IS NULL AND (review_status = 'pending' OR admin_ok = false) ORDER BY added_at").fetchall()
    return [r for r in rows if (r["review_status"] == "pending" and can(c, "approve_t1", r["dataset"])) or (r["admin_ok"] is False and can(c, "approve_sources"))]


@router.get("/admin/review", response_class=HTMLResponse)
def review_page(request: Request, msg: str = ""):
    with db.conn() as conn:
        c = _ctx(request, conn)
        if not c["user"]:
            return _login("/admin/review")
        if not (c["founder"] or {"approve_t1", "approve_sources"} & c["perms"]):
            return _denied(request, c)
        return _render(request, "roles_review.html", items=_reviewable(conn, c), msg=msg[:20], **c)


def _snap(r: dict) -> dict:
    return {k: r[k] for k in ("title", "body", "dataset", "url", "citation", "visibility", "review_status", "admin_ok", "removed_at")}


@router.post("/admin/review")
async def review_act(request: Request):
    form = await accounts._form(request)
    with db.conn() as conn:
        c = _ctx(request, conn)
        if not c["user"] or not accounts.csrf_ok(c["user"], form):
            return _login("/admin/review")
        iid = form.get("id", "")
        it = conn.execute("SELECT * FROM brain_items WHERE id = %s", (int(iid),)).fetchone() if iid.isdigit() else None
        act = form.get("action", "")
        if not it or act not in ("approve", "reject"):
            return RedirectResponse("/admin/review?msg=bad", status_code=303)
        who = c["user"]["email"].lower()
        before = _snap(it)
        if it["review_status"] == "pending":
            if not can(c, "approve_t1", it["dataset"]):
                return _denied(request, c)
            conn.execute("UPDATE brain_items SET review_status = %s, reviewed_by = %s, reviewed_at = now(), review_note = %s WHERE id = %s",
                         ("approved" if act == "approve" else "rejected", who, clean(form.get("note"), 500) or None, it["id"]))
        elif it["admin_ok"] is False:
            if not can(c, "approve_sources"):
                return _denied(request, c)
            if act == "approve":
                conn.execute("UPDATE brain_items SET admin_ok = true, reviewed_by = %s, reviewed_at = now() WHERE id = %s", (who, it["id"]))
            else:
                conn.execute("UPDATE brain_items SET admin_ok = true, review_status = 'rejected', reviewed_by = %s, reviewed_at = now(), review_note = %s WHERE id = %s",
                             (who, clean(form.get("note"), 500) or None, it["id"]))
        new = conn.execute("SELECT * FROM brain_items WHERE id = %s", (it["id"],)).fetchone()
        audit(conn, who, f"{act} item", "brain_item", it["id"], before, _snap(new))
    return RedirectResponse("/admin/review?msg=done", status_code=303)


# --- one item: edit, visibility, public page ---------------------------------------------------------

def _can_touch(c, it) -> bool:
    return bool(c["user"]) and (c["founder"] or can(c, "edit_data", it["dataset"]) or it["added_by"] == c["user"]["email"].lower())


@router.post("/brain/{item_id}/edit")
async def item_edit(request: Request, item_id: int):
    form = await accounts._form(request)
    with db.conn() as conn:
        c = _ctx(request, conn)
        if not c["user"] or not accounts.csrf_ok(c["user"], form):
            return _login("/me")
        it = conn.execute("SELECT * FROM brain_items WHERE id = %s", (item_id,)).fetchone()
        if not it:
            return _denied(request, c)
        mine_pending = it["added_by"] == c["user"]["email"].lower() and it["review_status"] == "pending"
        if not (c["founder"] or can(c, "edit_data", it["dataset"]) or mine_pending):
            return _denied(request, c)
        before = _snap(it)
        conn.execute("""UPDATE brain_items SET title = %s, body = %s, url = %s, citation = %s, updated_by = %s, updated_at = now() WHERE id = %s""",
                     (clean(form.get("title"), 300) or it["title"], clean(form.get("body"), 20000) or None, clean(form.get("url"), 500) or None,
                      clean(form.get("citation"), 1000) or None, c["user"]["email"].lower(), item_id))
        audit(conn, c["user"]["email"].lower(), "edit item", "brain_item", item_id, before, _snap(conn.execute("SELECT * FROM brain_items WHERE id = %s", (item_id,)).fetchone()))
    return RedirectResponse(f"/brain/{item_id}", status_code=303)


@router.post("/brain/{item_id}/visibility", response_class=HTMLResponse)
async def item_visibility(request: Request, item_id: int):
    """Uploader: private or internal on their own item. Curator+ in the dataset: any, public after the warning confirmation."""
    form = await accounts._form(request)
    with db.conn() as conn:
        c = _ctx(request, conn)
        if not c["user"] or not accounts.csrf_ok(c["user"], form):
            return _login("/me")
        it = conn.execute("SELECT * FROM brain_items WHERE id = %s", (item_id,)).fetchone()
        vis = form.get("visibility", "")
        if not it or vis not in VISIBILITIES:
            return _denied(request, c)
        curator = c["founder"] or can(c, "edit_data", it["dataset"])
        own = it["added_by"] == c["user"]["email"].lower()
        if not (curator or (own and vis in ("private", "internal"))):
            return _denied(request, c)
        if vis == "public":
            if it["review_status"] != "approved":
                return RedirectResponse(f"/brain/{item_id}?msg=notapproved", status_code=303)
            if form.get("confirm") != "1":
                return _render(request, "roles_confirm_public.html", item=it, **c)
        before = _snap(it)
        conn.execute("UPDATE brain_items SET visibility = %s, updated_by = %s, updated_at = now() WHERE id = %s", (vis, c["user"]["email"].lower(), item_id))
        audit(conn, c["user"]["email"].lower(), "visibility", "brain_item", item_id, before, {**before, "visibility": vis})
    return RedirectResponse(f"/brain/{item_id}?msg=changed", status_code=303)


@router.get("/brain/{item_id}", response_class=HTMLResponse)
def item_page(request: Request, item_id: int, msg: str = ""):
    with db.conn() as conn:
        c = _ctx(request, conn)
        it = conn.execute("SELECT * FROM brain_items WHERE id = %s AND removed_at IS NULL", (item_id,)).fetchone()
        if not it:
            return _denied(request, c)
        public = it["visibility"] == "public" and it["review_status"] == "approved"
        own = bool(c["user"]) and it["added_by"] == c["user"]["email"].lower()
        staff = c["founder"] or can(c, "edit_data", it["dataset"]) or can(c, "approve_t1", it["dataset"])
        if not (public or own or staff):
            return _denied(request, c)
        if it["visibility"] == "private" and not (own or c["founder"]):
            return _denied(request, c)
        return _render(request, "roles_item.html", item=it, public=public, editable=bool(own or staff), curator=bool(staff), msg=msg[:20], **c)


# --- users, tiers ----------------------------------------------------------------------------------------

@router.get("/admin/users", response_class=HTMLResponse)
def users_page(request: Request, msg: str = ""):
    with db.conn() as conn:
        c = _ctx(request, conn)
        if not c["user"]:
            return _login("/admin/users")
        if not can(c, "view_users"):
            return _denied(request, c)
        users = conn.execute("""SELECT p.*, t.name AS tier_name, t.level,
                                       (SELECT string_agg(s.scope, ', ' ORDER BY s.scope) FROM user_scopes s WHERE s.email = p.email) AS scopes,
                                       (SELECT count(*) FROM audit_log a WHERE a.actor = p.email) AS n_actions
                                FROM user_profiles p JOIN role_tiers t ON t.code = p.tier_code ORDER BY t.level DESC, p.email""").fetchall()
        tiers = conn.execute("SELECT t.*, (SELECT string_agg(perm, ', ' ORDER BY perm) FROM role_tier_perms x WHERE x.tier_code = t.code) AS perms FROM role_tiers t ORDER BY level").fetchall()
        return _render(request, "roles_users.html", users=users, tiers=tiers, datasets=datasets(conn), msg=msg[:20], may_change=can_change_tiers(c), **c)


@router.post("/admin/users")
async def users_act(request: Request):
    """Founder only for now (policy_settings tier_change_roles): add or invite a person at a tier, change a tier, set scopes,
    deactivate. Appointing a Founder is never possible here."""
    form = await accounts._form(request)
    with db.conn() as conn:
        c = _ctx(request, conn)
        if not c["user"] or not accounts.csrf_ok(c["user"], form):
            return _login("/admin/users")
        if not can_change_tiers(c):
            return _denied(request, c)
        who, act = c["user"]["email"].lower(), form.get("action", "")
        email = accounts.normalize_email(form.get("email"))
        if not email:
            return RedirectResponse("/admin/users?msg=bademail", status_code=303)
        tier = form.get("tier", "")
        t = conn.execute("SELECT * FROM role_tiers WHERE code = %s", (tier,)).fetchone() if tier else None
        if act in ("set", "add"):
            if not t or t["code"] == "founder":
                return RedirectResponse("/admin/users?msg=badtier", status_code=303)
            old = conn.execute("SELECT * FROM user_profiles WHERE email = %s", (email,)).fetchone()
            conn.execute("""INSERT INTO user_profiles (email, name, tier_code, appointed_by) VALUES (%s,%s,%s,%s)
                            ON CONFLICT (email) DO UPDATE SET tier_code = excluded.tier_code, appointed_by = excluded.appointed_by, active = true""",
                         (email, clean(form.get("name"), 120) or None, t["code"], who))
            audit(conn, who, "set tier", "profile_tier", email, {"tier_code": old["tier_code"] if old else None, "active": old["active"] if old else None},
                  {"tier_code": t["code"], "active": True})
        elif act == "scopes":
            new = sorted({clean(s, 80) for s in re.split(r"[,\n]", form.get("scopes", "")) if clean(s, 80)})
            old = sorted(r["scope"] for r in conn.execute("SELECT scope FROM user_scopes WHERE email = %s", (email,)).fetchall())
            conn.execute("DELETE FROM user_scopes WHERE email = %s", (email,))
            for s in new:
                conn.execute("INSERT INTO user_scopes (email, scope, added_by) VALUES (%s,%s,%s)", (email, s, who))
            audit(conn, who, "set scopes", "profile_scopes", email, {"scopes": old}, {"scopes": new})
        elif act in ("deactivate", "activate"):
            old = conn.execute("SELECT tier_code, active FROM user_profiles WHERE email = %s", (email,)).fetchone()
            if not old:
                return RedirectResponse("/admin/users?msg=missing", status_code=303)
            conn.execute("UPDATE user_profiles SET active = %s WHERE email = %s", (act == "activate", email))
            audit(conn, who, act, "profile_tier", email, old, {"tier_code": old["tier_code"], "active": act == "activate"})
        else:
            return RedirectResponse("/admin/users?msg=bad", status_code=303)
    return RedirectResponse("/admin/users?msg=done", status_code=303)


# --- removals and suppression -----------------------------------------------------------------------------

@router.get("/admin/removals", response_class=HTMLResponse)
def removals_page(request: Request, msg: str = ""):
    with db.conn() as conn:
        c = _ctx(request, conn)
        if not c["user"]:
            return _login("/admin/removals")
        if not can(c, "handle_removals"):
            return _denied(request, c)
        rows = conn.execute("SELECT * FROM removal_requests ORDER BY (status = 'open') DESC, created_at DESC LIMIT 200").fetchall()
        sup = conn.execute("SELECT id, name, reason, active, added_at FROM suppressed_people ORDER BY id DESC LIMIT 50").fetchall()
        return _render(request, "roles_removals.html", rows=rows, sup=sup, msg=msg[:20], **c)


@router.post("/admin/removals")
async def removals_act(request: Request):
    form = await accounts._form(request)
    with db.conn() as conn:
        c = _ctx(request, conn)
        if not c["user"] or not accounts.csrf_ok(c["user"], form):
            return _login("/admin/removals")
        if not can(c, "handle_removals"):
            return _denied(request, c)
        who, act = c["user"]["email"].lower(), form.get("action", "")
        if act == "add":
            name = clean(form.get("name"), 200)
            if not name:
                return RedirectResponse("/admin/removals?msg=bad", status_code=303)
            r = conn.execute("INSERT INTO removal_requests (name, email, url, message, created_by) VALUES (%s,%s,%s,%s,%s) RETURNING id",
                             (name, clean(form.get("email"), 200) or None, clean(form.get("url"), 500) or None, clean(form.get("message"), 3000) or None, who)).fetchone()
            audit(conn, who, "add removal request", "removal_request", r["id"], None, {"name": name})
            return RedirectResponse("/admin/removals?msg=added", status_code=303)
        rid = form.get("id", "")
        req = conn.execute("SELECT * FROM removal_requests WHERE id = %s", (int(rid),)).fetchone() if rid.isdigit() else None
        if not req:
            return RedirectResponse("/admin/removals?msg=bad", status_code=303)
        if act == "suppress":
            from app.names import normalize_name
            nn = normalize_name(req["name"])
            old = conn.execute("SELECT id, active FROM suppressed_people WHERE name_norm = %s", (nn,)).fetchone()
            if old:
                conn.execute("UPDATE suppressed_people SET active = true WHERE id = %s", (old["id"],))
                sid = old["id"]
            else:
                sid = conn.execute("INSERT INTO suppressed_people (name, name_norm, reason) VALUES (%s,%s,%s) RETURNING id",
                                   (req["name"], nn, f"removal request #{req['id']} handled by {who}")).fetchone()["id"]
            for v in (req["name"].upper(), nn.upper()):
                conn.execute("INSERT INTO privacy_suppressions (kind, value, note) SELECT 'name', %s, %s WHERE NOT EXISTS (SELECT 1 FROM privacy_suppressions WHERE value = %s)",
                             (v, f"removal request #{req['id']}", v))
            conn.execute("UPDATE removal_requests SET status = 'suppressed', handled_by = %s, handled_at = now() WHERE id = %s", (who, req["id"]))
            audit(conn, who, "suppress", "suppression", sid, {"active": old["active"] if old else None}, {"active": True}, f"request #{req['id']}: {req['name']}")
        elif act in ("dismiss", "done"):
            conn.execute("UPDATE removal_requests SET status = %s, handled_by = %s, handled_at = now(), note = %s WHERE id = %s",
                         ("dismissed" if act == "dismiss" else "done", who, clean(form.get("note"), 500) or None, req["id"]))
            audit(conn, who, act, "removal_request", req["id"], {"status": req["status"]}, {"status": act})
        else:
            return RedirectResponse("/admin/removals?msg=bad", status_code=303)
    return RedirectResponse("/admin/removals?msg=done", status_code=303)


# --- audit and rollback ----------------------------------------------------------------------------------------

@router.get("/admin/audit", response_class=HTMLResponse)
def audit_page(request: Request, msg: str = "", who: str = "", etype: str = ""):
    with db.conn() as conn:
        c = _ctx(request, conn)
        if not c["user"]:
            return _login("/admin/audit")
        if not can(c, "view_audit"):
            return _denied(request, c)
        rows = conn.execute("""SELECT * FROM audit_log WHERE (%s = '' OR actor = lower(%s)) AND (%s = '' OR entity_type = %s)
                               ORDER BY id DESC LIMIT 300""", (who[:200], who[:200], etype[:40], etype[:40])).fetchall()
        return _render(request, "roles_audit.html", rows=rows, who=who[:200], etype=etype[:40], msg=msg[:20], may_change=can_change_tiers(c), **c)


def _apply_rollback(conn, c, a: dict) -> str | None:
    """Put the entity back to a['before']. Returns an error key or None."""
    et, eid, before = a["entity_type"], a["entity_id"], a["before"]
    who = c["user"]["email"].lower()
    if et in ("profile_tier", "profile_scopes"):
        if not can_change_tiers(c):
            return "tieronly"                                 # tier changes are rolled back only by whoever may change tiers
        if et == "profile_tier":
            cur = conn.execute("SELECT tier_code, active FROM user_profiles WHERE email = %s", (eid,)).fetchone()
            if before.get("tier_code") is None:
                conn.execute("UPDATE user_profiles SET tier_code = 'reader', active = false WHERE email = %s", (eid,))
            else:
                conn.execute("UPDATE user_profiles SET tier_code = %s, active = %s WHERE email = %s", (before["tier_code"], before.get("active", True), eid))
        else:
            cur = {"scopes": sorted(r["scope"] for r in conn.execute("SELECT scope FROM user_scopes WHERE email = %s", (eid,)).fetchall())}
            conn.execute("DELETE FROM user_scopes WHERE email = %s", (eid,))
            for s in before.get("scopes", []):
                conn.execute("INSERT INTO user_scopes (email, scope, added_by) VALUES (%s,%s,%s)", (eid, s, who))
    elif et == "brain_item":
        if not can(c, "rollback"):
            return "denied"
        cur = _snap(conn.execute("SELECT * FROM brain_items WHERE id = %s", (int(eid),)).fetchone())
        if a["action"] == "add item":
            conn.execute("UPDATE brain_items SET removed_at = now(), updated_by = %s, updated_at = now() WHERE id = %s", (who, int(eid)))
        else:
            fields = {k: before[k] for k in ("title", "body", "dataset", "url", "citation", "visibility", "review_status", "admin_ok", "removed_at") if k in before}
            sets = ", ".join(f"{k} = %s" for k in fields)
            conn.execute(f"UPDATE brain_items SET {sets}, updated_by = %s, updated_at = now() WHERE id = %s", (*fields.values(), who, int(eid)))
    elif et == "suppression":
        if not can(c, "rollback"):
            return "denied"
        cur = conn.execute("SELECT active FROM suppressed_people WHERE id = %s", (int(eid),)).fetchone()
        conn.execute("UPDATE suppressed_people SET active = %s WHERE id = %s", (bool(before.get("active")), int(eid)))
    else:
        return "unsupported"
    audit(conn, who, "rollback", et, eid, cur, before, f"rolled back audit #{a['id']}")
    conn.execute("UPDATE audit_log SET rolled_back_at = now(), rolled_back_by = %s WHERE id = %s", (who, a["id"]))
    return None


@router.post("/admin/audit/{audit_id}/rollback")
async def audit_rollback(request: Request, audit_id: int):
    form = await accounts._form(request)
    with db.conn() as conn:
        c = _ctx(request, conn)
        if not c["user"] or not accounts.csrf_ok(c["user"], form):
            return _login("/admin/audit")
        if not can(c, "rollback") and not can_change_tiers(c):
            return _denied(request, c)
        a = conn.execute("SELECT * FROM audit_log WHERE id = %s", (audit_id,)).fetchone()
        if not a or a["rolled_back_at"] or a["action"] == "rollback" or a["before"] is None and a["action"] != "add item":
            return RedirectResponse("/admin/audit?msg=nothing", status_code=303)
        err = _apply_rollback(conn, c, a)
        if err:
            conn.rollback()
            return RedirectResponse(f"/admin/audit?msg={err}", status_code=303)
    return RedirectResponse("/admin/audit?msg=rolledback", status_code=303)
