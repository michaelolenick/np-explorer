"""The account OpenAI's plugin reviewers sign in with (owner, 2026-12-23). Email and password, no code or link by mail.

    PYTHONPATH=. .venv/bin/python scripts/reviewer_account.py          create it, or set a new password (typed, never shown)
    PYTHONPATH=. .venv/bin/python scripts/reviewer_account.py --off    sign it out everywhere and remove its password
"""
import getpass
import sys

from app import accounts, db

EMAIL = "plugin-review@furp.org"


def main() -> int:
    db.pool.open(wait=True)
    off = "--off" in sys.argv
    if not off:
        password = getpass.getpass("New password for " + EMAIL + " (12 or more characters): ")
        if len(password) < 12 or len(password) > accounts.PASSWORD_MAX:
            print("Too short or too long. Nothing changed.")
            return 1
        if getpass.getpass("Again: ") != password:
            print("They don't match. Nothing changed.")
            return 1
    with db.conn() as conn:
        if off:
            u = conn.execute("SELECT id FROM users WHERE email = %s", (EMAIL,)).fetchone()
            if u:
                conn.execute("DELETE FROM user_passwords WHERE user_id = %s", (u["id"],))
                conn.execute("DELETE FROM mcp_tokens WHERE user_id = %s", (u["id"],))
            print("off")
            return 0
        uid = conn.execute("""INSERT INTO users (email, name, auth_method, status, newsletter) VALUES (%s, 'Plugin reviewer', 'password',
                                  'active', false)
                              ON CONFLICT (email) DO UPDATE SET status = 'active' RETURNING id""", (EMAIL,)).fetchone()["id"]
        conn.execute("""INSERT INTO user_passwords (user_id, pw_hash) VALUES (%s, %s)
                        ON CONFLICT (user_id) DO UPDATE SET pw_hash = excluded.pw_hash, updated = now()""", (uid, accounts.hash_password(password)))
        assert accounts.check_password(conn, EMAIL, password)
    print(f"Ready: {EMAIL} can sign in on the page the connector opens, with that password.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
