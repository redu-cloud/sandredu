"""snapshot_copies: the copies of user snapshots on other hosts than the one each was taken on
(docs/snapshots-any-host.md). snapshots.host stays the host a snapshot was taken on.

Revision ID: 0018_snapshot_copies
Revises: 0017_sandbox_warm_networks
Create Date: 2026-12-28
"""
import sqlalchemy as sa
from alembic import op

revision = "0018_snapshot_copies"
down_revision = "0017_sandbox_warm_networks"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 0001 creates tables from the current models, so on a fresh database the table already exists.
    if sa.inspect(op.get_bind()).has_table("snapshot_copies"):
        return
    op.create_table(
        "snapshot_copies",
        sa.Column("snapshot_id", sa.String(36), primary_key=True),
        sa.Column("host", sa.String(255), primary_key=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("fault", sa.Text(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_snapshot_copies_host", "snapshot_copies", ["host"])


def downgrade() -> None:
    op.drop_table("snapshot_copies")
