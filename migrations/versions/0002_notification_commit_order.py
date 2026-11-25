"""Make notification polling safe against out-of-order commits.

`notifications.id` comes from a sequence, which is allocated in *insert* order, not
*commit* order. A poller using `id > last_seen` can therefore skip an event forever: if
transaction A takes id 5, transaction B takes id 6 and commits first, the poller reads 6,
advances past 5, and never sees A's event once it commits.

Fix: record the writing transaction's ID (xid8) on each row. Pollers only read rows from
transactions older than the oldest still-running transaction (pg_snapshot_xmin), ordered by
(txid, id). Every transaction that could still commit has txid >= that horizon, so it can
only ever appear *after* the poller's cursor, never behind it.

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-24
"""

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE notifications ADD COLUMN txid xid8 NOT NULL DEFAULT pg_current_xact_id();
        CREATE INDEX notifications_practice_commit_order_idx ON notifications (practice_id, txid, id);
        DROP INDEX notifications_practice_idx;
        """
    )


def downgrade() -> None:
    op.execute(
        """
        CREATE INDEX notifications_practice_idx ON notifications (practice_id, id);
        DROP INDEX notifications_practice_commit_order_idx;
        ALTER TABLE notifications DROP COLUMN txid;
        """
    )
