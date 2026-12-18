"""Verified human visitors (app/humans.py): schema hv, raw per-day buffers and the daily rollup.

Revision ID: 0084
Revises: 0083
Create Date: 2026-12-18
"""

from alembic import op

revision = "0084"
down_revision = "0083"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    CREATE SCHEMA IF NOT EXISTS hv;
    -- One random salt per UTC day, deleted at the rollup: after that the hashes in hv.seen (also deleted) could never be matched to an IP.
    CREATE TABLE IF NOT EXISTS hv.salt (day date PRIMARY KEY, salt bytea NOT NULL);
    -- Raw rows for days not yet rolled up: a keyed hash of IP + user agent (never the IP) and its human page views.
    CREATE TABLE IF NOT EXISTS hv.seen (day date NOT NULL, h bytea NOT NULL, pv integer NOT NULL DEFAULT 0, PRIMARY KEY (day, h));
    CREATE TABLE IF NOT EXISTS hv.counts (day date NOT NULL, kind text NOT NULL, key text NOT NULL, n bigint NOT NULL DEFAULT 0, PRIMARY KEY (day, kind, key));
    -- One row per UTC day, kept forever. Our columns come from the rollup, cf_* from the Cloudflare GraphQL Analytics API, ga4_users stays null (no credentials).
    CREATE TABLE IF NOT EXISTS hv.daily (
      day date PRIMARY KEY,
      humans integer, pageviews bigint,
      top_pages jsonb, top_countries jsonb, top_referrers jsonb,
      cf_requests bigint, cf_uniques bigint, cf_page_views bigint, cf_likely_human bigint, cf_detail jsonb, cf_at timestamptz,
      ga4_users integer,
      rolled_at timestamptz);
    """)


def downgrade() -> None:
    op.execute("DROP SCHEMA IF EXISTS hv CASCADE")
