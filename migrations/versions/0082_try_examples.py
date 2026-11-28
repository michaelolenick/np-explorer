"""try_examples: the nightly check of each front-page "thing to try" (app/tryit.py).

Revision ID: 0082
Revises: 0081
Create Date: 2026-11-28
"""

from alembic import op

revision = "0082"
down_revision = "0081"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""CREATE TABLE IF NOT EXISTS try_examples (q text PRIMARY KEY, category text, ok boolean NOT NULL DEFAULT false,
                  how text, checked timestamptz NOT NULL DEFAULT now())""")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS try_examples")
