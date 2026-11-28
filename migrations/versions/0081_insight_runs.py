"""insight_runs: the nightly result of each home-page insight (app/insights.py).

Revision ID: 0081
Revises: 0080
Create Date: 2026-11-28
"""

from alembic import op

revision = "0081"
down_revision = "0080"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""CREATE TABLE IF NOT EXISTS insight_runs (
        slug text PRIMARY KEY, theme text, title text, hook text, why text, cols jsonb, rows jsonb,
        n integer NOT NULL DEFAULT 0, ok boolean NOT NULL DEFAULT false, error text, ran timestamptz NOT NULL DEFAULT now(),
        seconds real)""")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS insight_runs")
