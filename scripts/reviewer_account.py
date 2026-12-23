"""The account OpenAI's plugin reviewers sign in with (owner, 2026-12-23). Email and password, no code or link by mail.

    PYTHONPATH=. .venv/bin/python scripts/reviewer_account.py          create it with an easy generated password, save that in .env as
                                                                       REVIEWER_PASSWORD, sign in for real, and print it. Run again: same password.
    PYTHONPATH=. .venv/bin/python scripts/reviewer_account.py --new    the same, with a new password
    PYTHONPATH=. .venv/bin/python scripts/reviewer_account.py --off    sign it out everywhere and remove its password

Run by a person: it prints the password.
"""
import base64
import hashlib
import html
import os
import re
import secrets
import sys
import tempfile
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx

from app import accounts, db

EMAIL = os.environ.get("REVIEWER_TEST_EMAIL", "plugin-review@furp.org")
ENV = Path(os.environ.get("REVIEWER_TEST_ENV", Path(__file__).resolve().parent.parent / ".env"))
if not os.environ.get("REVIEWER_TEST_ENV") and not ENV.exists():
    ENV = Path.home() / "np-explorer" / ".env"
LOCAL = os.environ.get("REVIEWER_TEST_BASE")                 # http://127.0.0.1:8099 when testing this script
SITE, MCP = (LOCAL, LOCAL) if LOCAL else ("https://furp.org", "https://mcp.furp.org")
HOST = {"host": "mcp.furp.org"} if LOCAL else {}
WORDS = ("apple amber anchor autumn bacon baker banjo basket beacon berry bridge bronze butter cactus camel candle canyon carrot castle "
         "cedar cherry cider clover cobalt copper coral cotton cricket daisy desert dragon eagle ember falcon feather fiddle forest "
         "garden ginger granite guitar hammer harbor hazel honey island ivory jacket jasmine jungle kettle ladder lemon linen maple "
         "marble meadow melon mint mirror monkey morning mustard nectar noodle oasis ocean olive orange orchid otter paddle panda "
         "paper peach pepper pickle pillow planet plum pocket puzzle rabbit raven ribbon river rocket saddle salmon silver sparrow "
         "spruce summer sunset teapot thunder tiger timber tulip turtle umbrella valley velvet violet walnut willow window winter").split()


def saved() -> str | None:
    m = re.search(r"^REVIEWER_PASSWORD=(\S+)$", ENV.read_text(), re.M)
    return m[1] if m else None


def save(password: str | None) -> None:
    lines = [x for x in ENV.read_text().splitlines() if not x.startswith("REVIEWER_PASSWORD=")]
    if password:
        lines.append("REVIEWER_PASSWORD=" + password)
    fd, tmp = tempfile.mkstemp(dir=ENV.parent, prefix=".env-")          # mkstemp: readable by the owner only
    with os.fdopen(fd, "w") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(tmp, ENV)


def sign_in(password: str) -> str | None:
    """The reviewer's whole path: register, sign in with the password, Allow, token, one tool call. None when it worked."""
    ua = {"user-agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/159.0.0.0 Safari/537.36"}
    back, v = "http://localhost:9999/cb", secrets.token_urlsafe(48)
    with httpx.Client(timeout=60) as api, httpx.Client(follow_redirects=True, headers=ua, timeout=60) as web:
        cid = api.post(MCP + "/register", json={"client_name": "FURP reviewer check", "redirect_uris": [back]}, headers=HOST).json()["client_id"]
        try:
            page = web.get(SITE + "/oauth/authorize", params={
                "response_type": "code", "client_id": cid, "redirect_uri": back, "code_challenge_method": "S256", "state": "S",
                "code_challenge": base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).rstrip(b"=").decode(),
                "scope": "furp:read", "resource": "https://mcp.furp.org/mcp"})
            rid = re.search(r'name="r" value="([^"]+)"', page.text)
            if not rid:
                return f"the sign-in page did not open (HTTP {page.status_code})"
            page = web.post(SITE + "/oauth/password", data={"r": rid[1], "email": EMAIL, "password": password})
            if "/oauth/consent" not in page.text:
                return "the password was not accepted"
            page = web.post(SITE + "/oauth/consent", data={"r": rid[1], "name": "Plugin reviewer", "decision": "allow"})
            to = re.search(r'content="0;url=([^"]+)"', page.text)
            if not to:
                return "Allow did not go back to the assistant"
            code = parse_qs(urlsplit(html.unescape(to[1])).query)["code"][0]
            tok = api.post(MCP + "/token", headers=HOST, data={"grant_type": "authorization_code", "code": code, "client_id": cid,
                                                               "redirect_uri": back, "code_verifier": v})
            if tok.status_code != 200:
                return f"no token (HTTP {tok.status_code})"
            h = {**HOST, "authorization": "Bearer " + tok.json()["access_token"], "accept": "application/json, text/event-stream"}
            out = api.post(MCP + "/mcp", headers=h, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": "search", "arguments": {"query": "American Red Cross"}}}).json()
            api.post(MCP + "/revoke", headers=HOST, data={"token": tok.json()["access_token"]})
            return "the tool call failed" if out.get("result", {}).get("isError", True) else None
        finally:
            with db.conn() as conn:
                conn.execute("DELETE FROM mcp_tokens WHERE client_id = %s", (cid,))
                conn.execute("DELETE FROM mcp_codes WHERE client_id = %s", (cid,))
                conn.execute("DELETE FROM mcp_auth_requests WHERE client_id = %s", (cid,))
                conn.execute("DELETE FROM mcp_clients WHERE client_id = %s", (cid,))


def main() -> int:
    db.pool.open(wait=True)
    if "--off" in sys.argv:
        with db.conn() as conn:
            u = conn.execute("SELECT id FROM users WHERE email = %s", (EMAIL,)).fetchone()
            for t in ("user_passwords", "mcp_tokens") if u else ():
                conn.execute(f"DELETE FROM {t} WHERE user_id = %s", (u["id"],))
        save(None)
        print("off")
        return 0
    password = None if "--new" in sys.argv else saved()
    if not password:
        password = "-".join(secrets.choice(WORDS) for _ in range(3)) + f"-{secrets.randbelow(90) + 10}"
        save(password)
    with db.conn() as conn:
        uid = conn.execute("""INSERT INTO users (email, name, auth_method, status) VALUES (%s, 'Plugin reviewer', 'password', 'active')
                              ON CONFLICT (email) DO UPDATE SET status = 'active' RETURNING id""", (EMAIL,)).fetchone()["id"]
        conn.execute("""INSERT INTO user_passwords (user_id, pw_hash) VALUES (%s, %s)
                        ON CONFLICT (user_id) DO UPDATE SET pw_hash = excluded.pw_hash, updated = now()""",
                     (uid, accounts.hash_password(password)))
    problem = sign_in(password)
    if problem:
        print("NOT WORKING:", problem)
        return 1
    print(f"Signs in on {SITE}.  Email: {EMAIL}  Password: {password}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
