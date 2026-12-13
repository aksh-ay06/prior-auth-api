"""Version prior authorization requests, for optimistic concurrency.

Admins reassign requests based on what they last saw. Without a version, two admins acting
on the same request both succeed and the second silently overwrites the first. Each UPDATE
now increments `version` (the ORM does this), clients send the version they saw as If-Match,
and a stale one is refused with 412.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-12
"""

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE prior_auth_requests
            ADD COLUMN version integer NOT NULL DEFAULT 1 CHECK (version >= 1);
        """
    )


def downgrade() -> None:
    op.execute("ALTER TABLE prior_auth_requests DROP COLUMN version;")
