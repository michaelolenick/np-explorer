"""Tag test signups: idea_subscribers.is_test (owner, 2026-12-18: stop reporting test signups).

The daily report, the signup notices and the urgent STUCK check count only is_test = false. The tag is set by a trigger from
the address (example.com/.org/.net, furp.test@gmail.com, signup-test@furp.org, e2e-* / test-* prefixes: the same pattern as
app.reporters.TEST_EMAIL_RX, which a test keeps in step), so a row inserted by any code path, old or new, is tagged; tests and
scripts/signup_e2e.py also set it explicitly. Additive only: the database is shared with prod, whose current code ignores the column.

Revision ID: 0085
Revises: 0084
Create Date: 2026-12-18
"""

from alembic import op

revision = "0085"
down_revision = "0084"
branch_labels = None
depends_on = None

RX = r"(@([a-z0-9-]+\.)*example\.(com|org|net)$|^signup-test@furp\.org$|^furp\.test@gmail\.com$|^(e2e|test)[-_+][^@]*@)"


def upgrade() -> None:
    op.execute("ALTER TABLE idea_subscribers ADD COLUMN IF NOT EXISTS is_test boolean NOT NULL DEFAULT false")
    op.execute(f"""
    CREATE OR REPLACE FUNCTION idea_subscribers_tag_test() RETURNS trigger LANGUAGE plpgsql AS $fn$
    BEGIN
        IF NEW.email ~* '{RX}' THEN NEW.is_test := true; END IF;
        RETURN NEW;
    END $fn$;
    DROP TRIGGER IF EXISTS idea_subscribers_tag_test ON idea_subscribers;
    CREATE TRIGGER idea_subscribers_tag_test BEFORE INSERT OR UPDATE OF email ON idea_subscribers
        FOR EACH ROW EXECUTE FUNCTION idea_subscribers_tag_test();
    UPDATE idea_subscribers SET is_test = true WHERE email ~* '{RX}' AND NOT is_test;
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS idea_subscribers_tag_test ON idea_subscribers")
    op.execute("DROP FUNCTION IF EXISTS idea_subscribers_tag_test()")
    op.execute("ALTER TABLE idea_subscribers DROP COLUMN IF EXISTS is_test")
