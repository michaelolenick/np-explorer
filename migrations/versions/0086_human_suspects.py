"""Human visitors: the country of each visitor (until the daily rollup), every country's page views, and the countries held back as suspect.

Revision ID: 0086
Revises: 0085
Create Date: 2026-12-30
"""

from alembic import op

revision = "0086"
down_revision = "0085"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE hv.seen ADD COLUMN IF NOT EXISTS cc text")
    op.execute("ALTER TABLE hv.daily ADD COLUMN IF NOT EXISTS countries jsonb, ADD COLUMN IF NOT EXISTS suspect jsonb")


def downgrade() -> None:
    op.execute("ALTER TABLE hv.daily DROP COLUMN IF EXISTS suspect, DROP COLUMN IF EXISTS countries")
    op.execute("ALTER TABLE hv.seen DROP COLUMN IF EXISTS cc")
